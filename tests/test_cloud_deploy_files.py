"""云端第 8 批：部署文件（cloud/deploy/）的静态核对，加几个在临时目录里实跑的脚本测试。

- 仓库里没有钥匙、令牌、真实域名、项目 id、邮箱：扫 cloud/deploy/ 下所有文件。
- 取钥匙脚本：有 set -euo pipefail、没有 xtrace、不 echo 钥匙变量、先 umask 077 再写文件；
  用假的 gcloud 实跑一次，文件 0600，标准输出和标准错误里没有钥匙。
- systemd 单元：api 没有钥匙文件；两个单元都不设个人版的三个目录变量；方案 9.2 节第 18 步的加固项都在。
- 环境变量名跟 cloud/config.py、cloud/processing/policy.py 一致。
- Caddy：只转 /api/v1/* 到 127.0.0.1:8780，其余 404；请求体上限跟接口进程一样；HSTS；日志删请求头。
- 防火墙、快照计划、worker 的地址限制、部署脚本：见 test_cloud_deploy_scripts.py。
- 第 2 步第 9 批：管理后台单元（没有钥匙文件、IPAddressDeny=any、不设个人版目录变量、加固项跟接口单元一样）；
  Caddyfile 里没有通向管理后台的规则；PUT /api/v1/private/file 的请求体上限跟 cloud.json 的 private_file_mb
  默认值一致，两段上限的匹配条件互斥；整个仓库（tests/ 除外）里没有像钥匙的串，云端代码和文档里没有真实的项目 id。
- 数据库导出用在线备份；在临时目录里实跑一次。
- make-release.sh：在临时目录里打一次包，包里没有 .git、测试、.claude、node_modules。

这里不连网、不跑 systemctl、gcloud、caddy，不碰 ~/.spark 和真实笔记库。
"""

import ipaddress
import os
import pathlib
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import config  # noqa: E402
from cloud.processing import policy  # noqa: E402
from cloud.private import report_jobs  # noqa: E402

DEPLOY = ROOT / "cloud" / "deploy"
API_UNIT = DEPLOY / "spark-api.service"
WORKER_UNIT = DEPLOY / "spark-worker.service"
CONSOLE_UNIT = DEPLOY / "spark-console.service"
BACKUP_UNIT = DEPLOY / "spark-db-backup.service"
BACKUP_TIMER = DEPLOY / "spark-db-backup.timer"
CADDYFILE = DEPLOY / "Caddyfile"
FETCH = DEPLOY / "fetch-secrets"
BACKUP = DEPLOY / "backup-db"
MAKE_RELEASE = DEPLOY / "make-release.sh"
README = DEPLOY / "README.md"
SCRIPTS = (FETCH, BACKUP, MAKE_RELEASE)

EXPECTED_FILES = {"__init__.py", "README.md", "Caddyfile", "fetch-secrets", "backup-db", "make-release.sh",
                  "spark-api.service", "spark-worker.service", "spark-console.service", "spark-secrets.service", "spark-db-backup.service",
                  "spark-db-backup.timer", "spark-cloud.env.example", "common.sh", "cloud-setup.sh", "release.sh",
                  "rollback.sh", "console-tunnel.sh", "status.sh", "host-install.sh", "host-release.sh", "gcp.sh",
                  "ssh-tunnel.sh", "spark-mailer.service", "spark-mailer-secrets.service", "ops-agent.yaml", "mailer.conf.example",
                  "first-deploy.sh", "spark-admin"}


def _files():
    return sorted(p for p in DEPLOY.rglob("*") if p.is_file() and "__pycache__" not in p.parts)


def _text(p: pathlib.Path) -> str:
    return p.read_text(encoding="utf-8")


def test_expected_files_present():
    names = {p.name for p in _files()}
    assert EXPECTED_FILES <= names, EXPECTED_FILES - names


# ---------------------------------------------------------------- 钥匙、域名、项目 id、邮箱

KEY_PATTERNS = [
    re.compile(r"sk-or-v\d-[0-9a-fA-F]{16,}"),            # OpenRouter
    re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}"),  # OpenAI / Anthropic 风格
    re.compile(r"AIza[0-9A-Za-z_-]{30,}"),                  # Google API key
    re.compile(r"ya29\.[0-9A-Za-z_-]{20,}"),                # Google OAuth 访问令牌
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),            # GitHub
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\"private_key\"\s*:"),                     # 服务账号 JSON
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
]

# 连着 24 个以上、字母数字混着的串，看着像钥匙或令牌（全大写加下划线的是变量名，不算）
LONG_TOKEN = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{24,}(?![A-Za-z0-9_-])")
BASE64ISH = re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{40,}={0,2}(?![A-Za-z0-9+/=])")

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")

# 常见的真实顶级域名。文件名后缀（.sh、.py、.md、.env、.service……）不在里面。
TLDS = {"com", "net", "org", "io", "ai", "dev", "app", "uk", "co", "cn", "me", "xyz", "cloud", "site", "info",
        "tech", "eu", "de", "fr", "jp", "us", "online", "store", "top", "tv", "cc", "so", "page", "link", "blog",
        "fm", "gg", "is", "ly", "to", "news", "run", "host", "space", "website", "biz"}
HOSTNAME = re.compile(r"(?<![A-Za-z0-9@.-])((?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+([A-Za-z]{2,24}))(?![A-Za-z0-9-])")

# 公开的、不暴露身份的域名
ALLOWED_DOMAIN_SUFFIXES = (
    "python.org",              # 下载 Python 源码
    "openrouter.ai",           # 模型 API 官方地址（文档里提到）
    "api.openai.com",          # 私有录音转写固定用的 OpenAI 官方接口（cloud/processing/seam.py）
    "www.youtube.com",         # 会议链接引用只认 YouTube 官方的 /watch 链接（cloud/workbench/links.py）
    "googleapis.com",          # gcloud services enable、监控指标名
    "iam.gserviceaccount.com",  # 服务账号的固定后缀
    "smtp.sendgrid.net",       # 默认发信服务 SendGrid 的 SMTP 服务器（官方文档 2026-12-05 核对过）
    "dl.google.com",           # Ops Agent 的官方安装脚本（README 照官方文档写）
    "docs.cloud.google.com",  # Google 官方配置文档
    "console.cloud.google.com",  # first-deploy.sh 向导打开的控制台页面（Logs Explorer、Marketplace）
    "app.sendgrid.com",        # first-deploy.sh 向导打开的 SendGrid 后台
)


def _allowed_domain(host: str) -> bool:
    host = host.lower()
    return any(host == s or host.endswith("." + s) for s in ALLOWED_DOMAIN_SUFFIXES)


@pytest.mark.parametrize("path", _files(), ids=lambda p: p.name)
def test_no_key_like_strings(path):
    text = _text(path)
    for pat in KEY_PATTERNS:
        assert not pat.search(text), f"{path.name} 里有像钥匙的串（{pat.pattern}）"
    for m in LONG_TOKEN.finditer(text):
        tok = m.group(0)
        if re.fullmatch(r"[A-Z0-9_]+", tok):
            continue
        if re.search(r"[0-9]", tok) and re.search(r"[A-Za-z]", tok):
            pytest.fail(f"{path.name} 里有像钥匙或令牌的长串：{tok[:8]}…")
    for m in BASE64ISH.finditer(text):
        tok = m.group(0)
        if "/" in tok.strip("/") and not re.search(r"[0-9]", tok):
            continue    # 路径
        if re.search(r"[0-9]", tok) and re.search(r"[a-z]", tok) and re.search(r"[A-Z]", tok):
            pytest.fail(f"{path.name} 里有像 base64 钥匙的长串：{tok[:8]}…")


def _tracked_text_files(*pathspec: str) -> list[pathlib.Path]:
    r = subprocess.run(["git", "-C", str(ROOT), "-c", "core.quotepath=off", "ls-files", "-z", "--", *pathspec],
                       capture_output=True, timeout=60)
    if r.returncode != 0:
        pytest.skip("不在 git 仓库里")
    out = []
    for name in r.stdout.decode("utf-8").split("\0"):
        p = ROOT / name
        if name and p.is_file() and not p.is_symlink():
            out.append(p)
    return out


def test_repo_has_no_key_like_strings():
    """第 2 步第 9 批验收：整个仓库搜不到钥匙、令牌。只用精确的模式（KEY_PATTERNS），免得误报。
    tests/ 除外：测试里有故意放的假钥匙（暗号），用来证明它们不出现在输出里。"""
    bad = []
    for p in _tracked_text_files("."):
        rel = p.relative_to(ROOT).as_posix()
        if rel.startswith("tests/"):
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue    # 图片、字体这类二进制文件
        for pat in KEY_PATTERNS:
            if pat.search(text):
                bad.append(f"{rel}（{pat.pattern[:16]}）")
    assert not bad, f"像钥匙的串：{bad}"


def test_cloud_code_and_docs_have_no_project_id():
    """云端代码和云端文档里的项目 id 只能是占位符（<项目id>、$SPARK_PROJECT 这类）。"""
    spec = ["cloud", "docs/cloud-api.md", ":(glob)docs/云端*"]
    for p in _tracked_text_files(*spec):
        text = p.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r"projects/([^/\s\"'`)]+)", text):
            assert m.group(1).startswith(("<", "$", "{")), f"{p.name}：projects/{m.group(1)}"
        for m in re.finditer(r"--project[= ]([^\s\\`]+)", text):
            val = m.group(1).strip("\"'")
            assert val.startswith(("<", "$", "{")) or val == "debian-cloud", f"{p.name}：--project={val}"


@pytest.mark.parametrize("path", _files(), ids=lambda p: p.name)
def test_no_email_addresses(path):
    found = EMAIL.findall(_text(path))
    assert not found, f"{path.name} 里有邮箱：{found}"


@pytest.mark.parametrize("path", _files(), ids=lambda p: p.name)
def test_no_real_domains(path):
    bad = []
    for m in HOSTNAME.finditer(_text(path)):
        host, tld = m.group(1), m.group(2).lower()
        if tld in TLDS and not _allowed_domain(host):
            bad.append(host)
    assert not bad, f"{path.name} 里有真实域名（要用 <你的域名> 这类占位符）：{sorted(set(bad))}"


# 127.0.0.0/8、0.0.0.0/0、IAP 网段（防火墙）；其余是 worker 单元挡住的网段（元数据服务器 169.254.169.254 在
# 169.254.0.0/16 里，host-install.sh 把它写成 systemd-resolved 的上游 DNS）
ALLOWED_NETS = [ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "0.0.0.0/0", "35.235.240.0/20", "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "169.254.0.0/16",
    "172.16.0.0/12", "192.168.0.0/16", "127.0.0.53/32", "127.0.0.2/32", "192.0.0.0/24", "198.18.0.0/15",
    "224.0.0.0/4", "240.0.0.0/4")]


@pytest.mark.parametrize("path", _files(), ids=lambda p: p.name)
def test_no_unexpected_ip_addresses(path):
    for m in re.finditer(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?:/(\d{1,2}))?(?![\d.])", _text(path)):
        ip, prefix = m.group(1), m.group(2)
        try:
            net = ipaddress.ip_network(f"{ip}/{prefix}" if prefix else ip, strict=False)
        except ValueError:
            continue    # 像 3.15.2 这样的版本号不是 IP（只有三段，正则也不会匹配）
        if prefix:
            ok = net in ALLOWED_NETS
        else:
            ok = any(net.subnet_of(n) for n in ALLOWED_NETS if n.prefixlen > 0)
        assert ok, f"{path.name} 里有没核对过的 IP：{m.group(0)}"


@pytest.mark.parametrize("path", _files(), ids=lambda p: p.name)
def test_project_id_is_placeholder(path):
    text = _text(path)
    for m in re.finditer(r"projects/([^/\s\"']+)", text):
        val = m.group(1)
        assert val.startswith(("<", "$", "{")), f"{path.name} 里写了真实的项目 id：projects/{val}"
    for m in re.finditer(r"--project[= ]([^\s\\]+)", text):
        val = m.group(1).strip("\"'")
        assert val.startswith(("<", "$", "{")) or val == "debian-cloud", f"{path.name}：--project={val}"
    for m in re.finditer(r"^\s*PROJECT=(.*)$", text, re.M):
        assert m.group(1).strip().strip("'\"") == "<项目id>", f"{path.name}：PROJECT 要是占位符"
    for m in re.finditer(r"^\s*(DOMAIN|ALERT_EMAIL)=(.*)$", text, re.M):
        assert m.group(2).strip().split()[0].strip("'\"").startswith("<"), f"{path.name}：{m.group(1)} 要是占位符"


def test_readme_marks_who_does_what():
    text = _text(README)
    # 管理员本人做的：放钥匙、注册测试账号、点告警邮件验证
    for step in ("放钥匙", "注册测试账号", "验证邮件"):
        assert any(step in line and "【管理员本人】" in line for line in text.splitlines()), step
    # 项目负责人做的，单独一节：开计费、买域名、给管理员授权
    sec = text.split("## 项目负责人要做的事", 1)[1].split("\n## ", 1)[0]
    for step in ("计费", "域名", "授权"):
        assert step in sec, step
    for script in ("gcp/cloud-setup.sh", "gcp/release.sh", "gcp/rollback.sh", "gcp/console-tunnel.sh", "gcp/status.sh",
                   "ssh-tunnel.sh", "host-install.sh", "spark-release", "keys.env"):
        assert script in text, script
    assert "spark-cloud.env.example" in text and "不要提交" in text


# ---------------------------------------------------------------- 取钥匙脚本

def _code_lines(path: pathlib.Path) -> list[str]:
    """去掉注释和空行。"""
    out = []
    for line in _text(path).splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        out.append(s)
    return out


@pytest.mark.parametrize("path", SCRIPTS, ids=lambda p: p.name)
def test_scripts_strict_mode_no_xtrace(path):
    text = _text(path)
    first = text.splitlines()[0]
    assert first == "#!/usr/bin/env bash", first
    code = _code_lines(path)
    assert "set -euo pipefail" in code
    for line in code:
        assert not re.search(r"\bset\s+(-[a-z]*x|-o\s+xtrace)\b", line), f"{path.name}：{line}"
        assert "BASH_XTRACEFD" not in line


@pytest.mark.parametrize("path", SCRIPTS, ids=lambda p: p.name)
def test_scripts_executable(path):
    assert os.stat(path).st_mode & stat.S_IXUSR, f"{path.name} 没有执行权限"


SECRET_VARS = ("secret_value", "openrouter_key", "asr_key", "smtp_password")


def test_fetch_secrets_never_prints_keys():
    code = _code_lines(FETCH)
    refs = [line for line in code if any(f"${v}" in line or "${" + v in line for v in SECRET_VARS)]
    assert refs
    for line in refs:
        assert not re.search(r"\becho\b", line), f"echo 了钥匙变量：{line}"
        assert "logger" not in line and "tee" not in line, line
        if re.match(r"printf\b", line):
            # 只许写进临时文件的那两行；它们在 { … } >"$tmp_file" 里
            assert "SPARK_CLOUD_" in line, line
    # 两行 printf 在一个 { } 块里，块的输出重定向到临时文件
    text = _text(FETCH)
    block = re.search(r"\{\n(\s*printf 'SPARK_CLOUD_[^\n]*\n)+\s*\}\s*>\"\$tmp_file\"", text)
    assert block, "写钥匙的 printf 要整块重定向到 $tmp_file"
    # worker 模式两行，发信模式（--mailer）一行
    assert len(re.findall(r"printf 'SPARK_CLOUD_", text)) == 3
    assert re.search(r"\{\n\s*printf 'SPARK_CLOUD_SMTP_PASSWORD=%s\\n' \"\$smtp_password\"\n\s*\}\s*>\"\$tmp_file\"", text)


def test_fetch_secrets_umask_before_any_write():
    code = _code_lines(FETCH)
    umask_at = code.index("umask 077")
    for i, line in enumerate(code):
        if re.search(r"(^|[^0-9&])>\s*\"?\$", line) or re.search(r"\b(mkdir|mktemp|install|touch)\b", line):
            if "/dev/null" in line:
                continue
            assert i > umask_at, f"写文件在 umask 077 之前：{line}"
    assert code.index("set -euo pipefail") < umask_at


def test_fetch_secrets_writes_the_names_policy_reads():
    text = _text(FETCH)
    names = set(re.findall(r"printf '(SPARK_CLOUD_[A-Z_]+)=%s", text))
    assert names == {policy.ENV_OPENROUTER_KEY, policy.ENV_ASR_KEY, config.ENV_SMTP_PASSWORD}
    # 密钥名 = <部署名>-<后缀>：后缀写在这里，部署名从 site.env 读（默认 spark）
    for suffix in ("smtp-password", "openrouter-key", "asr-key"):
        assert f'secret_name {suffix}' in text, suffix
    assert "mailer.env" in text and "SPARK_DEPLOY_NAME" in text
    assert "/run/spark" in text and "secrets.env" in text
    assert "CLOUDSDK_CORE_DISABLE_FILE_LOGGING=1" in text
    # gcloud 的临时配置目录（会有访问令牌）建在 root 的 0700 目录里，不跟着单元给的 TMPDIR 落到数据盘
    assert re.search(r'mktemp -d "\$OUT_DIR/', text)
    assert "unset TMPDIR" in text


def _bash():
    b = shutil.which("bash")
    if not b:
        pytest.skip("没有 bash")
    return b


FAKE_OR = "fake-openrouter-Zq7"   # 测试用的假值，不是钥匙
FAKE_ASR = "fake-asr-Wk3"


def _fake_gcloud(tmp_path, body: str) -> pathlib.Path:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    g = bindir / "gcloud"
    g.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    g.chmod(0o755)
    return bindir


def _run_fetch(tmp_path, bindir):
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "SPARK_SECRETS_DIR": str(tmp_path / "run" / "spark"),
           "HOME": str(tmp_path), "TMPDIR": str(tmp_path)}
    return subprocess.run([_bash(), str(FETCH)], env=env, capture_output=True, text=True, timeout=30)


def test_fetch_secrets_runs_with_fake_gcloud(tmp_path):
    bindir = _fake_gcloud(tmp_path, f"""
case "$*" in
  *--secret=spark-openrouter-key*) printf '%s\\n' '{FAKE_OR}' ;;
  *--secret=spark-asr-key*) printf '%s' '{FAKE_ASR}' ;;
  *) exit 3 ;;
esac
""")
    r = _run_fetch(tmp_path, bindir)
    assert r.returncode == 0, r.stderr
    for out in (r.stdout, r.stderr):
        assert FAKE_OR not in out and FAKE_ASR not in out
    assert r.stdout == ""
    out = tmp_path / "run" / "spark" / "secrets.env"
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(out.parent).st_mode) == 0o700
    assert out.read_text() == f"{policy.ENV_OPENROUTER_KEY}={FAKE_OR}\n{policy.ENV_ASR_KEY}={FAKE_ASR}\n"
    assert sorted(os.listdir(out.parent)) == ["secrets.env"]


@pytest.mark.parametrize("bad", ["has space", "quote\"x", "dollar$x", "back\\\\slash"])
def test_fetch_secrets_rejects_odd_characters(tmp_path, bad):
    bindir = _fake_gcloud(tmp_path, f"""
case "$*" in
  *--secret=spark-openrouter-key*) printf '%s' '{bad}' ;;
  *) printf '%s' '{FAKE_ASR}' ;;
esac
""")
    r = _run_fetch(tmp_path, bindir)
    assert r.returncode != 0
    assert bad not in r.stdout + r.stderr
    assert "spark-openrouter-key" in r.stderr
    assert not (tmp_path / "run" / "spark" / "secrets.env").exists()


def test_fetch_secrets_fails_when_gcloud_fails(tmp_path):
    bindir = _fake_gcloud(tmp_path, "echo 'PERMISSION_DENIED' >&2; exit 1\n")
    r = _run_fetch(tmp_path, bindir)
    assert r.returncode != 0
    assert "spark-openrouter-key" in r.stderr
    assert not (tmp_path / "run" / "spark" / "secrets.env").exists()


def test_fetch_secrets_multiline_value_rejected(tmp_path):
    bindir = _fake_gcloud(tmp_path, f"printf '%s\\n%s\\n' '{FAKE_OR}' 'second-line'\n")
    r = _run_fetch(tmp_path, bindir)
    assert r.returncode != 0
    assert FAKE_OR not in r.stdout + r.stderr
    assert not (tmp_path / "run" / "spark" / "secrets.env").exists()


# ---------------------------------------------------------------- systemd 单元

def parse_unit(path: pathlib.Path) -> dict:
    """{段名: [(键, 值), …]}。同一个键可以出现多次（Environment=）。"""
    sections, cur = {}, None
    for line in _text(path).splitlines():
        s = line.strip()
        if not s or s.startswith(("#", ";")):
            continue
        if s.startswith("[") and s.endswith("]"):
            cur = s[1:-1]
            sections.setdefault(cur, [])
            continue
        assert cur is not None, f"{path.name}：段外有内容：{s}"
        assert "=" in s, f"{path.name}：不是 键=值：{s}"
        k, v = s.split("=", 1)
        sections[cur].append((k.strip(), v.strip()))
    return sections


def values(unit: dict, section: str, key: str) -> list[str]:
    return [v for k, v in unit.get(section, []) if k == key]


def one(unit: dict, section: str, key: str) -> str:
    vals = values(unit, section, key)
    assert len(vals) == 1, f"{section}/{key}：{vals}"
    return vals[0]


def env_of(unit: dict) -> dict:
    out = {}
    for v in values(unit, "Service", "Environment"):
        k, _, val = v.partition("=")
        out[k] = val
    return out


HARDENING = {   # 方案 9.2 节第 18 步
    "NoNewPrivileges": "yes",
    "ProtectSystem": "strict",
    "ReadWritePaths": "/mnt/spark",
    "PrivateTmp": "yes",
    "ProtectHome": "yes",
}


MAILER_UNIT = DEPLOY / "spark-mailer.service"
MAILER_SECRETS_UNIT = DEPLOY / "spark-mailer-secrets.service"


@pytest.mark.parametrize("path", (API_UNIT, WORKER_UNIT, CONSOLE_UNIT, MAILER_UNIT), ids=lambda p: p.name)
def test_service_units_common(path):
    u = parse_unit(path)
    assert set(u) == {"Unit", "Service", "Install"}
    assert one(u, "Service", "User") == "spark"
    assert one(u, "Service", "Group") == "spark"
    assert one(u, "Service", "WorkingDirectory") == "/opt/spark/app"
    assert one(u, "Service", "Restart") == "on-failure"
    assert one(u, "Service", "RestartSec") == "5"
    for k, v in HARDENING.items():
        assert one(u, "Service", k) == v, k
    assert one(u, "Service", "CapabilityBoundingSet") == ""
    env = env_of(u)
    assert env[config.ENV_DATA_ROOT] == "/mnt/spark"
    assert env["TZ"] == "Europe/London"
    assert env["PYTHONUNBUFFERED"] == "1"
    assert one(u, "Unit", "RequiresMountsFor") == "/mnt/spark"
    assert one(u, "Unit", "AssertPathIsMountPoint") == "/mnt/spark"
    assert one(u, "Install", "WantedBy") == "multi-user.target"


@pytest.mark.parametrize("path", (API_UNIT, WORKER_UNIT, CONSOLE_UNIT, BACKUP_UNIT, MAILER_UNIT),
                         ids=lambda p: p.name)
def test_units_do_not_set_personal_paths(path):
    text = _text(path)
    for name in ("SPARK_HOME", "SPARK_VAULT", "SPARK_SETTINGS_FILE"):
        assert name not in text, f"{path.name} 里出现了 {name}"


def test_api_unit_has_no_secrets():
    u = parse_unit(API_UNIT)
    text = _text(API_UNIT)
    # EnvironmentFile 只有站点设置 site.env（不保密：主域名、旧域名、部署名）；没有钥匙文件
    # 行首的 -：site.env 不在也能起（从 v0.1.1 首次升级、旧 spark-release 中途停下时还没有它）
    assert values(u, "Service", "EnvironmentFile") == ["-/etc/spark/site.env"]
    assert not values(u, "Service", "ExecStartPre")
    assert "secrets" not in text and "fetch-secrets" not in text
    assert "OPENROUTER" not in text and "ASR_API_KEY" not in text
    assert one(u, "Service", "ExecStart") == "/opt/spark/app/venv/bin/python /opt/spark/app/bin/spark-cloud api"
    assert one(u, "Service", "IPAddressDeny") == "any"
    assert one(u, "Service", "IPAddressAllow") == "localhost"
    # 两个进程同是 spark 用户：接口进程要有自己的 PID 命名空间，读不到 worker 的 /proc/<pid>/environ
    assert one(u, "Service", "PrivatePIDs") == "yes"


# 接口单元里跟进程本身有关、管理后台可以不一样的键；其余的键（加固项、重启策略、挂载条件）两个单元要一样
_API_ONLY_KEYS = {("Unit", "Description"), ("Service", "ExecStart"), ("Service", "EnvironmentFile"),
                  ("Service", "LoadCredential")}


def _unit_pairs(unit: dict) -> set:
    # 工作台的密钥文件只给接口单元（加密用户提交的密钥）；管理后台不读它
    wb = {("Service", "SupplementaryGroups", "spark-wb"),
          ("Service", "Environment", "SPARK_CLOUD_REPORT_KEY_FILE=/etc/spark/report.key")}
    return {(sec, k, v) for sec, items in unit.items() for k, v in items
            if (sec, k) not in _API_ONLY_KEYS and (sec, k, v) not in wb}


def test_console_unit_like_api_without_secrets():
    """第 2 步方案 7.2 节第 9 批的验收：没有钥匙文件，IPAddressDeny=any，没有 SPARK_HOME 这几个环境变量。"""
    u = parse_unit(CONSOLE_UNIT)
    text = _text(CONSOLE_UNIT)
    # 没有模型的钥匙文件，也不取钥匙。EnvironmentFile 只有站点设置（v0.3 第 d 批：公网模式按它核对 Host）；
    # LoadCredential 只有两步验证的加密钥匙
    assert values(u, "Service", "EnvironmentFile") == ["-/etc/spark/site.env"]
    assert values(u, "Service", "LoadCredential") == ["console-totp.key:/etc/spark/console-totp.key"]
    assert not values(u, "Service", "ExecStartPre")
    assert not values(u, "Unit", "Requires")
    code = "\n".join(f"{k}={v}" for items in u.values() for k, v in items)
    for word in ("secrets", "fetch-secrets", "OPENROUTER", "API_KEY", "keys.env"):
        assert word not in code, word
    # 不联网，只跟本机说话
    assert one(u, "Service", "IPAddressDeny") == "any"
    assert one(u, "Service", "IPAddressAllow") == "localhost"
    assert one(u, "Service", "PrivatePIDs") == "yes"
    # 不设个人版的三个目录变量；端口也不经环境变量给（只认 cloud.json 或默认 8781）
    for name in ("SPARK_HOME", "SPARK_VAULT", "SPARK_SETTINGS_FILE"):
        assert name not in text, name
    assert set(env_of(u)) == {config.ENV_DATA_ROOT, "TZ", "PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE"}
    assert one(u, "Service", "ExecStart") == "/opt/spark/app/venv/bin/python /opt/spark/app/bin/spark-cloud console"
    assert not values(u, "Service", "ExecStartPost") and not values(u, "Service", "ExecStopPost")
    # 加固项照 spark-api.service：除了说明和启动命令，两个单元逐项一样
    api, console = _unit_pairs(parse_unit(API_UNIT)), _unit_pairs(u)
    assert api == console, {"只在接口单元里": sorted(api - console), "只在管理后台单元里": sorted(console - api)}


def test_worker_unit_reads_secrets_only_via_fetch():
    u = parse_unit(WORKER_UNIT)
    # 取钥匙在 spark-secrets.service 里（worker 单元的 IPAddressDeny 会挡住 ExecStartPre=+）
    assert not values(u, "Service", "ExecStartPre")
    assert one(u, "Unit", "Requires") == "spark-secrets.service"
    secrets_unit = parse_unit(DEPLOY / "spark-secrets.service")
    assert one(secrets_unit, "Service", "ExecStart") == "/opt/spark/bin/fetch-secrets"
    assert one(u, "Service", "EnvironmentFile") == "-/run/spark/secrets.env"
    assert one(u, "Service", "ExecStopPost") == "+/bin/rm -f /run/spark/secrets.env"
    assert one(u, "Service", "ExecStartPost") == "+/bin/rm -f /run/spark/secrets.env"
    assert one(u, "Service", "ExecStart") == "/opt/spark/app/venv/bin/python /opt/spark/app/bin/spark-cloud worker"
    timeout = one(u, "Service", "TimeoutStopSec")
    m = re.fullmatch(r"(\d+)(min|s)?", timeout)
    assert m and int(m.group(1)) * (60 if m.group(2) == "min" else 1) >= 300, timeout
    # 钥匙不写在单元里
    for k, v in u["Service"]:
        assert "API_KEY" not in v, f"{k}={v}"


def test_unit_env_names_match_config():
    known = {getattr(config, n) for n in dir(config) if n.startswith("ENV_")}
    known |= {policy.ENV_OPENROUTER_KEY, policy.ENV_ASR_KEY, report_jobs.KEY_ENV}
    for path in _files():
        for name in re.findall(r"\bSPARK_CLOUD_[A-Z_]+\b", _text(path)):
            assert name in known, f"{path.name} 里的 {name} 不在 cloud/config.py、policy.py 里"
    assert config.ENV_DATA_ROOT == "SPARK_CLOUD_DATA"


def test_backup_unit_and_timer():
    u = parse_unit(BACKUP_UNIT)
    assert one(u, "Service", "Type") == "oneshot"
    assert one(u, "Service", "User") == "spark"
    assert one(u, "Service", "ExecStart") == "/opt/spark/bin/backup-db /mnt/spark"
    assert one(u, "Service", "NoNewPrivileges") == "yes"
    assert one(u, "Service", "ProtectSystem") == "strict"
    assert one(u, "Service", "ReadWritePaths") == "/mnt/spark/db"
    assert one(u, "Service", "PrivateNetwork") == "yes"
    assert not values(u, "Service", "EnvironmentFile")
    t = parse_unit(BACKUP_TIMER)
    assert one(t, "Timer", "Unit") == "spark-db-backup.service"
    assert one(t, "Timer", "Persistent") == "true"
    assert re.fullmatch(r"\*-\*-\* 0[0-2]:\d\d:00 Europe/London", one(t, "Timer", "OnCalendar"))
    assert one(t, "Install", "WantedBy") == "timers.target"


def test_backup_uses_online_backup_not_copy():
    code = _code_lines(BACKUP)
    joined = "\n".join(code)
    assert re.search(r"sqlite3 .*\.backup", joined)
    assert "integrity_check" in joined
    assert "umask 077" in code
    for line in code:
        assert not re.match(r"(cp|rsync|dd|cat)\b", line), f"不能直接拷库文件：{line}"


# ---------------------------------------------------------------- Caddy

_CONSOLE_SNIPPET = re.compile(r"^\(spark_console_public\) \{\n.*?^\}\n", re.M | re.S)


def _caddy_all_code() -> str:
    return "\n".join(line for line in _text(CADDYFILE).splitlines() if not line.strip().startswith("#")) + "\n"


def _caddy_code() -> str:
    """Caddyfile 去掉注释，再去掉管理后台的公网入口片段 spark_console_public（v0.3 第 d 批，
    只有开关打开时由 spark-sites.caddy import；tests/test_cloud_deploy_console_public.py 单独核对它）。
    剩下的部分：站点块 spark_site 和全局设置，跟第 d 批以前一样不通向管理后台。"""
    code, n = _CONSOLE_SNIPPET.subn("", _caddy_all_code())
    assert n == 1, "没有片段 spark_console_public"
    return code


def _caddy_text_without_console_snippet() -> str:
    """含注释的全文，去掉片段 spark_console_public 和紧挨在它上面的那段注释。"""
    text = _text(CADDYFILE)
    head, rest = text.split("(spark_console_public) {\n", 1)
    head = head.rstrip("\n").rsplit("\n\n", 1)[0] + "\n\n"
    return head + rest.split("\n}\n", 1)[1]


def _handle_block(code: str, matcher: str) -> str:
    m = re.search(rf"^\thandle {re.escape(matcher)} \{{\n(.*?)^\t\}}", code, re.M | re.S)
    assert m, f"没有 handle {matcher}"
    return m.group(1)


def test_caddy_only_proxies_api_v1():
    code = _caddy_code()
    proxies = re.findall(r"reverse_proxy\s+(\S+)", code)
    assert proxies == [f"127.0.0.1:{config.DEFAULT_PORT}"] * 6
    handles = re.findall(r"^\s*handle(?:\s+([^\s{]+))?\s*\{", code, re.M)
    assert handles == ["@private_put", "@clip_create", "@clip_image", "@workbench_audio", "@fetch_result", "@api_other", "@reset_page", ""], handles
    # 各个 reverse_proxy 在单独的 handle 里；@api_other 只管 /api/v1/*；兜底那一块回 404
    for name in ("@private_put", "@clip_create", "@clip_image", "@workbench_audio", "@fetch_result", "@api_other"):
        assert "reverse_proxy" in _handle_block(code, name)
    other = [line.strip() for line in _matcher_body(code, "@api_other").splitlines() if line.strip()]
    assert other == ["path /api/v1/*", *NOT_BIG_LINES], other
    tail = code.split("\n\thandle {", 1)[1]
    assert re.match(r"\s*respond 404\s*\}", tail)
    for word in ("php_fastcgi", "redir", "route"):
        assert not re.search(rf"^\s*{word}\b", code, re.M), word
    # import 只有一条：主域名加旧域名的站点块，由主机上的 spark-release 从 site.env 生成（见 Caddyfile 开头的说明）
    assert re.findall(r"^\s*import\s+(\S+)", code, re.M) == ["/etc/caddy/spark-sites.caddy"]
    # file_server 只在找回密码网页那一段里（见 test_caddy_reset_page_*）
    assert len(re.findall(r"^\s*file_server\b", code, re.M)) == 1
    assert "file_server" in _handle_block(code, "@reset_page")


_SIZE_UNITS = {"KiB": 1024, "MiB": 1024 * 1024}


def _body_limits(code: str) -> dict:
    """{匹配器名: 字节数}。request_body 必须都带命名匹配器，大小只认 KiB、MiB（跟接口进程按 1024 算一致）。"""
    out = {}
    blocks = re.findall(r"^\s*request_body\b([^{\n]*)\{([^}]*)\}", code, re.M)
    for matcher, body in blocks:
        matcher = matcher.strip()
        assert re.fullmatch(r"@[a-z_]+", matcher), f"request_body 要带命名匹配器：{matcher!r}"
        m = re.fullmatch(r"\s*max_size\s+(\d+)(KiB|MiB)\s*", body)
        assert m, f"request_body {matcher} 里只写 max_size <数>KiB|MiB：{body!r}"
        assert matcher not in out, matcher
        out[matcher] = int(m.group(1)) * _SIZE_UNITS[m.group(2)]
    return out


def _matcher_body(code: str, name: str) -> str:
    m = re.search(rf"^\s*{re.escape(name)}\s*\{{\n(.*?)^\t\}}", code, re.M | re.S)
    assert m, f"没有匹配器 {name}"
    return m.group(1)


PRIVATE_PUT_LINES = ["method PUT", "path /api/v1/private/file"]
CLIP_CREATE_LINES = ["method POST", "path /api/v1/square/clips"]
CLIP_IMAGE_LINES = ["method PUT", "path_regexp ^/api/v1/square/clips/[^/]+/images/[^/]+$"]
WORKBENCH_AUDIO_LINES = ["method POST", "path /api/v1/workbench/transcriptions"]
FETCH_RESULT_LINES = ["method PUT", "path_regexp ^/api/v1/fetch/[^/]+/result$"]
NOT_BIG_LINES = ["not {", *PRIVATE_PUT_LINES, "}", "not {", *CLIP_CREATE_LINES, "}", "not {", *CLIP_IMAGE_LINES, "}",
                 "not {", *WORKBENCH_AUDIO_LINES, "}", "not {", *FETCH_RESULT_LINES, "}"]


def test_caddy_body_limit_matches_api():
    from cloud.api import app as api_app
    from cloud.api import square_clips as api_clips
    from cloud.private import audio, files as private_files
    from cloud.public import subtitles
    code = _caddy_code()
    limits = _body_limits(code)
    assert set(limits) == {"@private_put", "@clip_create", "@clip_image", "@workbench_audio", "@fetch_result", "@not_private_put"}, limits
    # 剪藏推荐的两条（v0.3 审查后补）：跟接口进程放大后的上限一样
    assert limits["@clip_create"] == api_clips.CREATE_BODY_MAX
    assert limits["@clip_image"] == api_clips.IMAGE_BODY_MAX
    assert limits["@workbench_audio"] == audio.MAX_REQUEST_BYTES
    assert limits["@fetch_result"] == subtitles.MAX_BYTES
    for name, want in (("@clip_create", CLIP_CREATE_LINES), ("@clip_image", CLIP_IMAGE_LINES),
                       ("@workbench_audio", WORKBENCH_AUDIO_LINES), ("@fetch_result", FETCH_RESULT_LINES)):
        got = [line.strip() for line in _matcher_body(code, name).splitlines() if line.strip()]
        assert got == want, (name, got)
    # 其余路径：跟接口进程的 MAX_BODY_BYTES 一样
    assert limits["@not_private_put"] == api_app.MAX_BODY_BYTES
    # 私有区写文件（v0.4 第 2 批）：跟三项上限里最大的一样（默认是 private_pdf_mb 的 50；接口进程按扩展名分别限）
    biggest = max(config.DEFAULT_PRIVATE_FILE_MB, config.DEFAULT_PRIVATE_IMAGE_MB, config.DEFAULT_PRIVATE_PDF_MB)
    assert limits["@private_put"] == biggest * private_files.MB == 50 * private_files.MB
    assert private_files.Limits().max_upload_bytes == limits["@private_put"]
    assert max(private_files.Limits().upload_types().values()) == limits["@private_put"]
    # 两个匹配器互斥：一个是「PUT 且路径是 /api/v1/private/file」，另一个是它的 not。
    # 两段都套上时 Caddy 生效的是小的那个，8 MiB 就白放了
    put = [line.strip() for line in _matcher_body(code, "@private_put").splitlines() if line.strip()]
    assert put == PRIVATE_PUT_LINES, put
    neg = [line.strip() for line in _matcher_body(code, "@not_private_put").splitlines() if line.strip()]
    assert neg == NOT_BIG_LINES, neg
    # 不在 handle 里另设上限，也没有不带匹配器的 request_body
    assert len(re.findall(r"^\s*request_body\b", code, re.M)) == 6


def test_caddy_buffers_bodies_except_private_put():
    """第 2 步第 9 批审查：别的 /api/v1/* 由 Caddy 收完请求体再转（慢慢发占不住接口进程的线程）；
    私有区写文件不缓冲（缓冲 8 MiB 占 Caddy 内存）。缓冲的大小跟 64 KiB 上限一样。"""
    from cloud.api import app as api_app
    code = _caddy_code()
    other = _handle_block(code, "@api_other")
    m = re.findall(r"^\s*request_buffers\s+(\d+)(KiB|MiB)\s*$", other, re.M)
    assert len(m) == 1, other
    assert int(m[0][0]) * _SIZE_UNITS[m[0][1]] == api_app.MAX_BODY_BYTES
    for name in ("@private_put", "@clip_create", "@clip_image", "@workbench_audio", "@fetch_result"):
        assert "request_buffers" not in _handle_block(code, name)
        assert "header_up X-Forwarded-For {remote_host}" in _handle_block(code, name)
        assert "header_up Host {host}" in _handle_block(code, name)
    assert len(re.findall(r"^\s*request_buffers\b", code, re.M)) == 1
    for word in ("response_buffers", "flush_interval"):
        assert word not in code, word
    # 两个 handle 的匹配条件互斥：@private_put 是「PUT 且路径对」，@api_other 带着它的 not
    put = [line.strip() for line in _matcher_body(code, "@private_put").splitlines() if line.strip()]
    assert put == PRIVATE_PUT_LINES


def test_api_and_console_units_cap_threads():
    for path in (API_UNIT, CONSOLE_UNIT):
        n = int(one(parse_unit(path), "Service", "TasksMax"))
        assert 64 <= n <= 1024, (path.name, n)


def test_caddy_private_put_path_is_the_api_route():
    """Caddy 放大上限的那条路径，就是接口进程里放大上限的那个端点（cloud/api/app.py 的 PRIVATE_PUT_ENDPOINT）。"""
    from cloud.api import app as api_app
    app = api_app.create_app("/nonexistent", "spark.example.com")
    rules = [r for r in app.url_map.iter_rules() if r.endpoint == api_app.PRIVATE_PUT_ENDPOINT]
    assert len(rules) == 1
    assert rules[0].rule == PRIVATE_PUT_LINES[1].split(" ", 1)[1]
    assert set(rules[0].methods) - {"HEAD", "OPTIONS"} == {"PUT"}


def test_caddy_clip_paths_are_the_api_routes():
    """Caddy 放大上限的剪藏两条，就是接口进程里放大上限的两个端点（cloud/api/square_clips.py）。"""
    from cloud.api import app as api_app
    from cloud.api import square_clips as api_clips
    app = api_app.create_app("/nonexistent", "spark.example.com")
    by_ep = {r.endpoint: r for r in app.url_map.iter_rules()}
    create = by_ep[api_clips.CREATE_ENDPOINT]
    assert create.rule == CLIP_CREATE_LINES[1].split(" ", 1)[1]
    assert set(create.methods) - {"HEAD", "OPTIONS"} == {"POST"}
    image = by_ep[api_clips.IMAGE_ENDPOINT]
    assert set(image.methods) - {"HEAD", "OPTIONS"} == {"PUT"}
    pattern = re.compile(CLIP_IMAGE_LINES[1].split(" ", 1)[1])
    sample = image.rule.replace("<draft_id>", "0123abcd").replace("<name>", "0123456789abcdef.png")
    assert pattern.fullmatch(sample), (image.rule, sample)
    assert not pattern.fullmatch("/api/v1/square/clips/x/images/a/b")
    assert not pattern.fullmatch("/api/v1/square/clips/x/publish")


def test_caddy_read_body_long_enough_for_private_file():
    """read_body 是整个站点的时限（理由写在 Caddyfile 的注释里）。v0.4 第 2 批：300 秒，
    50 MiB 的 PDF 在 1.4 Mbit/s 上行传得完，8 MiB 的 .md 在 0.6 Mbit/s 也传得完。"""
    m = re.search(r"^\s*read_body\s+(\d+)(s|m)\s*$", _caddy_code(), re.M)
    assert m
    seconds = int(m.group(1)) * (60 if m.group(2) == "m" else 1)
    assert seconds == 300, seconds
    assert config.DEFAULT_PRIVATE_FILE_MB * 8 / 0.6 <= seconds        # 兆比特 ÷ 每秒兆比特
    assert config.DEFAULT_PRIVATE_PDF_MB * 8 / 1.4 <= seconds
    # write 的时限从读完请求头算起，含读请求体的时间：要比 read_body 长，不然大文件写进去了、回应发不出去
    w = re.search(r"^\s*write\s+(\d+)(s|m)\s*$", _caddy_code(), re.M)
    assert w
    assert int(w.group(1)) * (60 if w.group(2) == "m" else 1) >= seconds + 15


def test_caddy_has_no_route_to_console():
    """第 2 步方案 4.2 节：管理后台不经 Caddy。Caddyfile 里（含注释）不出现它的端口，也不转给 8780 以外的地方。"""
    text = _caddy_text_without_console_snippet()
    assert str(config.DEFAULT_CONSOLE_PORT) not in text
    code = _caddy_code()
    assert set(re.findall(r"reverse_proxy\s+(\S+)", code)) == {f"127.0.0.1:{config.DEFAULT_PORT}"}
    for word in ("console", "login", "admin", "/spend"):
        assert not re.search(rf"^\s*(handle|handle_path|route|reverse_proxy|@\w+)\b[^\n]*{word}", code, re.M | re.I), word
    # 端口写法（:8781、8781）在任何地方都不行；以后要对外开得另过安全审查（方案 8.2 第 4 条）
    assert not re.search(r"(?<!\d)87(8[1-9]|9\d)(?!\d)", code)


def test_caddy_hsts_logs_and_admin():
    code = _caddy_code()
    assert re.search(r'Strict-Transport-Security\s+"max-age=\d{7,}', code)
    assert "-Server" in code
    assert re.search(r"^\s*admin off\s*$", code, re.M)
    assert "request>headers delete" in code
    assert "resp_headers delete" in code
    assert "request>uri" in code
    assert "header_up X-Forwarded-For {remote_host}" in code
    # 域名不写在 Caddyfile 里：站点块是片段 spark_site，站点地址在生成的 /etc/caddy/spark-sites.caddy 里
    assert re.search(r"^\(spark_site\) \{$", code, re.M)
    assert "{$SPARK_DOMAIN}" not in code and "{$SPARK_CLOUD" not in code
    assert "disable_http_challenge" in code


def test_caddyfile_braces_balanced():
    depth = 0
    for ch in _caddy_code().replace("{$SPARK_DOMAIN}", "").replace("{remote_host}", "").replace("{host}", ""):
        depth += {"{": 1, "}": -1}.get(ch, 0)
        assert depth >= 0
    assert depth == 0


def test_caddy_validate_if_installed(tmp_path):
    caddy = shutil.which("caddy")
    if not caddy:
        pytest.skip("本机没装 caddy：在主机上核对")
    env = dict(os.environ, HOME=str(tmp_path), XDG_DATA_HOME=str(tmp_path))
    sites = tmp_path / "spark-sites.caddy"
    sites.write_text("spark.example.com old.example.com {\n\timport spark_site\n}\n", encoding="utf-8")
    cf = tmp_path / "Caddyfile"
    cf.write_text(_text(CADDYFILE).replace("/etc/caddy/spark-sites.caddy", str(sites)), encoding="utf-8")
    r = subprocess.run([caddy, "adapt", "--config", str(cf), "--adapter", "caddyfile"],
                       env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


# ---------------------------------------------------------------- 实跑：导出数据库

def test_backup_db_runs(tmp_path):
    if not shutil.which("sqlite3"):
        pytest.skip("没有 sqlite3")
    root = tmp_path / "data"
    (root / "db" / "backup").mkdir(parents=True)
    db = root / "db" / "spark.sqlite3"
    conn = sqlite3.connect(db, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(100)])
    # 再开一个没提交的写事务：在线备份不等它，拿到的是提交过的那一份
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO t VALUES (999)")
    old = root / "db" / "backup" / "spark-20000101-000000.sqlite3"
    old.write_bytes(b"x")
    os.utime(old, (0, 0))
    try:
        r = subprocess.run([_bash(), str(BACKUP), str(root)], capture_output=True, text=True, timeout=60,
                           env={"PATH": "/usr/bin:/bin", "SPARK_BACKUP_KEEP_DAYS": "14"})
    finally:
        conn.execute("ROLLBACK")
        conn.close()
    assert r.returncode == 0, r.stderr
    files = sorted((root / "db" / "backup").iterdir())
    assert len(files) == 1 and files[0].name.startswith("spark-") and files[0] != old
    assert stat.S_IMODE(os.stat(files[0]).st_mode) == 0o600
    c = sqlite3.connect(f"file:{files[0]}?mode=ro", uri=True)
    try:
        assert c.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert c.execute("SELECT count(*), max(x) FROM t").fetchone() == (100, 99)
    finally:
        c.close()


def test_backup_db_fails_without_db(tmp_path):
    r = subprocess.run([_bash(), str(BACKUP), str(tmp_path)], capture_output=True, text=True, timeout=30,
                       env={"PATH": "/usr/bin:/bin"})
    assert r.returncode != 0


# ---------------------------------------------------------------- 实跑：打发布包

def test_make_release_package_contents(tmp_path):
    if not shutil.which("git") or not (ROOT / ".git").exists():
        pytest.skip("不在 git 仓库里")
    head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True)
    if head.returncode != 0:
        pytest.skip("没有提交")
    r = subprocess.run([_bash(), str(MAKE_RELEASE), "HEAD", str(tmp_path)], capture_output=True, text=True,
                       timeout=120)
    assert r.returncode == 0, r.stderr
    short = head.stdout.strip()[:12]
    pkg = tmp_path / f"spark-{short}.tar.gz"
    assert pkg.exists() and (tmp_path / f"spark-{short}.tar.gz.sha256").exists()
    with tarfile.open(pkg) as tf:
        names = tf.getnames()
    prefix = f"spark-{short}/"
    assert all(n == prefix.rstrip("/") or n.startswith(prefix) for n in names)
    rel = {n[len(prefix):] for n in names if n.startswith(prefix)}
    for must in ("bin/spark-cloud", "cloud/__main__.py", "cloud/api/server.py", "cloud/worker/main.py",
                 "cloud/processing/seam.py", "core/__init__.py", "apps/__init__.py", "apps/summit/pipeline.py",
                 "apps/insight/pipeline.py", "apps/insight/llm.py", "apps/insight/vault.py",
                 "apps/insight/output_paths.py", "requirements.txt"):
        assert must in rel, must
    for n in rel:
        parts = n.split("/")
        assert not any(p.startswith(".") for p in parts if p), n
        assert "tests" not in parts and "node_modules" not in parts, n
        assert not parts[-1].startswith("test_") and parts[-1] != "conftest.py", n
        assert parts[0] in ("", "bin", "cloud", "core", "apps", "requirements.txt"), n
        if parts[0] == "apps" and len(parts) > 2:
            assert parts[1] in {"summit", "insight"}, n
            if parts[1] == "insight":
                assert len(parts) == 3 and parts[-1] in {
                    "__init__.py", "llm.py", "output_paths.py", "pipeline.py", "vault.py",
                }, n
    # 不覆盖已有的包
    again = subprocess.run([_bash(), str(MAKE_RELEASE), "HEAD", str(tmp_path)], capture_output=True, text=True,
                           timeout=120)
    assert again.returncode != 0


def test_make_release_refuses_output_inside_repo():
    if not shutil.which("git") or not (ROOT / ".git").exists():
        pytest.skip("不在 git 仓库里")
    r = subprocess.run([_bash(), str(MAKE_RELEASE), "HEAD", str(ROOT / "cloud")], capture_output=True, text=True,
                       timeout=60)
    assert r.returncode != 0
    assert "仓库里面" in r.stderr


# ---------------------------------------------------------------- 发邮件那一批：发信进程和它的密钥

def _nets(text):
    return {ipaddress.ip_network(x) for x in text.split()}


def test_mailer_unit_address_limits_like_worker():
    m, w = parse_unit(MAILER_UNIT), parse_unit(WORKER_UNIT)
    # 拒绝表跟 worker 逐项一样（挡元数据服务器、内网、本机）；放行表更紧：只有 127.0.0.53
    assert _nets(one(m, "Service", "IPAddressDeny")) == _nets(one(w, "Service", "IPAddressDeny"))
    allow = _nets(one(m, "Service", "IPAddressAllow"))
    assert allow == {ipaddress.ip_network("127.0.0.53/32")}
    assert allow <= _nets(one(w, "Service", "IPAddressAllow"))
    assert one(m, "Service", "BindReadOnlyPaths") == one(w, "Service", "BindReadOnlyPaths")
    assert one(m, "Service", "RestrictAddressFamilies") == one(w, "Service", "RestrictAddressFamilies")
    assert one(m, "Service", "SystemCallFilter") == "@system-service"
    assert one(m, "Service", "PrivatePIDs") == "yes"
    for key in ("ProtectProc", "PrivateDevices", "RestrictNamespaces", "NoNewPrivileges", "ProtectSystem"):
        assert one(m, "Service", key) == one(w, "Service", key), key


def test_mailer_unit_reads_only_its_own_secret_file():
    m = parse_unit(MAILER_UNIT)
    assert one(m, "Unit", "Requires") == "spark-mailer-secrets.service"
    assert "spark-mailer-secrets.service" in one(m, "Unit", "After").split()
    # SMTP 往哪儿登录：root 管的 /etc/spark/mailer.conf（spark 用户不能写）；密码：/run/spark/mailer.env
    # 站点设置 site.env（主域名，不保密）在前；mailer.conf、mailer.env 行首的 - 表示文件不在也不报错
    assert values(m, "Service", "EnvironmentFile") == ["-/etc/spark/site.env", "-/etc/spark/mailer.conf",
                                                       "-/run/spark/mailer.env"]
    assert one(m, "Service", "ExecStartPost") == "+/bin/rm -f /run/spark/mailer.env"
    assert one(m, "Service", "ExecStopPost") == "+/bin/rm -f /run/spark/mailer.env"
    assert one(m, "Service", "ExecStart") == "/opt/spark/app/venv/bin/python /opt/spark/app/bin/spark-cloud mailer"
    assert one(m, "Service", "RestartPreventExitStatus") == "2"
    code = "\n".join(f"{k}={v}" for items in m.values() for k, v in items)
    for word in ("secrets.env", "OPENROUTER", "ASR", "keys.env"):
        assert word not in code, word
    # worker 那边也碰不到 SMTP 密码
    w = "\n".join(f"{k}={v}" for items in parse_unit(WORKER_UNIT).values() for k, v in items)
    assert "mailer.env" not in w and "SMTP" not in w


def test_mailer_secrets_unit():
    s = parse_unit(MAILER_SECRETS_UNIT)
    assert set(s) == {"Unit", "Service"}, "不 enable：没有 [Install]"
    assert one(s, "Service", "ExecStart") == "/opt/spark/bin/fetch-secrets --mailer"
    assert one(s, "Service", "Type") == "oneshot" and one(s, "Service", "User") == "root"
    assert not values(s, "Service", "IPAddressDeny") and not values(s, "Service", "PrivateNetwork")
    old = parse_unit(DEPLOY / "spark-secrets.service")
    for key in ("RuntimeDirectory", "RuntimeDirectoryMode", "RuntimeDirectoryPreserve", "UMask"):
        assert one(s, "Service", key) == one(old, "Service", key), key


ALL_SECRETS = f"""
echo "$*" >> "$(dirname "$0")/asked"
case "$*" in
  *--secret=spark-openrouter-key*) printf '%s' '{FAKE_OR}' ;;
  *--secret=spark-asr-key*) printf '%s' '{FAKE_ASR}' ;;
  *--secret=spark-smtp-password*) printf '%s' 'fake-smtp-Pq8' ;;
  *) exit 3 ;;
esac
"""


def test_fetch_secrets_worker_mode_never_takes_smtp_password(tmp_path):
    bindir = _fake_gcloud(tmp_path, ALL_SECRETS)
    r = _run_fetch(tmp_path, bindir)
    assert r.returncode == 0, r.stderr
    out = (tmp_path / "run" / "spark" / "secrets.env").read_text()
    assert out == f"{policy.ENV_OPENROUTER_KEY}={FAKE_OR}\n{policy.ENV_ASR_KEY}={FAKE_ASR}\n"
    assert "SMTP" not in out and "fake-smtp-Pq8" not in out
    assert "spark-smtp-password" not in (bindir / "asked").read_text()
    assert not (tmp_path / "run" / "spark" / "mailer.env").exists()


def _run_fetch_mailer(tmp_path, bindir, keys_file=None):
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "SPARK_SECRETS_DIR": str(tmp_path / "run" / "spark"),
           "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
           "SPARK_MAILER_KEYS_FILE": str(keys_file or tmp_path / "no-such-file")}
    return subprocess.run([_bash(), str(FETCH), "--mailer"], env=env, capture_output=True, text=True, timeout=30)


def test_fetch_secrets_mailer_mode_writes_only_smtp_password(tmp_path):
    bindir = _fake_gcloud(tmp_path, ALL_SECRETS)
    r = _run_fetch_mailer(tmp_path, bindir)
    assert r.returncode == 0, r.stderr
    assert "fake-smtp-Pq8" not in r.stdout + r.stderr
    out = tmp_path / "run" / "spark" / "mailer.env"
    assert out.read_text() == f"{config.ENV_SMTP_PASSWORD}=fake-smtp-Pq8\n"
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600
    asked = (bindir / "asked").read_text()
    assert "spark-openrouter-key" not in asked and "spark-asr-key" not in asked
    assert not (tmp_path / "run" / "spark" / "secrets.env").exists()


def test_fetch_secrets_mailer_key_file_without_password_means_none(tmp_path):
    bindir = _fake_gcloud(tmp_path, "exit 9\n")              # 有钥匙文件就不调 gcloud
    keys = tmp_path / "mailer.env"
    keys.write_text("# 按 IP 授权的发信服务：不要密码\n", encoding="utf-8")
    keys.chmod(0o600)
    r = _run_fetch_mailer(tmp_path, bindir, keys)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "run" / "spark" / "mailer.env").read_text() == ""
    keys.write_text(f"{config.ENV_SMTP_PASSWORD}=fake-smtp-Pq8\n", encoding="utf-8")
    r = _run_fetch_mailer(tmp_path, bindir, keys)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "run" / "spark" / "mailer.env").read_text() == f"{config.ENV_SMTP_PASSWORD}=fake-smtp-Pq8\n"
    keys.write_text(f"{policy.ENV_OPENROUTER_KEY}={FAKE_OR}\n", encoding="utf-8")
    r = _run_fetch_mailer(tmp_path, bindir, keys)
    assert r.returncode != 0 and FAKE_OR not in r.stdout + r.stderr


def test_fetch_secrets_unknown_argument(tmp_path):
    r = subprocess.run([_bash(), str(FETCH), "--all"], capture_output=True, text=True, timeout=30,
                       env={"PATH": "/usr/bin:/bin", "SPARK_SECRETS_DIR": str(tmp_path / "run")})
    assert r.returncode == 2


def test_caddy_has_no_new_route_for_mail():
    """新的两条接口在 /api/v1/auth/ 下，走现有的 /api/v1/* 规则；Caddyfile 里没有为发信加的东西。"""
    code = _caddy_code()
    for word in ("mail", "forgot", "smtp", "password"):
        assert word not in code.lower(), word
    assert "path /api/v1/*" in _matcher_body(code, "@api_other")
    from cloud.api import app as api_app
    app = api_app.create_app("/nonexistent", "spark.example.com")
    rules = {r.rule for r in app.url_map.iter_rules()
             if r.endpoint in ("auth.forgot_password", "auth.reset_password")}
    assert rules == {"/api/v1/auth/password/forgot", "/api/v1/auth/password/reset"}
    assert {"auth.forgot_password", "auth.reset_password"} <= api_app.PUBLIC_ENDPOINTS


def test_ops_agent_config_collects_journald():
    text = _text(DEPLOY / "ops-agent.yaml")
    code = "\n".join(x for x in text.splitlines() if not x.lstrip().startswith("#"))
    assert "type: systemd_journald" in code and "type: exclude_logs" in code and "include_logs" not in code
    assert 'jsonPayload._SYSTEMD_UNIT =~ "^spark-"' in code
    assert 'NOT (jsonPayload._SYSTEMD_UNIT =~ "^spark-")' in code
    assert "default_pipeline:\n        receivers: []" in code
    assert "/etc/google-cloud-ops-agent/config.yaml" in text


def test_mailer_conf_example_has_only_the_four_smtp_keys_and_no_secret():
    text = _text(DEPLOY / "mailer.conf.example")
    kv = dict(line.split("=", 1) for line in text.splitlines() if line.strip() and not line.startswith("#"))
    assert kv == {"SPARK_CLOUD_SMTP_HOST": "smtp.sendgrid.net", "SPARK_CLOUD_SMTP_PORT": "587",
                  "SPARK_CLOUD_SMTP_SECURITY": "starttls", "SPARK_CLOUD_SMTP_USERNAME": "apikey"}
    assert "PASSWORD" not in "\n".join(kv)
    assert "root" in text and "0644" in text


def test_mailer_conf_is_not_written_by_install_or_release_scripts():
    # 两个主机脚本只提示、只核对，不往 /etc/spark/mailer.conf 写东西
    for name in ("host-install.sh", "host-release.sh"):
        for line in _text(DEPLOY / "scripts" / name).splitlines():
            if "mailer.conf" in line and not line.lstrip().startswith("#"):
                assert not re.search(r">|\btee\b|\bsed -i\b|\bcp\b|\binstall -", line.split("say ")[0]), line
    assert "mailer.conf" in _text(DEPLOY / "scripts" / "host-release.sh")


def test_worker_prints_heartbeat_line_without_prefix():
    # 心跳行跟告警行同样行首没有前缀；日志指标按这一行数
    from cloud import alerts
    assert alerts.HEARTBEAT_LINE == "SPARK_HEARTBEAT worker"
    setup = _text(DEPLOY / "scripts" / "gcp" / "cloud-setup.sh")
    assert f'jsonPayload.MESSAGE = "{alerts.HEARTBEAT_LINE}"' in setup
    assert 'jsonPayload._SYSTEMD_UNIT = "spark-worker.service"' in setup


# ---------------------------------------------------------------- 找回密码网页（静态文件）

RESET_PAGE_PATHS = ["/account/reset", "/account/reset/", "/account/reset/index.html",
                    "/account/reset/reset.js", "/account/reset/reset.css"]
RESET_WEB_DIR = ROOT / "cloud" / "web" / "reset"


def _reset_handle() -> str:
    return _handle_block(_caddy_code(), "@reset_page")


def test_caddy_reset_page_only_get_and_head_and_only_its_paths():
    code = _caddy_code()
    body = [line.strip() for line in _matcher_body(code, "@reset_page").splitlines() if line.strip()]
    assert body == ["method GET HEAD", "path " + " ".join(RESET_PAGE_PATHS)], body
    # 路径里没有通配符：只发这几个文件，不能把目录里别的东西发出去
    assert "*" not in body[1]
    assert not re.search(r"^\s*file_server\s+(browse|\{)", _reset_handle(), re.M)
    assert "browse" not in _reset_handle()


def test_caddy_reset_page_root_is_the_release_dir_and_has_exactly_those_files():
    handle = _reset_handle()
    m = re.search(r"^\s*root \* (\S+)\s*$", handle, re.M)
    assert m
    assert m.group(1) == "/opt/spark/app/cloud/web/reset"
    # 发布目录的实际路径：host-release.sh 的 APP=/opt/spark/app（指向 releases/<提交号>）
    assert 'APP="$BASE/app"' in _text(DEPLOY / "scripts" / "host-release.sh")
    assert sorted(p.name for p in RESET_WEB_DIR.iterdir()) == ["index.html", "reset.css", "reset.js"]
    # 页面里引用的文件都在 Caddy 放行的路径里
    page = _text(RESET_WEB_DIR / "index.html")
    refs = re.findall(r'(?:src|href)="([^"]+)"', page)
    assert sorted(refs) == ["/account/reset/reset.css", "/account/reset/reset.js"]
    assert set(refs) <= set(RESET_PAGE_PATHS)


def test_caddy_reset_page_headers():
    handle = _reset_handle()
    block = re.search(r"^\s*header \{\n(.*?)^\s*\}", handle, re.M | re.S)
    assert block
    headers = {}
    for line in block.group(1).splitlines():
        if line.strip():
            name, _, value = line.strip().partition(" ")
            headers[name] = value.strip().strip('"')
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "no-referrer"
    csp = headers["Content-Security-Policy"]
    directives = dict(d.strip().split(" ", 1) for d in csp.split(";") if d.strip())
    assert directives == {
        "default-src": "'none'", "script-src": "'self'", "style-src": "'self'", "connect-src": "'self'",
        "form-action": "'none'", "base-uri": "'none'", "frame-ancestors": "'none'"}, directives
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
    assert not re.search(r"https?:|//|\*|data:|blob:", csp)
    # Cache-Control 要短：最多 1 小时
    m = re.fullmatch(r"(?:public|private), max-age=(\d+)", headers["Cache-Control"])
    assert m and 0 < int(m.group(1)) <= 3600, headers["Cache-Control"]


def test_caddy_everything_else_is_still_404_and_nothing_reaches_console():
    code = _caddy_code()
    tail = code.split("\n\thandle {", 1)[1]
    assert re.match(r"\s*respond 404\s*\}", tail)
    # reverse_proxy 都指向 8780；找回密码那一段里没有
    assert "reverse_proxy" not in _reset_handle()
    assert re.findall(r"reverse_proxy\s+(\S+)", code) == [f"127.0.0.1:{config.DEFAULT_PORT}"] * 6
    assert str(config.DEFAULT_CONSOLE_PORT) not in _caddy_text_without_console_snippet()
    assert not re.search(r"(?<!\d)87(8[1-9]|9\d)(?!\d)", code)
    # @api_other 的条件：只排除放大上限的路径
    other = [line.strip() for line in _matcher_body(code, "@api_other").splitlines() if line.strip()]
    assert other == ["path /api/v1/*", *NOT_BIG_LINES], other


def test_host_release_checks_caddy_can_read_the_reset_page():
    text = _text(DEPLOY / "scripts" / "host-release.sh")
    assert "runuser -u caddy -- test -r" in text
    for name in ("index.html", "reset.js", "reset.css"):
        assert name in text
    # 只提示（say 警告），读不到时不改任何权限
    assert "警告：caddy 用户读不到" in text
