"""云端第 8 批：部署文件（cloud/deploy/）的静态核对，加几个在临时目录里实跑的脚本测试。

- 仓库里没有钥匙、令牌、真实域名、项目 id、邮箱：扫 cloud/deploy/ 下所有文件。
- 取钥匙脚本：有 set -euo pipefail、没有 xtrace、不 echo 钥匙变量、先 umask 077 再写文件；
  用假的 gcloud 实跑一次，文件 0600，标准输出和标准错误里没有钥匙。
- systemd 单元：api 没有钥匙文件；两个单元都不设个人版的三个目录变量；方案 9.2 节第 18 步的加固项都在。
- 环境变量名跟 cloud/config.py、cloud/processing/policy.py 一致。
- Caddy：只转 /api/v1/* 到 127.0.0.1:8780，其余 404；请求体上限跟接口进程一样；HSTS；日志删请求头。
- 防火墙、快照计划、worker 的地址限制、部署脚本：见 test_cloud_deploy_scripts.py。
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

DEPLOY = ROOT / "cloud" / "deploy"
API_UNIT = DEPLOY / "spark-api.service"
WORKER_UNIT = DEPLOY / "spark-worker.service"
BACKUP_UNIT = DEPLOY / "spark-db-backup.service"
BACKUP_TIMER = DEPLOY / "spark-db-backup.timer"
CADDYFILE = DEPLOY / "Caddyfile"
FETCH = DEPLOY / "fetch-secrets"
BACKUP = DEPLOY / "backup-db"
MAKE_RELEASE = DEPLOY / "make-release.sh"
README = DEPLOY / "README.md"
SCRIPTS = (FETCH, BACKUP, MAKE_RELEASE)

EXPECTED_FILES = {"__init__.py", "README.md", "Caddyfile", "fetch-secrets", "backup-db", "make-release.sh",
                  "spark-api.service", "spark-worker.service", "spark-secrets.service", "spark-db-backup.service",
                  "spark-db-backup.timer", "spark-cloud.env.example", "common.sh", "cloud-setup.sh", "release.sh",
                  "rollback.sh", "console-tunnel.sh", "status.sh", "host-install.sh", "host-release.sh", "gcp.sh",
                  "ssh-tunnel.sh"}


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
    "googleapis.com",          # gcloud services enable、监控指标名
    "iam.gserviceaccount.com",  # 服务账号的固定后缀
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


SECRET_VARS = ("secret_value", "openrouter_key", "asr_key")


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
    assert len(re.findall(r"printf 'SPARK_CLOUD_", text)) == 2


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
    assert names == {policy.ENV_OPENROUTER_KEY, policy.ENV_ASR_KEY}
    assert "/run/spark" in text and "secrets.env" in text
    assert "spark-openrouter-key" in text and "spark-asr-key" in text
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


@pytest.mark.parametrize("path", (API_UNIT, WORKER_UNIT), ids=lambda p: p.name)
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


@pytest.mark.parametrize("path", (API_UNIT, WORKER_UNIT, BACKUP_UNIT), ids=lambda p: p.name)
def test_units_do_not_set_personal_paths(path):
    text = _text(path)
    for name in ("SPARK_HOME", "SPARK_VAULT", "SPARK_SETTINGS_FILE"):
        assert name not in text, f"{path.name} 里出现了 {name}"


def test_api_unit_has_no_secrets():
    u = parse_unit(API_UNIT)
    text = _text(API_UNIT)
    assert not values(u, "Service", "EnvironmentFile")
    assert not values(u, "Service", "ExecStartPre")
    assert "secrets" not in text and "fetch-secrets" not in text
    assert "OPENROUTER" not in text and "ASR_API_KEY" not in text
    assert one(u, "Service", "ExecStart") == "/opt/spark/app/venv/bin/python /opt/spark/app/bin/spark-cloud api"
    assert one(u, "Service", "IPAddressDeny") == "any"
    assert one(u, "Service", "IPAddressAllow") == "localhost"
    # 两个进程同是 spark 用户：接口进程要有自己的 PID 命名空间，读不到 worker 的 /proc/<pid>/environ
    assert one(u, "Service", "PrivatePIDs") == "yes"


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
    known |= {policy.ENV_OPENROUTER_KEY, policy.ENV_ASR_KEY}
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

def _caddy_code() -> str:
    return "\n".join(line for line in _text(CADDYFILE).splitlines() if not line.strip().startswith("#"))


def test_caddy_only_proxies_api_v1():
    code = _caddy_code()
    proxies = re.findall(r"reverse_proxy\s+(\S+)", code)
    assert proxies == [f"127.0.0.1:{config.DEFAULT_PORT}"]
    handles = re.findall(r"^\s*handle(?:\s+([^\s{]+))?\s*\{", code, re.M)
    assert handles == ["/api/v1/*", ""], handles
    # reverse_proxy 在 /api/v1/* 那一块里；兜底那一块回 404
    api_block = code.split("handle /api/v1/*", 1)[1].split("\n\thandle {", 1)[0]
    assert "reverse_proxy" in api_block
    tail = code.split("\n\thandle {", 1)[1]
    assert re.match(r"\s*respond 404\s*\}", tail)
    for word in ("file_server", "php_fastcgi", "redir", "rewrite", "route", "import"):
        assert not re.search(rf"^\s*{word}\b", code, re.M), word


def test_caddy_body_limit_matches_api():
    from cloud.api import app as api_app
    m = re.search(r"max_size\s+(\d+)KiB", _caddy_code())
    assert m and int(m.group(1)) * 1024 == api_app.MAX_BODY_BYTES


def test_caddy_hsts_logs_and_admin():
    code = _caddy_code()
    assert re.search(r'Strict-Transport-Security\s+"max-age=\d{7,}', code)
    assert "-Server" in code
    assert re.search(r"^\s*admin off\s*$", code, re.M)
    assert "request>headers delete" in code
    assert "resp_headers delete" in code
    assert "request>uri" in code
    assert "header_up X-Forwarded-For {remote_host}" in code
    assert "{$SPARK_DOMAIN}" in code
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
    env = dict(os.environ, SPARK_DOMAIN="spark.example.com", HOME=str(tmp_path), XDG_DATA_HOME=str(tmp_path))
    r = subprocess.run([caddy, "adapt", "--config", str(CADDYFILE), "--adapter", "caddyfile"],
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
                 "requirements.txt"):
        assert must in rel, must
    for n in rel:
        parts = n.split("/")
        assert not any(p.startswith(".") for p in parts if p), n
        assert "tests" not in parts and "node_modules" not in parts, n
        assert not parts[-1].startswith("test_") and parts[-1] != "conftest.py", n
        assert parts[0] in ("", "bin", "cloud", "core", "apps", "requirements.txt"), n
        if parts[0] == "apps" and len(parts) > 2:
            assert parts[1] == "summit", n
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
