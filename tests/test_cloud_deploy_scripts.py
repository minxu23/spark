"""部署脚本（cloud/deploy/scripts/）和 worker 地址限制的测试。

- 静态核对每个脚本：set -euo pipefail、没有 xtrace、默认不执行（APPLY=0，--apply 才改）、
  没有删除云资源的命令、没有写死的项目 id、域名、邮箱。
- 配置文件：只认固定的键；占位符、放在 git 仓库里、不认识的键都拒。
- 预览模式：PATH 里放记录参数的假 gcloud、curl、systemctl……，跑完一个都没被调用。
- --apply 模式：假 gcloud 记着「云上已有什么」。第一遍建全部资源；第二遍只查询、不建。
- release.sh、rollback.sh、console-tunnel.sh、status.sh 用假 gcloud 跑 --apply，核对远端命令。
- worker 单元：挡元数据服务器和内网，放行公网；取钥匙拆到 spark-secrets.service（不受地址限制）。

不连网、不跑真的 gcloud、systemctl、caddy，不碰 ~/.spark 和真实笔记库。
"""

import ipaddress
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "cloud" / "deploy"
SCRIPTS_DIR = DEPLOY / "scripts"
COMMON = SCRIPTS_DIR / "common.sh"
GCP_LIB = SCRIPTS_DIR / "gcp" / "gcp.sh"
GCP_SCRIPTS = ["gcp/cloud-setup.sh", "gcp/release.sh", "gcp/rollback.sh", "gcp/console-tunnel.sh", "gcp/status.sh"]
DEV_SCRIPTS = GCP_SCRIPTS + ["ssh-tunnel.sh"]
HOST_SCRIPTS = ["host-install.sh", "host-release.sh"]
ALL_SCRIPTS = DEV_SCRIPTS + HOST_SCRIPTS
LIBS = ["common.sh", "gcp/gcp.sh"]
WORKER_UNIT = DEPLOY / "spark-worker.service"
SECRETS_UNIT = DEPLOY / "spark-secrets.service"
ENV_EXAMPLE = DEPLOY / "spark-cloud.env.example"

PROJECT = "demo-proj-4821"
DOMAIN = "spark.example.test"
EMAIL = "ops@example.test"

def parse_unit(path: pathlib.Path) -> dict:
    """{段名: [(键, 值), …]}（跟 test_cloud_deploy_files.py 的一样）。"""
    sections, cur = {}, None
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith(("#", ";")):
            continue
        if s.startswith("[") and s.endswith("]"):
            cur = s[1:-1]
            sections.setdefault(cur, [])
            continue
        assert cur is not None and "=" in s, f"{path.name}：{s}"
        k, v = s.split("=", 1)
        sections[cur].append((k.strip(), v.strip()))
    return sections


def values(unit: dict, section: str, key: str) -> list[str]:
    return [v for k, v in unit.get(section, []) if k == key]


def one(unit: dict, section: str, key: str) -> str:
    vals = values(unit, section, key)
    assert len(vals) == 1, f"{section}/{key}：{vals}"
    return vals[0]


def _text(p: pathlib.Path) -> str:
    return p.read_text(encoding="utf-8")


def _code_lines(p: pathlib.Path) -> list[str]:
    out = []
    for line in _text(p).splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            out.append(s)
    return out


# 优先用 macOS 自带的 /bin/bash（3.2）：管理员的 Mac 上可能只有它
def _bash() -> str:
    for b in ("/bin/bash", shutil.which("bash")):
        if b and os.path.exists(b):
            return b
    pytest.skip("没有 bash")


# ---------------------------------------------------------------- 静态核对

def test_scripts_exist_and_executable():
    for name in ALL_SCRIPTS:
        p = SCRIPTS_DIR / name
        assert p.is_file(), name
        assert os.stat(p).st_mode & 0o100, f"{name} 没有执行权限"
        assert _text(p).splitlines()[0] == "#!/usr/bin/env bash", name
    assert COMMON.is_file() and GCP_LIB.is_file()


@pytest.mark.parametrize("name", ALL_SCRIPTS + LIBS)
def test_bash_syntax(name):
    r = subprocess.run([_bash(), "-n", str(SCRIPTS_DIR / name)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("name", ALL_SCRIPTS)
def test_strict_mode_no_xtrace(name):
    code = _code_lines(SCRIPTS_DIR / name)
    assert "set -euo pipefail" in code, name
    for line in code + _code_lines(COMMON) + _code_lines(GCP_LIB):
        assert not re.search(r"\bset\s+(-[a-z]*x|-o\s+xtrace)\b", line), f"{name}：{line}"
        assert "BASH_XTRACEFD" not in line


@pytest.mark.parametrize("name", ALL_SCRIPTS)
def test_default_is_preview(name):
    text = _text(SCRIPTS_DIR / name)
    if name in GCP_SCRIPTS:
        assert '. "$HERE/../common.sh"' in text and '. "$HERE/gcp.sh"' in text
        text = _text(COMMON)
    elif name in DEV_SCRIPTS:
        assert '. "$HERE/common.sh"' in text
        text = _text(COMMON)
    # 默认 APPLY=0；只有 --apply 把它设成 1
    assert re.search(r"^APPLY=0$", text, re.M), name
    sets = re.findall(r"APPLY=1", text)
    assert sets and len(sets) == len(re.findall(r"--apply\) APPLY=1 ;;", text)), name
    # run() 只在 APPLY=1 时执行
    assert re.search(r'run\(\) \{\n\tif \[ "\$APPLY" = 1 \]; then\n\t\tprintf \'执行：\'\n\t\tshow_cmd "\$@"\n\t\t"\$@"\n'
                     r"\telse\n\t\tprintf '将执行：'", text), name


def _all_script_code() -> list[tuple[str, str]]:
    out = []
    for name in ALL_SCRIPTS + LIBS:
        for line in _code_lines(SCRIPTS_DIR / name):
            out.append((name, line))
    return out


def test_no_cloud_delete_commands():
    bad_words = re.compile(r"\b(delete|remove-iam-policy-binding|remove-resource-policies|detach-disk|destroy|"
                           r"disable|reset|stop)\b")
    for name, line in _all_script_code():
        if "gcloud" in line or line.startswith(("gr ", "gq ", "plan gcloud")):
            assert not bad_words.search(line), f"{name}：{line}"
    # 整个脚本目录里不出现 gcloud 的删除动词（注释里也不写，免得被人复制去跑）
    for name in ALL_SCRIPTS + LIBS:
        text = _text(SCRIPTS_DIR / name)
        for verb in ("instances delete", "disks delete", "firewall-rules delete", "addresses delete",
                     "secrets delete", "versions destroy", "resource-policies delete", "snapshots delete",
                     "service-accounts delete", "channels delete", "policies delete", "uptime delete",
                     "detach-disk", "remove-iam-policy-binding"):
            assert verb not in text, f"{name} 里有 {verb}"


def test_no_hardcoded_project_domain_email():
    email = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
    for name in ALL_SCRIPTS + LIBS:
        text = _text(SCRIPTS_DIR / name)
        assert not email.findall(text), f"{name} 里有邮箱"
        for m in re.finditer(r"--project[= ]([^\s\\;)]+)", text):
            val = m.group(1).strip("\"'")
            assert val.startswith("$"), f"{name}：--project={val}"
        assert "projects/" not in text, name
        assert PROJECT not in text and DOMAIN not in text


def test_every_gcloud_call_names_the_project():
    # 每条 gcloud 命令都显式带 --project：不依赖、也不改管理员本机 gcloud 的默认项目
    sub = r"(compute|services|iam|projects|secrets|monitoring|beta|alpha|config)\b"
    for name, line in _all_script_code():
        assert not re.search(r"\bgcloud\s+" + sub, line), f"{name}：{line}"
        for m in re.finditer(r"\bgcloud\s+--project=(\S+)", line):
            assert m.group(1).strip("\"'").startswith(("$SPARK_PROJECT", "${SPARK_PROJECT}")), f"{name}：{line}"
    assert "gcloud config set" not in "".join(_text(SCRIPTS_DIR / n) for n in ALL_SCRIPTS)


def test_queries_never_run_in_command_substitution():
    # 命令替换里的 exit 只退出子 shell：查询失败会被当成「没有」，接着去建
    for name, line in _all_script_code():
        assert "$(gq" not in line, f"{name}：{line}"
        assert "$(host_query" not in line, f"{name}：{line}"


def test_secret_values_never_handled():
    # 脚本只打印放钥匙的命令，自己不读钥匙：没有 versions add / access 的调用
    for name, line in _all_script_code():
        if line.startswith(("say ", "printf ", "#")):
            continue
        assert "versions add" not in line, f"{name}：{line}"
        assert "versions access" not in line, f"{name}：{line}"
    setup = _text(SCRIPTS_DIR / "gcp/cloud-setup.sh")
    # 打印的命令整行交给 bash 跑：macOS 默认的 zsh 里 read -p 是别的意思，钥匙会落进命令历史
    assert "bash -c 'read -rs -p" in setup and "--data-file=-" in setup and '[ -n \\"\\$K\\" ]' in setup


def test_firewall_rules_in_script():
    text = _text(SCRIPTS_DIR / "gcp/cloud-setup.sh")
    block = re.search(r'FW_RULES="(.*?)"', text, re.S).group(1)
    rules = [line.split("|") for line in block.strip().splitlines()]
    common = _text(GCP_LIB)
    iap = re.search(r'IAP_RANGE="([^"]+)"', common).group(1)
    assert iap == "35.235.240.0/20"
    got = {(r[0], r[1], r[2], r[3], r[4].replace("${IAP_RANGE}", iap)) for r in rules}
    assert got == {
        ("spark-allow-https", "1000", "allow", "tcp:443", "0.0.0.0/0"),
        ("spark-allow-iap-ssh", "1000", "allow", "tcp:22", iap),
        ("spark-deny-other-ingress", "2000", "deny", "all", "0.0.0.0/0"),
    }
    # 放行规则的优先级数字要比拒绝规则小（先匹配），拒绝规则要比默认网络的 65534 小
    assert "--direction=INGRESS" in text and '--target-tags="$NET_TAG"' in text
    for port in ("80", "8760", "8770", "8780", "8781", "3389"):
        assert not re.search(rf"tcp:{port}\b", text), port


def test_snapshot_schedules_in_script():
    text = _text(SCRIPTS_DIR / "gcp/cloud-setup.sh")
    block = re.search(r'SCHEDULES="(.*?)"', text, re.S).group(1)
    rows = [line.split("|") for line in block.strip().splitlines()]
    assert [r[0] for r in rows] == ["spark-data-daily", "spark-boot-weekly"]
    assert rows[0][4] == "14"
    assert text.count("--storage-location=eu") == 2


def test_vm_protects_data_disk():
    text = _text(SCRIPTS_DIR / "gcp/cloud-setup.sh")
    assert "--deletion-protection" in text
    assert "auto-delete=no" in text
    assert "enable-oslogin=TRUE" in text and "block-project-ssh-keys=TRUE" in text


def test_tunnel_binds_loopback_only():
    text = _text(SCRIPTS_DIR / "gcp/console-tunnel.sh")
    assert '-L "127.0.0.1:${LOCAL_PORT}:127.0.0.1:${CONSOLE_PORT}"' in text
    assert "--tunnel-through-iap" in text
    plain = _text(SCRIPTS_DIR / "ssh-tunnel.sh")
    assert '-L "127.0.0.1:${LOCAL_PORT}:127.0.0.1:${CONSOLE_PORT}" -- "$TARGET"' in plain
    assert "gcloud" not in "\n".join(_code_lines(SCRIPTS_DIR / "ssh-tunnel.sh"))
    assert re.search(r"^CONSOLE_PORT=8781\b", _text(COMMON), re.M)


def test_host_scripts_are_vendor_neutral():
    # 主机上的脚本不调 gcloud、不连元数据服务器；云厂商相关的值从参数给
    for name in HOST_SCRIPTS:
        code = "\n".join(_code_lines(SCRIPTS_DIR / name))
        assert "gcloud" not in code, name
        assert "169.254" not in code, name
        assert "google" not in code.lower(), name
    common = "\n".join(_code_lines(COMMON))
    assert "gcloud" not in common


def test_machine_type_and_gpu_from_config():
    text = _text(SCRIPTS_DIR / "gcp/cloud-setup.sh")
    assert '--machine-type="$SPARK_MACHINE_TYPE"' in text
    assert '--accelerator="type=${SPARK_ACCELERATOR},count=${SPARK_ACCELERATOR_COUNT}"' in text
    assert "--maintenance-policy=TERMINATE" in text
    assert 'SPARK_MACHINE_TYPE="e2-standard-2"' in _text(COMMON)


def test_env_example_placeholders_only():
    text = _text(ENV_EXAMPLE)
    kv = dict(re.findall(r"^([A-Z_]+)=(.*)$", text, re.M))
    assert set(kv) == {"SPARK_PROJECT", "SPARK_REGION", "SPARK_ZONE", "SPARK_DOMAIN", "SPARK_ALERT_EMAIL",
                       "SPARK_MACHINE_TYPE", "SPARK_ACCELERATOR", "SPARK_ACCELERATOR_COUNT", "SPARK_SSH_TARGET"}
    assert kv["SPARK_MACHINE_TYPE"] == "e2-standard-2"
    assert kv["SPARK_ACCELERATOR"] == "" and kv["SPARK_ACCELERATOR_COUNT"] == "" and kv["SPARK_SSH_TARGET"] == ""
    for k in ("SPARK_PROJECT", "SPARK_DOMAIN", "SPARK_ALERT_EMAIL"):
        assert kv[k].startswith("<") and kv[k].endswith(">"), k
    assert kv["SPARK_REGION"] == "europe-west2"
    assert "不要提交" in text or "不要放进仓库" in text


def test_real_config_is_not_in_repo():
    # 仓库里只有 example，没有真实的配置文件
    tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--", "cloud/deploy"], capture_output=True,
                             text=True)
    if tracked.returncode != 0:
        pytest.skip("不在 git 仓库里")
    names = {pathlib.Path(p).name for p in tracked.stdout.split()}
    assert "spark-cloud.env" not in names
    on_disk = {p.name for p in DEPLOY.rglob("*.env")}
    assert not on_disk, on_disk


# ---------------------------------------------------------------- 假程序

FAKE_GCLOUD = r'''
import json, os, sys

argv = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps(["gcloud"] + argv) + "\n")
st_path = os.environ["FAKE_STATE"]
st = json.load(open(st_path, encoding="utf-8")) if os.path.exists(st_path) else {}
fail = os.environ.get("FAKE_FAIL", "")

project = next((a.split("=", 1)[1] for a in argv if a.startswith("--project=")), "")
cut = argv.index("--") if "--" in argv else len(argv)
args = [a for a in argv[:cut] if not a.startswith(("--project=", "--verbosity=")) and a != "--quiet"]
pos = [a for a in args if not a.startswith("-")]
opts = {}
for a in args:
    if a.startswith("--"):
        k, _, v = a[2:].partition("=")
        opts[k] = v


def save():
    json.dump(st, open(st_path, "w", encoding="utf-8"))


def L(k):
    return st.setdefault(k, [])


def D(k):
    return st.setdefault(k, {})


def out(lines):
    if lines:
        sys.stdout.write("\n".join(lines) + "\n")


def is_(*p):
    return tuple(pos[:len(p)]) == p


if fail and " ".join(pos).startswith(fail):
    sys.stderr.write("ERROR: (gcloud) PERMISSION_DENIED\n")
    sys.exit(1)

if is_("services", "list"):
    out(L("services"))
elif is_("services", "enable"):
    L("services").extend(pos[2:])
elif is_("iam", "service-accounts", "list"):
    out(L("sas"))
elif is_("iam", "service-accounts", "create"):
    L("sas").append(f"{pos[3]}@{project}.iam.gserviceaccount.com")
elif is_("projects", "get-iam-policy"):
    out(["\t".join(b) for b in L("bindings")])
elif is_("projects", "add-iam-policy-binding"):
    L("bindings").append([opts["role"], opts["member"]])
elif is_("compute", "addresses", "list"):
    out(L("addresses"))
elif is_("compute", "addresses", "create"):
    L("addresses").append(pos[3])
elif is_("compute", "addresses", "describe"):
    out(["192.0.2.10"])
elif is_("compute", "firewall-rules", "list"):
    out(list(D("fw")))
elif is_("compute", "firewall-rules", "describe"):
    out([D("fw")[pos[3]]])
elif is_("compute", "firewall-rules", "create"):
    allow = opts["rules"] if opts["action"] == "ALLOW" else ""
    deny = opts["rules"] if opts["action"] == "DENY" else ""
    D("fw")[pos[3]] = ";".join([opts["direction"], opts["priority"], opts["source-ranges"], allow, deny,
                                opts["target-tags"]])
elif is_("compute", "disks", "list"):
    out(L("disks") + list(D("instances")))
elif is_("compute", "disks", "create"):
    L("disks").append(pos[3])
elif is_("compute", "disks", "describe"):
    out([";".join("https://x/resourcePolicies/" + p for p in D("disk_policies").get(pos[3], []))])
elif is_("compute", "disks", "add-resource-policies"):
    D("disk_policies").setdefault(pos[3], []).append(opts["resource-policies"])
elif is_("compute", "disks", "snapshot"):
    L("snapshots").append(opts["snapshot-names"])
elif is_("compute", "snapshots", "list"):
    out(L("snapshots"))
elif is_("compute", "instances", "list"):
    out(list(D("instances")))
elif is_("compute", "instances", "create"):
    disk = dict(kv.split("=", 1) for kv in opts["disk"].split(","))["device-name"]
    D("instances")[pos[3]] = [pos[3], disk]
    D("vm_meta")[pos[3]] = {"tags": opts["tags"].split(","), "sa": opts["service-account"]}
elif is_("compute", "instances", "describe"):
    meta = D("vm_meta").get(pos[3], {})
    fmt = opts.get("format", "")
    if "tags.items" in fmt:
        out([";".join(meta.get("tags", []))])
    elif "serviceAccounts" in fmt:
        out([meta.get("sa", "")])
    else:
        out([";".join(D("instances")[pos[3]])])
elif is_("compute", "instances", "attach-disk"):
    D("instances")[pos[3]].append(opts["device-name"])
elif is_("secrets", "list"):
    out(list(D("secrets")))
elif is_("secrets", "create"):
    D("secrets")[pos[2]] = []
elif is_("secrets", "get-iam-policy"):
    out(["\t".join(b) for b in D("secrets")[pos[2]]])
elif is_("secrets", "add-iam-policy-binding"):
    D("secrets")[pos[2]].append([opts["role"], opts["member"]])
elif is_("secrets", "versions", "add"):
    data = sys.stdin.read()
    L("secret_values").append(pos[3])
    D("secret_lengths")[pos[3]] = len(data)
elif is_("secrets", "versions", "list"):
    out(["projects/1/secrets/x/versions/1"] if pos[3] in L("secret_values") else [])
elif is_("compute", "resource-policies", "list"):
    out(L("policies"))
elif is_("compute", "resource-policies", "create"):
    L("policies").append(pos[4])
elif is_("monitoring", "uptime", "list-configs"):
    out([f"{n}\tprojects/{project}/uptimeCheckConfigs/{n}-a1b2" for n in L("uptime")])
elif is_("monitoring", "uptime", "create"):
    L("uptime").append(pos[3])
elif is_("beta", "monitoring", "channels", "list"):
    out([f"{n}\tprojects/{project}/notificationChannels/77" for n in L("channels")])
elif is_("beta", "monitoring", "channels", "create"):
    L("channels").append(opts["display-name"])
elif is_("logging", "metrics", "list"):
    out(L("metrics"))
elif is_("logging", "metrics", "create"):
    L("metrics").append(pos[3])
    D("metric_filters")[pos[3]] = opts["log-filter"]
elif is_("alpha", "monitoring", "policies", "list"):
    out([p["displayName"] for p in L("alerts")])
elif is_("alpha", "monitoring", "policies", "create"):
    L("alerts").append(json.load(open(opts["policy-from-file"], encoding="utf-8")))
elif is_("compute", "ssh"):
    cmd = opts.get("command", "")
    h = D("host")
    if "installed=" in cmd:
        print("installed=" + ("yes" if h.get("installed") else "no"))
        print("host=" + ("ready" if h.get("ready", True) else "fresh"))
        print("current=" + (("releases/" + h["current"]) if h.get("current") else ""))
        if "releaser" in h:
            print("releaser=" + h["releaser"])
    elif "spark-release install" in cmd:
        h["installed"] = True
    elif "spark-release switch" in cmd:
        target = cmd.split("switch ", 1)[1].split()[0]
        if target != "--previous":
            h["current"] = target
    elif "systemctl is-active" in cmd:
        print("spark-api：active")
elif is_("compute", "scp"):
    pass
else:
    sys.stderr.write("fake gcloud: unknown command " + " ".join(argv) + "\n")
    sys.exit(2)
save()
'''

FAKE_LOGGER = r'''#!/bin/sh
printf '%s\n' "$(basename "$0") $*" >> "$FAKE_LOG"
exit 0
'''

# 预览模式下不许被调用的外部程序
WATCHED = ["gcloud", "curl", "ssh", "scp", "systemctl", "apt-get", "useradd", "mkfs.ext4", "mount", "runuser",
           "timedatectl", "wipefs", "blkid", "caddy", "systemd-analyze", "install", "ln", "mv", "chown", "chmod",
           "touch", "mkdir", "tar", "sha256sum", "shasum", "rm", "sync", "lsblk", "dpkg-query", "make", "git-never"]


def _fake_env(tmp_path, *, gcloud_logs_only=False):
    bindir = tmp_path / "fakebin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    state = tmp_path / "state.json"
    for name in WATCHED:
        p = bindir / name
        p.write_text(FAKE_LOGGER, encoding="utf-8")
        p.chmod(0o755)
    g = bindir / "gcloud"
    if not gcloud_logs_only:
        g.write_text(f"#!{sys.executable}\n" + FAKE_GCLOUD, encoding="utf-8")
        g.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(home), "TMPDIR": str(tmp_path),
           "FAKE_LOG": str(log), "FAKE_STATE": str(state), "LANG": "C.UTF-8"}
    return env, log, state, bindir


def _real_tools_env(tmp_path):
    """--apply 用：只换掉 gcloud 和 curl（不连网），别的用真的。"""
    bindir = tmp_path / "fakebin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    state = tmp_path / "state.json"
    g = bindir / "gcloud"
    g.write_text(f"#!{sys.executable}\n" + FAKE_GCLOUD, encoding="utf-8")
    g.chmod(0o755)
    c = bindir / "curl"
    c.write_text(FAKE_LOGGER.replace("exit 0", "printf '{\"ok\": true}'\nexit 0"), encoding="utf-8")
    c.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(home), "TMPDIR": str(tmp_path),
           "FAKE_LOG": str(log), "FAKE_STATE": str(state), "LANG": "C.UTF-8"}
    return env, log, state


def _config(tmp_path, **over) -> pathlib.Path:
    vals = {"SPARK_PROJECT": PROJECT, "SPARK_REGION": "europe-west2", "SPARK_ZONE": "europe-west2-a",
            "SPARK_DOMAIN": DOMAIN, "SPARK_ALERT_EMAIL": EMAIL}
    vals.update(over)
    d = tmp_path / "cfg"
    d.mkdir(exist_ok=True)
    f = d / "spark-cloud.env"
    f.write_text("# test\n" + "".join(f"{k}={v}\n" for k, v in vals.items() if v is not None), encoding="utf-8")
    return f


def _run(script, args, env, timeout=60, scripts_dir=SCRIPTS_DIR):
    return subprocess.run([_bash(), str(scripts_dir / script), *args], env=env, capture_output=True, text=True,
                          timeout=timeout, cwd=str(env["HOME"]))


def _calls(log: pathlib.Path) -> list[str]:
    if not log.exists():
        return []
    return log.read_text(encoding="utf-8").splitlines()


def _gcloud_calls(log):
    out = []
    for line in _calls(log):
        if line.startswith("["):
            argv = json.loads(line)
            out.append([a for a in argv[1:] if not a.startswith(("--project=", "--verbosity=")) and a != "--quiet"])
    return out


def _is_mutation(argv) -> bool:
    words = [a for a in argv if not a.startswith("-")]
    read_only = {"list", "describe", "get-iam-policy", "list-configs"}
    if words[:2] == ["compute", "ssh"]:
        return True
    return not (set(words) & read_only)


# ---------------------------------------------------------------- 配置文件

def test_config_must_not_be_inside_a_git_repo(tmp_path):
    if not shutil.which("git"):
        pytest.skip("没有 git")
    env, log, _, _ = _fake_env(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    cfg = repo / "spark-cloud.env"
    cfg.write_text(_config(tmp_path).read_text(encoding="utf-8"), encoding="utf-8")
    r = _run("gcp/cloud-setup.sh", ["--config", str(cfg)], env)
    assert r.returncode == 1
    assert "git 仓库" in r.stderr
    assert _calls(log) == []


@pytest.mark.parametrize("over,word", [
    ({"SPARK_PROJECT": "<项目id>"}, "SPARK_PROJECT"),
    ({"SPARK_DOMAIN": "<你的域名>"}, "SPARK_DOMAIN"),
    ({"SPARK_ALERT_EMAIL": "<告警邮箱>"}, "SPARK_ALERT_EMAIL"),
    ({"SPARK_DOMAIN": "https://spark.example.test/"}, "SPARK_DOMAIN"),
    ({"SPARK_ZONE": "us-east1-b"}, "SPARK_ZONE"),
    ({"SPARK_PROJECT": "x; rm -rf ~"}, "SPARK_PROJECT"),
    ({"SPARK_EXTRA": "1"}, "SPARK_EXTRA"),
])
def test_config_rejects_bad_values(tmp_path, over, word):
    env, log, _, _ = _fake_env(tmp_path)
    r = _run("gcp/cloud-setup.sh", ["--config", str(_config(tmp_path, **over))], env)
    assert r.returncode == 1, r.stdout
    assert word in r.stderr
    assert _calls(log) == []


def test_config_is_parsed_not_sourced(tmp_path):
    env, log, _, _ = _fake_env(tmp_path)
    marker = tmp_path / "pwned"
    cfg = _config(tmp_path)
    cfg.write_text(cfg.read_text(encoding="utf-8") + f"$(touch {marker})\n", encoding="utf-8")
    r = _run("gcp/cloud-setup.sh", ["--config", str(cfg)], env)
    assert r.returncode == 1
    assert not marker.exists()


def test_config_quotes_and_env_var(tmp_path):
    env, log, _, _ = _fake_env(tmp_path)
    cfg = _config(tmp_path, SPARK_DOMAIN=f"'{DOMAIN}'", SPARK_ALERT_EMAIL=f'"{EMAIL}"')
    env["SPARK_DEPLOY_CONFIG"] = str(cfg)
    r = _run("gcp/status.sh", [], env)
    assert r.returncode == 0, r.stderr
    assert f"域名 {DOMAIN}" in r.stdout


def test_example_config_is_rejected_as_is(tmp_path):
    env, log, _, _ = _fake_env(tmp_path)
    cfg = tmp_path / "copy.env"
    cfg.write_text(_text(ENV_EXAMPLE), encoding="utf-8")
    r = _run("gcp/cloud-setup.sh", ["--config", str(cfg)], env)
    assert r.returncode == 1 and "占位符" in r.stderr


# ---------------------------------------------------------------- 预览：一个外部命令都不跑

@pytest.mark.parametrize("script,args", [
    ("gcp/cloud-setup.sh", []),
    ("gcp/cloud-setup.sh", ["--monitoring"]),
    ("gcp/release.sh", ["HEAD"]),
    ("gcp/release.sh", ["HEAD", "--no-switch"]),
    ("gcp/rollback.sh", []),
    ("gcp/rollback.sh", ["0123456789ab"]),
    ("gcp/console-tunnel.sh", []),
    ("gcp/console-tunnel.sh", ["--local-port", "18781"]),
    ("gcp/status.sh", []),
    ("ssh-tunnel.sh", ["--target", "admin@spark-host"]),
    ("ssh-tunnel.sh", []),
])
def test_dev_scripts_preview_runs_nothing(tmp_path, script, args):
    if script == "gcp/release.sh" and not (ROOT / ".git").exists():
        pytest.skip("不在 git 仓库里")
    env, log, state, _ = _fake_env(tmp_path)
    env["SPARK_RELEASE_DIR"] = str(tmp_path / "rel")
    r = _run(script, ["--config", str(_config(tmp_path, SPARK_SSH_TARGET="admin@spark-host")), *args], env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _calls(log) == [], _calls(log)
    assert not state.exists()
    assert not (tmp_path / "rel").exists()
    assert "只预览" in r.stdout and "什么都没有执行" in r.stdout
    assert "执行：" not in r.stdout.replace("将执行：", "").replace("将执行（", "")


def test_preview_prints_the_commands(tmp_path):
    env, log, _, _ = _fake_env(tmp_path)
    r = _run("gcp/cloud-setup.sh", ["--config", str(_config(tmp_path)), "--monitoring"], env)
    out = r.stdout
    for frag in ("services enable", "iam service-accounts create spark-vm", "compute addresses create spark-ip",
                 "firewall-rules create spark-allow-https", "firewall-rules create spark-deny-other-ingress",
                 "compute disks create spark-data", "compute instances create spark-server",
                 "secrets create spark-openrouter-key", "secrets create spark-asr-key",
                 "resource-policies create snapshot-schedule spark-data-daily", "monitoring uptime create",
                 "monitoring channels create", "policies create", "logging metrics create spark-worker-heartbeat",
                 "spark-worker-heartbeat-missing"):
        assert frag in out, frag
    assert f"--project={PROJECT}" in out
    # 放钥匙的命令打印出来，给管理员本人用
    assert "read -rs" in out and "--data-file=-" in out


@pytest.mark.parametrize("args", [
    ["--domain", DOMAIN],
    ["--domain", DOMAIN, "--data-device", "/dev/disk/by-id/google-spark-data", "--upstream-dns", "169.254.169.254",
     "--python-sha256", "a" * 64],
])
def test_host_install_preview_runs_nothing(tmp_path, args):
    env, log, _, _ = _fake_env(tmp_path)
    r = _run("host-install.sh", args, env)
    assert r.returncode == 0, r.stderr
    assert _calls(log) == [], _calls(log)
    assert "mkfs.ext4" in r.stdout and "useradd" in r.stdout
    assert f"SPARK_DOMAIN={DOMAIN}" in r.stdout


@pytest.mark.parametrize("args", [
    ["install", "0123456789ab", "--sha256", "b" * 64, "--from", "/nonexistent"],
    ["switch", "0123456789ab"],
    ["switch", "--previous"],
    ["stop"],
])
def test_host_release_preview_runs_nothing(tmp_path, args):
    env, log, _, _ = _fake_env(tmp_path)
    r = _run("host-release.sh", args, env)
    assert r.returncode == 0, r.stderr
    assert _calls(log) == [], _calls(log)
    assert "什么都没有执行" in r.stdout


@pytest.mark.parametrize("script,args", [
    ("host-install.sh", ["--domain", "Bad Domain"]),
    ("host-install.sh", ["--domain", DOMAIN, "--python-sha256", "xyz"]),
    ("host-install.sh", ["--domain", DOMAIN, "--python-version", "3.14.0"]),
    ("host-install.sh", ["--domain", DOMAIN, "--data-device", "/etc/passwd"]),
    ("host-install.sh", ["--domain", DOMAIN, "--upstream-dns", "dns.example.test"]),
    ("ssh-tunnel.sh", ["--target", "-oProxyCommand=x"]),
    ("ssh-tunnel.sh", ["--target", "a b"]),
    ("host-release.sh", ["switch", "../../etc"]),
    ("host-release.sh", ["install", "0123456789ab", "--sha256", "short", "--from", "/x"]),
    ("gcp/rollback.sh", ["not-a-sha"]),
    ("gcp/console-tunnel.sh", ["--local-port", "80"]),
    ("gcp/cloud-setup.sh", ["--bogus"]),
])
def test_bad_arguments_rejected(tmp_path, script, args):
    env, log, _, _ = _fake_env(tmp_path)
    if script in DEV_SCRIPTS:
        args = ["--config", str(_config(tmp_path)), *args]
    r = _run(script, args, env)
    assert r.returncode != 0
    assert _calls(log) == []


# ---------------------------------------------------------------- --apply：建资源，第二遍跳过

def _apply_setup(tmp_path, env, *extra):
    return _run("gcp/cloud-setup.sh", ["--config", str(_config(tmp_path)), "--apply", *extra], env)


def test_cloud_setup_apply_then_idempotent(tmp_path):
    env, log, state = _real_tools_env(tmp_path)
    r = _apply_setup(tmp_path, env, "--monitoring")
    assert r.returncode == 0, r.stdout + r.stderr
    first = _gcloud_calls(log)
    muts = [" ".join(a for a in c if not a.startswith("-")) for c in first if _is_mutation(c)]
    for want in ("services enable", "iam service-accounts create spark-vm", "projects add-iam-policy-binding",
                 "compute addresses create spark-ip", "compute firewall-rules create spark-allow-https",
                 "compute firewall-rules create spark-allow-iap-ssh",
                 "compute firewall-rules create spark-deny-other-ingress", "compute disks create spark-data",
                 "compute instances create spark-server", "secrets create spark-openrouter-key",
                 "secrets create spark-asr-key", "secrets add-iam-policy-binding spark-openrouter-key",
                 "compute resource-policies create snapshot-schedule spark-data-daily",
                 "compute resource-policies create snapshot-schedule spark-boot-weekly",
                 "compute disks add-resource-policies spark-data", "compute disks add-resource-policies spark-server",
                 "monitoring uptime create spark-health", "beta monitoring channels create",
                 "alpha monitoring policies create"):
        assert any(m.startswith(want) for m in muts), (want, muts)
    # 磁盘先建，主机后建（主机创建时挂上数据盘）
    names = [" ".join(c[:3]) for c in first]
    assert names.index("compute disks create") < names.index("compute instances create")
    st = json.loads(state.read_text())
    assert st["fw"] == {
        "spark-allow-https": "INGRESS;1000;0.0.0.0/0;tcp:443;;spark-server",
        "spark-allow-iap-ssh": "INGRESS;1000;35.235.240.0/20;tcp:22;;spark-server",
        "spark-deny-other-ingress": "INGRESS;2000;0.0.0.0/0;;all;spark-server",
    }
    sa = f"serviceAccount:spark-vm@{PROJECT}.iam.gserviceaccount.com"
    assert sorted(st["bindings"]) == sorted([["roles/logging.logWriter", sa], ["roles/monitoring.metricWriter", sa]])
    for s in ("spark-openrouter-key", "spark-asr-key"):
        assert st["secrets"][s] == [["roles/secretmanager.secretAccessor", sa]]
    assert st["alerts"][0]["conditions"][0]["conditionThreshold"]["filter"].endswith('check_id="spark-health-a1b2"')
    assert st["alerts"][0]["notificationChannels"] == [f"projects/{PROJECT}/notificationChannels/77"]
    # 告警策略的临时文件用完删了
    assert not list(tmp_path.glob("spark-alert-policy.*"))
    # 钥匙还没值：打印放钥匙的命令
    assert "read -rs" in r.stdout
    assert "192.0.2.10" in r.stdout

    # 第二遍：只查询，不建、不改
    log.write_text("")
    r2 = _apply_setup(tmp_path, env, "--monitoring")
    assert r2.returncode == 0, r2.stdout + r2.stderr
    second = _gcloud_calls(log)
    assert second, "第二遍也要查询"
    assert [c for c in second if _is_mutation(c)] == []
    assert "已有：spark-server" in r2.stdout
    assert json.loads(state.read_text()) == st


def test_cloud_setup_without_monitoring_skips_alerts(tmp_path):
    env, log, state = _real_tools_env(tmp_path)
    r = _apply_setup(tmp_path, env)
    assert r.returncode == 0, r.stderr
    calls = _gcloud_calls(log)
    assert calls
    assert not any(c[0] in ("monitoring", "beta", "alpha") for c in calls)


def test_cloud_setup_never_deletes(tmp_path):
    env, log, _ = _real_tools_env(tmp_path)
    _apply_setup(tmp_path, env, "--monitoring")
    _apply_setup(tmp_path, env, "--monitoring")
    for c in _gcloud_calls(log):
        for bad in ("delete", "destroy", "remove-iam-policy-binding", "detach-disk", "disable", "update"):
            assert bad not in c, c


def test_cloud_setup_existing_rule_with_other_settings_is_left_alone(tmp_path):
    env, log, state = _real_tools_env(tmp_path)
    state.write_text(json.dumps({"fw": {"spark-allow-https": "INGRESS;1000;0.0.0.0/0;tcp:443,tcp:80;;spark-server"}}))
    r = _apply_setup(tmp_path, env)
    assert r.returncode == 3, r.stdout + r.stderr
    assert "spark-allow-https" in r.stderr and "不改" in r.stderr
    st = json.loads(state.read_text())
    assert st["fw"]["spark-allow-https"] == "INGRESS;1000;0.0.0.0/0;tcp:443,tcp:80;;spark-server"
    assert not any(c[:4] == ["compute", "firewall-rules", "create", "spark-allow-https"] for c in _gcloud_calls(log))


def test_cloud_setup_existing_vm_gets_disk_attached(tmp_path):
    env, log, state = _real_tools_env(tmp_path)
    sa = f"spark-vm@{PROJECT}.iam.gserviceaccount.com"
    state.write_text(json.dumps({"instances": {"spark-server": ["spark-server"]},
                                 "vm_meta": {"spark-server": {"tags": ["spark-server"], "sa": sa}}}))
    r = _apply_setup(tmp_path, env)
    assert r.returncode == 0, r.stderr
    calls = _gcloud_calls(log)
    assert not any(c[:3] == ["compute", "instances", "create"] for c in calls)
    assert any(c[:4] == ["compute", "instances", "attach-disk", "spark-server"] for c in calls)


def test_cloud_setup_query_failure_stops_before_creating(tmp_path):
    env, log, state = _real_tools_env(tmp_path)
    env["FAKE_FAIL"] = "iam service-accounts list"
    r = _apply_setup(tmp_path, env)
    assert r.returncode == 1
    assert "查询失败" in r.stderr
    assert not any(c[:3] == ["iam", "service-accounts", "create"] for c in _gcloud_calls(log))


def test_cloud_setup_secret_values_present_no_key_commands(tmp_path):
    env, log, state = _real_tools_env(tmp_path)
    state.write_text(json.dumps({"secret_values": ["spark-openrouter-key", "spark-asr-key", "spark-smtp-password"]}))
    r = _apply_setup(tmp_path, env)
    assert r.returncode == 0, r.stderr
    assert "read -rs" not in r.stdout
    assert "两条密钥都已有值" in r.stdout


def test_cloud_setup_smtp_secret_without_value_is_only_a_hint(tmp_path):
    """发邮件那一批：SMTP 密码单独一条密钥，只给 spark-vm 读；没值只打印命令，不算警告（退出码 0）。"""
    env, log, state = _real_tools_env(tmp_path)
    state.write_text(json.dumps({"secret_values": ["spark-openrouter-key", "spark-asr-key"]}))
    r = _apply_setup(tmp_path, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "两条密钥都已有值" in r.stdout
    assert "secrets versions add spark-smtp-password" in r.stdout and "Mail Send" in r.stdout
    st = json.loads(state.read_text())
    sa = f"serviceAccount:spark-vm@{PROJECT}.iam.gserviceaccount.com"
    assert st["secrets"]["spark-smtp-password"] == [["roles/secretmanager.secretAccessor", sa]]


def test_cloud_setup_log_alert_policy(tmp_path):
    env, log, state = _real_tools_env(tmp_path)
    r = _apply_setup(tmp_path, env, "--monitoring")
    assert r.returncode == 0, r.stdout + r.stderr
    st = json.loads(state.read_text())
    assert [a["displayName"] for a in st["alerts"]] == ["spark-health-failing", "spark-alert-lines",
                                                        "spark-worker-heartbeat-missing"]
    pol = st["alerts"][1]
    cond = pol["conditions"][0]["conditionMatchedLog"]
    # 只认行首，并且只认 worker、mailer 两个单元：接口的访问日志里出现这串字也对不上
    assert 'jsonPayload.MESSAGE =~ "^SPARK_ALERT kind="' in cond["filter"]
    assert 'jsonPayload._SYSTEMD_UNIT =~ "^spark-(worker|mailer)[.]service$"' in cond["filter"]
    assert "spark-api" not in cond["filter"]
    # 心跳缺失：日志指标 + 2 小时没有数据就告警
    assert st["metrics"] == ["spark-worker-heartbeat"]
    mf = st["metric_filters"]["spark-worker-heartbeat"]
    assert 'jsonPayload.MESSAGE = "SPARK_HEARTBEAT worker"' in mf and "spark-worker.service" in mf
    hb = st["alerts"][2]
    absent = hb["conditions"][0]["conditionAbsent"]
    assert absent["duration"] == "7200s"
    assert "logging.googleapis.com/user/spark-worker-heartbeat" in absent["filter"]
    assert hb["notificationChannels"] == [f"projects/{PROJECT}/notificationChannels/77"]
    assert pol["alertStrategy"]["notificationRateLimit"]["period"] == "3600s"
    assert pol["notificationChannels"] == [f"projects/{PROJECT}/notificationChannels/77"]
    assert not list(tmp_path.glob("spark-alert-policy.*"))
    # 再跑一遍：同名就跳过
    log.write_text("")
    r2 = _apply_setup(tmp_path, env, "--monitoring")
    assert r2.returncode == 0 and "已有告警策略：spark-alert-lines" in r2.stdout
    assert "已有告警策略：spark-worker-heartbeat-missing" in r2.stdout and "已有日志指标：spark-worker-heartbeat" in r2.stdout
    assert [c for c in _gcloud_calls(log) if _is_mutation(c)] == []



# ---------------------------------------------------------------- release / rollback / tunnel / status

def _git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@example.invalid", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _mini_repo(tmp_path) -> tuple[pathlib.Path, str, str]:
    """临时 git 仓库：只放 make-release.sh 要的几样，加上现在工作区里的 cloud/deploy/。
    两个提交：第一个只有 0001 迁移，第二个加了 0002。返回（仓库，旧提交，新提交）。"""
    if not shutil.which("git"):
        pytest.skip("没有 git")
    repo = tmp_path / "repo"
    shutil.copytree(DEPLOY, repo / "cloud" / "deploy", ignore=shutil.ignore_patterns("__pycache__"))
    for rel, body in {"bin/spark-cloud": "#!/usr/bin/env python3\n", "core/__init__.py": "",
                      "apps/__init__.py": "", "apps/summit/__init__.py": "", "requirements.txt": "flask==3.1.3\n",
                      "cloud/__init__.py": "", "cloud/db/migrations/0001_accounts.sql": "-- 1\n"}.items():
        f = repo / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "one")
    old = _git(repo, "rev-parse", "HEAD")
    (repo / "cloud/db/migrations/0002_jobs.sql").write_text("-- 2\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "two")
    new = _git(repo, "rev-parse", "HEAD")
    return repo, old, new


def _ssh_commands(log):
    out = []
    for c in _gcloud_calls(log):
        if c[:2] == ["compute", "ssh"]:
            cmd = next((a.split("=", 1)[1] for a in c if a.startswith("--command=")), "")
            out.append(cmd)
    return out


def _release(tmp_path, repo, env, *args):
    return _run("release.sh", ["--config", str(_config(tmp_path)), *args], env, timeout=180,
                scripts_dir=repo / "cloud" / "deploy" / "scripts" / "gcp")


def test_release_apply_first_upload_install_switch_then_idempotent(tmp_path):
    repo, _, sha = _mini_repo(tmp_path)
    short = sha[:12]
    env, log, state = _real_tools_env(tmp_path)
    env["SPARK_RELEASE_DIR"] = str(tmp_path / "rel")
    state.write_text(json.dumps({"host": {"ready": True}}))
    r = _release(tmp_path, repo, env, "--apply", "HEAD")
    assert r.returncode == 0, r.stdout + r.stderr
    pkg = tmp_path / "rel" / f"spark-{short}.tar.gz"
    assert pkg.exists()
    import hashlib
    pkg_sha = hashlib.sha256(pkg.read_bytes()).hexdigest()
    cmds = _ssh_commands(log)
    assert "installed=" in cmds[0]
    assert cmds[1] == "mkdir -p -m 0700 $HOME/spark-deploy"
    assert cmds[2] == (f"sudo /opt/spark/bin/spark-release install {short} --sha256 {pkg_sha} "
                       "--from $HOME/spark-deploy --apply")
    # 第一次上线（主机上还没有发布）：没有快照，直接切换
    assert cmds[3] == f"sudo /opt/spark/bin/spark-release switch {short} --apply"
    assert len(cmds) == 4
    scp = [c for c in _gcloud_calls(log) if c[:2] == ["compute", "scp"]]
    assert len(scp) == 1
    files = [a for a in scp[0][2:] if not a.startswith("-")]
    assert files[-1] == "spark-server:spark-deploy/"
    assert [pathlib.Path(f).name for f in files[:-1]] == [f"spark-{short}.tar.gz", "host-install.sh",
                                                          "host-release.sh"]
    assert not any(c[:3] == ["compute", "disks", "snapshot"] for c in _gcloud_calls(log))
    # 临时目录用完删了；仓库没被改动
    assert not list(tmp_path.glob("spark-release.*"))
    assert _git(repo, "status", "--porcelain") == ""

    # 第二遍：已装、已是当前发布 → 不重打包、不上传、不重装；切换只是把服务起齐
    log.write_text("")
    r2 = _release(tmp_path, repo, env, "--apply", "HEAD")
    assert r2.returncode == 0, r2.stdout + r2.stderr
    cmds2 = _ssh_commands(log)
    assert len(cmds2) == 2 and "installed=" in cmds2[0]
    assert cmds2[1] == f"sudo /opt/spark/bin/spark-release switch {short} --apply"
    assert not any(c[:2] == ["compute", "scp"] for c in _gcloud_calls(log))
    assert "已有：" in r2.stdout


def test_release_no_switch(tmp_path):
    repo, _, sha = _mini_repo(tmp_path)
    env, log, state = _real_tools_env(tmp_path)
    env["SPARK_RELEASE_DIR"] = str(tmp_path / "rel")
    state.write_text(json.dumps({"host": {"ready": True}}))
    r = _release(tmp_path, repo, env, "--apply", "--no-switch", "HEAD")
    assert r.returncode == 0, r.stdout + r.stderr
    assert not any("switch" in c or " stop" in c for c in _ssh_commands(log))


def test_release_fresh_host_stops_after_upload(tmp_path):
    repo, _, _ = _mini_repo(tmp_path)
    env, log, state = _real_tools_env(tmp_path)
    env["SPARK_RELEASE_DIR"] = str(tmp_path / "rel")
    state.write_text(json.dumps({"host": {"ready": False}}))
    r = _release(tmp_path, repo, env, "--apply", "HEAD")
    assert r.returncode == 0, r.stderr
    cmds = _ssh_commands(log)
    assert not any("spark-release" in c and "installed=" not in c for c in cmds)
    assert any(c[:2] == ["compute", "scp"] for c in _gcloud_calls(log))
    assert (f"host-install.sh --domain {DOMAIN} --data-device /dev/disk/by-id/google-spark-data "
            "--upstream-dns 169.254.169.254 --python-sha256") in r.stdout


def test_release_with_new_migration_snapshots_first(tmp_path):
    repo, old, sha = _mini_repo(tmp_path)
    short = sha[:12]
    env, log, state = _real_tools_env(tmp_path)
    env["SPARK_RELEASE_DIR"] = str(tmp_path / "rel")
    state.write_text(json.dumps({"host": {"ready": True, "installed": True, "current": old[:12]}}))
    r = _release(tmp_path, repo, env, "--apply", "HEAD")
    assert r.returncode == 0, r.stdout + r.stderr
    calls = _gcloud_calls(log)
    seq = []
    for c in calls:
        if c[:2] == ["compute", "ssh"]:
            seq.append("ssh:" + next(a for a in c if a.startswith("--command="))[10:])
        elif c[:3] == ["compute", "disks", "snapshot"]:
            seq.append("snapshot:" + next(a for a in c if a.startswith("--snapshot-names="))[17:])
    assert "旧代码起不来" in r.stdout
    assert seq[1:] == ["ssh:sudo /opt/spark/bin/spark-release stop --apply",
                       f"snapshot:spark-data-before-{short}",
                       f"ssh:sudo /opt/spark/bin/spark-release switch {short} --after-snapshot --apply"]
    snap = [c for c in calls if c[:3] == ["compute", "disks", "snapshot"]][0]
    assert "--storage-location=eu" in snap

    # 再跑一遍：快照已有就不再打
    st = json.loads(state.read_text())
    st["host"]["current"] = old[:12]
    state.write_text(json.dumps(st))
    log.write_text("")
    r2 = _release(tmp_path, repo, env, "--apply", "HEAD")
    assert r2.returncode == 3, r2.stdout + r2.stderr
    assert "已有同名快照" in r2.stderr
    assert not any(c[:3] == ["compute", "disks", "snapshot"] for c in _gcloud_calls(log))


def test_release_same_migrations_no_snapshot(tmp_path):
    repo, old, sha = _mini_repo(tmp_path)
    (repo / "core" / "x.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "three")
    newest = _git(repo, "rev-parse", "HEAD")
    env, log, state = _real_tools_env(tmp_path)
    env["SPARK_RELEASE_DIR"] = str(tmp_path / "rel")
    state.write_text(json.dumps({"host": {"ready": True, "current": sha[:12]}}))
    r = _release(tmp_path, repo, env, "--apply", "HEAD")
    assert r.returncode == 0, r.stdout + r.stderr
    assert not any(c[:3] == ["compute", "disks", "snapshot"] for c in _gcloud_calls(log))
    assert _ssh_commands(log)[-1] == f"sudo /opt/spark/bin/spark-release switch {newest[:12]} --apply"


def test_release_rejects_unknown_commit(tmp_path):
    repo, _, _ = _mini_repo(tmp_path)
    env, log, _, _ = _fake_env(tmp_path)
    r = _release(tmp_path, repo, env, "no-such-ref-xyz")
    assert r.returncode == 1
    assert _calls(log) == []


def test_rollback_apply(tmp_path):
    env, log, state = _real_tools_env(tmp_path)
    r = _run("gcp/rollback.sh", ["--config", str(_config(tmp_path)), "--apply"], env)
    assert r.returncode == 0, r.stderr
    assert _ssh_commands(log) == ["sudo /opt/spark/bin/spark-release switch --previous --apply"]
    log.write_text("")
    r = _run("gcp/rollback.sh", ["--config", str(_config(tmp_path)), "--apply", "0123456789ab"], env)
    assert r.returncode == 0, r.stderr
    assert _ssh_commands(log) == ["sudo /opt/spark/bin/spark-release switch 0123456789ab --apply"]


def test_console_tunnel_apply(tmp_path):
    env, log, state = _real_tools_env(tmp_path)
    r = _run("gcp/console-tunnel.sh", ["--config", str(_config(tmp_path)), "--apply"], env)
    assert r.returncode == 0, r.stderr
    calls = [json.loads(line) for line in _calls(log) if line.startswith("[")]
    assert len(calls) == 1
    argv = calls[0]
    assert argv[:5] == ["gcloud", f"--project={PROJECT}", "compute", "ssh", "spark-server"]
    assert "--tunnel-through-iap" in argv
    tail = argv[argv.index("--") + 1:]
    assert tail == ["-N", "-o", "ExitOnForwardFailure=yes", "-L", "127.0.0.1:8781:127.0.0.1:8781"]


def test_status_apply_is_read_only(tmp_path):
    env, log, state = _real_tools_env(tmp_path)
    state.write_text(json.dumps({"secret_values": ["spark-openrouter-key"]}))
    r = _run("gcp/status.sh", ["--config", str(_config(tmp_path)), "--apply"], env)
    # spark-asr-key 没有值：警告，退出码 3
    assert r.returncode == 3, r.stdout + r.stderr
    assert "spark-asr-key" in r.stderr
    for c in _gcloud_calls(log):
        if c[:2] == ["compute", "ssh"]:
            continue
        assert not _is_mutation(c), c
    # 健康检查走的是假 curl
    assert any(line.startswith("curl ") and f"https://{DOMAIN}/api/v1/health" in line for line in _calls(log))


# ---------------------------------------------------------------- worker 的地址限制

def _nets(value: str):
    return [ipaddress.ip_network(x, strict=True) for x in value.split()]


def _blocked(addr: str, deny, allow) -> bool:
    """systemd 的规则：先看放行表，命中就放；再看拒绝表，命中就挡；都不命中就放。"""
    ip = ipaddress.ip_address(addr)
    if any(ip in n for n in allow if n.version == ip.version):
        return False
    return any(ip in n for n in deny if n.version == ip.version)


def test_worker_blocks_metadata_and_private_networks():
    u = parse_unit(WORKER_UNIT)
    deny = _nets(one(u, "Service", "IPAddressDeny"))
    allow = _nets(one(u, "Service", "IPAddressAllow"))
    assert "any" not in one(u, "Service", "IPAddressDeny")
    for addr in ("169.254.169.254", "169.254.0.1", "10.128.0.2", "10.0.0.1", "172.16.5.4", "172.31.255.255",
                 "192.168.1.1", "100.64.0.1", "127.0.0.1", "127.0.0.3", "0.0.0.0", "::1", "fd20:ce::254",
                 "fe80::1"):
        assert _blocked(addr, deny, allow), addr
    for addr in ("8.8.8.8", "1.1.1.1", "104.18.0.1", "142.250.0.1", "35.235.240.1", "172.32.0.1",
                 "2606:4700::1111", "127.0.0.53", "127.0.0.2"):
        assert not _blocked(addr, deny, allow), addr
    # 127.0.0.53：systemd-resolved；127.0.0.2：本机转写服务。127.0.0.1（接口 8780、管理后台 8781）照样挡
    assert allow == [ipaddress.ip_network("127.0.0.53/32"), ipaddress.ip_network("127.0.0.2/32")]
    assert _blocked("127.0.0.1", deny, allow)
    # worker 改问 systemd-resolved（127.0.0.53），不直接问元数据服务器
    assert one(u, "Service", "BindReadOnlyPaths") == "/run/systemd/resolve/stub-resolv.conf:/etc/resolv.conf"
    assert "systemd-resolved.service" in one(u, "Unit", "After").split()


def test_worker_gets_keys_from_separate_unit():
    u = parse_unit(WORKER_UNIT)
    assert not values(u, "Service", "ExecStartPre"), "取钥匙不能留在 worker 单元里：IPAddressDeny 会挡住它"
    assert "fetch-secrets" not in "\n".join(v for _, v in u["Service"])
    assert one(u, "Unit", "Requires") == "spark-secrets.service"
    assert "spark-secrets.service" in one(u, "Unit", "After").split()
    assert one(u, "Service", "EnvironmentFile") == "-/run/spark/secrets.env"
    assert one(u, "Service", "ExecStartPost") == "+/bin/rm -f /run/spark/secrets.env"
    assert one(u, "Service", "ExecStopPost") == "+/bin/rm -f /run/spark/secrets.env"


def test_secrets_unit():
    s = parse_unit(SECRETS_UNIT)
    assert set(s) == {"Unit", "Service"}, "spark-secrets 不 enable：没有 [Install]"
    assert one(s, "Service", "Type") == "oneshot"
    assert one(s, "Service", "ExecStart") == "/opt/spark/bin/fetch-secrets"
    assert one(s, "Service", "User") == "root"
    # 要连元数据服务器和 Secret Manager：不能有地址限制，也不能关网络
    assert not values(s, "Service", "IPAddressDeny")
    assert not values(s, "Service", "PrivateNetwork")
    # 跑完回到 inactive：每次起 worker 都重新取
    assert values(s, "Service", "RemainAfterExit") in ([], ["no"])
    assert one(s, "Service", "RuntimeDirectory") == "spark"
    assert one(s, "Service", "RuntimeDirectoryMode") == "0700"
    assert one(s, "Service", "RuntimeDirectoryPreserve") == "yes"
    assert one(s, "Service", "UMask") == "0077"
    assert "network-online.target" in one(s, "Unit", "After")
    # 没有钥匙写在单元里
    assert "API_KEY" not in _text(SECRETS_UNIT)


def test_api_unit_still_denies_everything_but_localhost():
    u = parse_unit(DEPLOY / "spark-api.service")
    assert one(u, "Service", "IPAddressDeny") == "any"
    assert one(u, "Service", "IPAddressAllow") == "localhost"


def test_host_release_installs_all_units():
    text = _text(SCRIPTS_DIR / "host-release.sh")
    m = re.search(r'^UNITS="([^"]+)"', text, re.M)
    units = set(m.group(1).split())
    on_disk = {p.name for p in DEPLOY.iterdir() if p.suffix in (".service", ".timer")}
    assert units == on_disk
    # spark-secrets 由 worker 拉起，不 enable
    enable = re.search(r"systemctl enable ([^\n]+)", text).group(1)
    assert "spark-secrets" not in enable and "spark-worker.service" in enable


def test_host_install_resolved_upstream_from_argument():
    text = _text(SCRIPTS_DIR / "host-install.sh")
    assert "DNS=${UPSTREAM_DNS}" in text
    assert "systemd-resolved" in text
    gcp = _text(GCP_LIB)
    assert 'GCE_DNS="169.254.169.254"' in gcp and 'DATA_DEVICE="/dev/disk/by-id/google-spark-data"' in gcp
    # 空白盘才格式化：先用 wipefs --no-act 和 blkid 看
    assert "wipefs --no-act" in text and "blkid -p" in text
    assert text.index("wipefs --no-act") < text.index("run mkfs.ext4")


def test_host_release_stop_exports_db_first():
    text = _text(SCRIPTS_DIR / "host-release.sh")
    body = text.split("cmd_stop() {", 1)[1].split("\n}\n", 1)[0]
    assert body.index("spark-db-backup.service") < body.index("systemctl stop spark-worker.service")
    assert "schema_migrations" in text and "旧代码起不来" in text


def test_host_release_preview_stop_shows_backup(tmp_path):
    env, log, _, _ = _fake_env(tmp_path)
    r = _run("host-release.sh", ["stop"], env)
    assert r.returncode == 0, r.stderr
    lines = [line for line in r.stdout.splitlines() if line.startswith("将执行：")]
    assert lines[0] == "将执行：systemctl start spark-db-backup.service"
    assert lines[1] == "将执行：systemctl stop spark-worker.service"


def test_gpu_flags_in_apply(tmp_path):
    env, log, state = _real_tools_env(tmp_path)
    cfg = _config(tmp_path, SPARK_MACHINE_TYPE="g2-standard-4", SPARK_ACCELERATOR="nvidia-l4")
    r = _run("gcp/cloud-setup.sh", ["--config", str(cfg), "--apply"], env)
    assert r.returncode == 0, r.stdout + r.stderr
    create = [c for c in _gcloud_calls(log) if c[:3] == ["compute", "instances", "create"]][0]
    assert "--machine-type=g2-standard-4" in create
    assert "--accelerator=type=nvidia-l4,count=1" in create
    assert "--maintenance-policy=TERMINATE" in create


def test_default_machine_type_no_gpu(tmp_path):
    env, log, state = _real_tools_env(tmp_path)
    r = _run("gcp/cloud-setup.sh", ["--config", str(_config(tmp_path)), "--apply"], env)
    assert r.returncode == 0, r.stderr
    create = [c for c in _gcloud_calls(log) if c[:3] == ["compute", "instances", "create"]][0]
    assert "--machine-type=e2-standard-2" in create
    assert not any(a.startswith("--accelerator") for a in create)


def test_ssh_tunnel_apply(tmp_path):
    env, log, _, _ = _fake_env(tmp_path)
    r = _run("ssh-tunnel.sh", ["--apply", "--target", "admin@spark-host", "--local-port", "18781"], env)
    assert r.returncode == 0, r.stderr
    assert _calls(log) == ["ssh -N -o ExitOnForwardFailure=yes -o StrictHostKeyChecking=ask "
                           "-L 127.0.0.1:18781:127.0.0.1:8781 -- admin@spark-host"]


def test_ssh_tunnel_reads_target_from_config(tmp_path):
    env, log, _, _ = _fake_env(tmp_path)
    cfg = _config(tmp_path, SPARK_SSH_TARGET="ops@203.0.113.7")
    r = _run("ssh-tunnel.sh", ["--apply", "--config", str(cfg)], env)
    assert r.returncode == 0, r.stderr
    assert _calls(log)[-1].endswith("-- ops@203.0.113.7")


# ---------------------------------------------------------------- 钥匙文件（跟厂商无关的来源）

FETCH = DEPLOY / "fetch-secrets"
FAKE_OR = "fake-openrouter-Qx8"   # 测试用的假值，不是钥匙
FAKE_ASR = "fake-asr-Lp2"


def _run_fetch_with_file(tmp_path, content, mode=0o600, gcloud_body="exit 7\n"):
    keys = tmp_path / "keys.env"
    keys.write_text(content, encoding="utf-8")
    keys.chmod(mode)
    bindir = tmp_path / "gbin"
    bindir.mkdir(exist_ok=True)
    g = bindir / "gcloud"
    g.write_text("#!/bin/sh\necho called >> \"$0.log\"\n" + gcloud_body, encoding="utf-8")
    g.chmod(0o755)
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "SPARK_SECRETS_DIR": str(tmp_path / "run" / "spark"),
           "SPARK_KEYS_FILE": str(keys), "HOME": str(tmp_path), "LANG": "C.UTF-8"}
    r = subprocess.run([_bash(), str(FETCH)], env=env, capture_output=True, text=True, timeout=30)
    return r, tmp_path / "run" / "spark" / "secrets.env", bindir / "gcloud.log"


def test_fetch_secrets_from_key_file(tmp_path):
    r, out, glog = _run_fetch_with_file(
        tmp_path, f"# 钥匙\nSPARK_CLOUD_OPENROUTER_API_KEY={FAKE_OR}\nSPARK_CLOUD_ASR_API_KEY={FAKE_ASR}\n")
    assert r.returncode == 0, r.stderr
    assert FAKE_OR not in r.stdout + r.stderr and FAKE_ASR not in r.stdout + r.stderr
    assert out.read_text() == f"SPARK_CLOUD_OPENROUTER_API_KEY={FAKE_OR}\nSPARK_CLOUD_ASR_API_KEY={FAKE_ASR}\n"
    assert oct(out.stat().st_mode & 0o777) == "0o600"
    assert not glog.exists(), "有钥匙文件时不调 gcloud"
    assert "钥匙文件" in r.stderr


@pytest.mark.parametrize("content,mode,word", [
    (f"SPARK_CLOUD_OPENROUTER_API_KEY={FAKE_OR}\nSPARK_CLOUD_ASR_API_KEY={FAKE_ASR}\n", 0o644, "0600"),
    (f"SPARK_CLOUD_OPENROUTER_API_KEY={FAKE_OR}\n", 0o600, "SPARK_CLOUD_ASR_API_KEY"),
    (f"SPARK_CLOUD_OPENROUTER_API_KEY={FAKE_OR} x\nSPARK_CLOUD_ASR_API_KEY={FAKE_ASR}\n", 0o600, "不许的字符"),
    (f"OTHER={FAKE_OR}\n", 0o600, "不认识"),
])
def test_fetch_secrets_key_file_rejected(tmp_path, content, mode, word):
    r, out, glog = _run_fetch_with_file(tmp_path, content, mode)
    assert r.returncode != 0
    assert word in r.stderr
    assert FAKE_OR not in r.stdout + r.stderr and FAKE_ASR not in r.stdout + r.stderr
    assert not out.exists()
    assert not glog.exists()


def test_fetch_secrets_key_file_symlink_rejected(tmp_path):
    real = tmp_path / "real.env"
    real.write_text(f"SPARK_CLOUD_OPENROUTER_API_KEY={FAKE_OR}\nSPARK_CLOUD_ASR_API_KEY={FAKE_ASR}\n")
    real.chmod(0o600)
    link = tmp_path / "keys.env"
    link.symlink_to(real)
    env = {"PATH": "/usr/bin:/bin", "SPARK_SECRETS_DIR": str(tmp_path / "run"), "SPARK_KEYS_FILE": str(link),
           "HOME": str(tmp_path)}
    r = subprocess.run([_bash(), str(FETCH)], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode != 0 and "符号链接" in r.stderr
    assert not (tmp_path / "run" / "secrets.env").exists()


def test_secrets_unit_can_read_key_file():
    s = parse_unit(SECRETS_UNIT)
    # ProtectSystem=strict 下 /etc 只读，能读；不能有 InaccessiblePaths 挡住 /etc/spark
    assert not values(s, "Service", "InaccessiblePaths")
    assert "/etc/spark/keys.env" in _text(FETCH)


# ---------------------------------------------------------------- 审查后补的

def test_existing_vm_without_tag_warns(tmp_path):
    env, log, state = _real_tools_env(tmp_path)
    state.write_text(json.dumps({"instances": {"spark-server": ["spark-server", "spark-data"]},
                                 "vm_meta": {"spark-server": {"tags": [], "sa": "other@x.iam.gserviceaccount.com"}}}))
    r = _apply_setup(tmp_path, env)
    assert r.returncode == 3, r.stdout + r.stderr
    assert "没有标签 spark-server" in r.stderr and "服务账号" in r.stderr
    assert not any(c[:3] == ["compute", "instances", "create"] for c in _gcloud_calls(log))


def test_config_symlink_rejected(tmp_path):
    env, log, _, _ = _fake_env(tmp_path)
    real = _config(tmp_path)
    link = tmp_path / "link.env"
    link.symlink_to(real)
    r = _run("gcp/cloud-setup.sh", ["--config", str(link)], env)
    assert r.returncode == 1 and "符号链接" in r.stderr
    assert _calls(log) == []


def test_secrets_unit_waits_for_data_disk():
    s = parse_unit(SECRETS_UNIT)
    assert one(s, "Unit", "RequiresMountsFor") == "/mnt/spark"
    assert one(s, "Unit", "AssertPathIsMountPoint") == "/mnt/spark"


def test_host_install_disk_probe_is_strict():
    text = _text(SCRIPTS_DIR / "host-install.sh")
    probe = text.split('step "6. 数据盘', 1)[1].split('step "7.', 1)[0]
    # 探测出错不能被当成空白盘
    assert 'wipefs --no-act --noheadings -- "$real_dev")" || die' in probe
    assert "blkid_rc" in probe and "0 | 2) ;;" in probe
    between = probe.split('[ -b "$DATA_DEV" ]')[1].split("run mkfs.ext4")[0]
    assert "|| true" not in between.replace('2>/dev/null || true)"\n\tif [ "$real_dev"', "")
    # 已挂载的设备、系统盘不碰
    assert "MOUNTPOINT" in probe and "findmnt -n -o SOURCE /" in probe
    # LLMNR、mDNS 关掉
    assert "LLMNR=no" in text and "MulticastDNS=no" in text


def test_printed_key_command_runs_in_bash_and_rejects_empty(tmp_path):
    env, log, state = _real_tools_env(tmp_path)
    r = _apply_setup(tmp_path, env)
    line = next(x.strip() for x in r.stdout.splitlines() if "spark-openrouter-key 的值" in x)
    assert line.startswith("bash -c '") and line.endswith("--data-file=-'")
    # 拿假 gcloud 实跑这一行：空值被拒，gcloud 不被调
    log.write_text("")
    rr = subprocess.run(["/bin/sh", "-c", line], input="\n", env=env, capture_output=True, text=True, timeout=30)
    assert rr.returncode == 1 and "空值" in rr.stderr
    assert _gcloud_calls(log) == []
    # 有值：值经标准输入交给 gcloud，不在参数里
    rr = subprocess.run(["/bin/sh", "-c", line], input="fake-value-Zt9\n", env=env, capture_output=True,
                        text=True, timeout=30)
    assert rr.returncode == 0, rr.stderr
    calls = _gcloud_calls(log)
    assert calls and calls[-1][:4] == ["secrets", "versions", "add", "spark-openrouter-key"]
    assert not any("fake-value-Zt9" in a for c in calls for a in c)
    assert "fake-value-Zt9" not in rr.stdout + rr.stderr
    assert json.loads(state.read_text())["secret_lengths"]["spark-openrouter-key"] == len("fake-value-Zt9")


# ---------------------------------------------------------------- spark-release switch：新迁移要 --after-snapshot

def _fake_host(tmp_path):
    """假主机：复制 host-release.sh，把 BASE、DATA 换成临时目录；systemctl 等换成只记录的假程序。
    两个发布：old 只有 0001，new 多一个 0002。app 指向 old。返回（脚本, 环境, 基础目录, 日志）。"""
    base = tmp_path / "host" / "opt-spark"
    data = tmp_path / "host" / "mnt-spark"  # 不建：switch 改完链接就停在「数据根目录还没建」
    old, new = "a" * 12, "b" * 12
    for rel, migs in ((old, ["0001_accounts.sql"]), (new, ["0001_accounts.sql", "0002_jobs.sql"])):
        mig = base / "releases" / rel / "cloud" / "db" / "migrations"
        mig.mkdir(parents=True)
        for m in migs:
            (mig / m).write_text("-- x\n", encoding="utf-8")
        (base / "releases" / rel / ".spark-installed").write_text("", encoding="utf-8")
    (base / "app").symlink_to(f"releases/{old}")
    src = (SCRIPTS_DIR / "host-release.sh").read_text(encoding="utf-8")
    src = src.replace('BASE="/opt/spark"', f'BASE="{base}"', 1).replace('DATA="/mnt/spark"', f'DATA="{data}"', 1)
    assert str(base) in src and str(data) in src
    etc = tmp_path / "host" / "etc"  # 脚本里所有 /etc/ 都换掉，绝不碰真的 /etc
    dropin = etc / "systemd" / "system" / "caddy.service.d"
    dropin.mkdir(parents=True)
    (dropin / "spark.conf").write_text(f"[Service]\nEnvironment=SPARK_DOMAIN={DOMAIN}\n", encoding="utf-8")
    src = src.replace("/etc/", f"{etc}/")
    script = tmp_path / "host" / "spark-release"
    script.write_text(src, encoding="utf-8")
    bindir = tmp_path / "fakebin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    for name in ["systemctl", "systemd-analyze", "install", "runuser", "caddy", "curl"]:
        p = bindir / name
        p.write_text(FAKE_LOGGER, encoding="utf-8")
        p.chmod(0o755)
    (bindir / "id").write_text("#!/bin/sh\necho 0\n", encoding="utf-8")  # 过 need_root
    (bindir / "mv").write_text('#!/bin/sh\nif [ "$1" = "-T" ]; then shift; if [ "$(uname)" = Darwin ]; then exec /bin/mv -h "$@"; fi; exec /bin/mv -T "$@"; fi\nexec /bin/mv "$@"\n', encoding="utf-8")  # macOS 的 mv 没有 -T，用 -h 代替（Linux 上直接用真的 mv -T）
    for n in ("id", "mv"):
        (bindir / n).chmod(0o755)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(home), "TMPDIR": str(tmp_path), "FAKE_LOG": str(log),
           "LANG": "C.UTF-8"}
    return script, env, base, log


def test_switch_新迁移_没带after_snapshot_拒绝_链接不动(tmp_path):
    script, env, base, log = _fake_host(tmp_path)
    r = subprocess.run([_bash(), str(script), "switch", "b" * 12, "--apply"], env=env, capture_output=True,
                       text=True, timeout=60, cwd=env["HOME"])
    assert r.returncode != 0, r.stdout + r.stderr
    assert "--after-snapshot" in r.stderr and "0002_jobs.sql" in r.stderr
    assert os.readlink(base / "app") == "releases/" + "a" * 12
    assert not (base / "app.prev").exists()
    # 拒绝发生在停 worker 之前
    assert not any("systemctl" in c for c in _calls(log))


def test_switch_新迁移_带after_snapshot_照常切换(tmp_path):
    script, env, base, log = _fake_host(tmp_path)
    r = subprocess.run([_bash(), str(script), "switch", "b" * 12, "--after-snapshot", "--apply"], env=env,
                       capture_output=True, text=True, timeout=60, cwd=env["HOME"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert os.readlink(base / "app") == "releases/" + "b" * 12
    assert os.readlink(base / "app.prev") == "releases/" + "a" * 12
    assert "警告：这次带新的数据库迁移" in r.stdout


# ---------------------------------------------------------------- 管理后台单元跟着切换走（第 2 步第 9 批）

def test_host_release_preview_switch_handles_console(tmp_path):
    env, log, _, _ = _fake_env(tmp_path)
    r = _run("host-release.sh", ["switch", "0123456789ab"], env)
    assert r.returncode == 0, r.stderr
    lines = [line for line in r.stdout.splitlines() if line.startswith("将执行：")]
    stop_worker = lines.index("将执行：systemctl stop spark-worker.service")
    assert lines[stop_worker + 1] == "将执行：systemctl stop spark-console.service"
    assert "将执行：systemctl enable spark-console.service" in lines
    assert "将执行：systemctl restart spark-console.service" in lines
    verify = [line for line in lines if "systemd-analyze verify" in line][0]
    assert "/etc/systemd/system/spark-console.service" in verify
    # 管理后台最后起：它起不来时 worker、接口、Caddy 已经起来了
    start_worker = lines.index("将执行：systemctl start spark-worker.service")
    restart_api = lines.index("将执行：systemctl restart spark-api.service")
    caddy = max(i for i, line in enumerate(lines) if "caddy.service" in line and "enable" not in line)
    enable_console = lines.index("将执行：systemctl enable spark-console.service")
    restart_console = lines.index("将执行：systemctl restart spark-console.service")
    assert restart_api < start_worker < caddy < enable_console < restart_console
    # 管理后台是最后一个必须起来的；发信进程排在它后面，起不来只报警告（发邮件那一批）
    assert restart_console == max(i for i, line in enumerate(lines)
                                  if line.startswith("将执行：systemctl ") and "spark-mailer" not in line)
    enable_mailer = lines.index("将执行：systemctl enable spark-mailer.service")
    restart_mailer = lines.index("将执行：systemctl restart spark-mailer.service")
    assert restart_console < enable_mailer < restart_mailer
    assert lines[stop_worker + 2] == "将执行：systemctl stop spark-mailer.service"
    assert "apply 时：systemctl is-enabled" in r.stdout


def _masked_systemctl(bindir, masked_unit):
    """systemctl 的替身：记下参数；is-enabled <masked_unit> 回 masked（退出码 1，跟真的一样）。"""
    (bindir / "systemctl").write_text(
        '#!/bin/sh\nprintf \'%s\\n\' "$(basename "$0") $*" >> "$FAKE_LOG"\n'
        f'if [ "$1" = is-enabled ] && [ "$2" = "{masked_unit}" ]; then echo masked; exit 1; fi\nexit 0\n',
        encoding="utf-8")


@pytest.mark.parametrize("unit", ["spark-console.service", "spark-worker.service"])
def test_switch_有单元被mask_停下_不停不装(tmp_path, unit):
    script, env, base, log = _fake_host(tmp_path)
    _release_with_units(base, "b" * 12, with_console=True)
    _masked_systemctl(pathlib.Path(env["PATH"].split(":")[0]), unit)
    r = subprocess.run([_bash(), str(script), "switch", "b" * 12, "--after-snapshot", "--apply"], env=env,
                       capture_output=True, text=True, timeout=60, cwd=env["HOME"])
    assert r.returncode != 0, r.stdout + r.stderr
    assert "被 mask" in r.stdout + r.stderr and unit in r.stdout
    calls = _calls(log)
    assert all(c.startswith("systemctl is-enabled ") for c in calls), calls
    assert not any(c.startswith(("install ", "systemd-analyze")) for c in calls)
    # 链接也没动
    assert os.readlink(base / "app") == "releases/" + "a" * 12


def test_switch_单元文件是链接也算mask(tmp_path):
    script, env, base, log = _fake_host(tmp_path)
    _release_with_units(base, "b" * 12, with_console=True)
    (tmp_path / "host" / "etc" / "systemd" / "system" / "spark-api.service").symlink_to("/dev/null")
    r = subprocess.run([_bash(), str(script), "switch", "b" * 12, "--after-snapshot", "--apply"], env=env,
                       capture_output=True, text=True, timeout=60, cwd=env["HOME"])
    assert r.returncode != 0
    assert "spark-api.service" in r.stdout
    assert not any(c.startswith(("install ", "systemctl stop")) for c in _calls(log))


def test_release_reruns_switch_when_host_release_script_changed(tmp_path):
    """第 2 步第 9 批：主机上的 spark-release 是旧的，切换完对同一个发布再跑一次（新单元才装得上）。"""
    import hashlib
    repo, _, sha = _mini_repo(tmp_path)
    short = sha[:12]
    env, log, state = _real_tools_env(tmp_path)
    env["SPARK_RELEASE_DIR"] = str(tmp_path / "rel")
    state.write_text(json.dumps({"host": {"ready": True, "installed": True, "current": short, "releaser": "0" * 64}}))
    r = _release(tmp_path, repo, env, "--apply", "HEAD")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _ssh_commands(log)[1:] == [f"sudo /opt/spark/bin/spark-release switch {short} --apply"] * 2
    assert "再跑一次切换" in r.stdout
    # 主机上已经是这个版本：不再切
    same = hashlib.sha256((repo / "cloud/deploy/scripts/host-release.sh").read_bytes()).hexdigest()
    st = json.loads(state.read_text())
    st["host"]["releaser"] = same
    state.write_text(json.dumps(st))
    log.write_text("")
    r = _release(tmp_path, repo, env, "--apply", "HEAD")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _ssh_commands(log)[1:] == [f"sudo /opt/spark/bin/spark-release switch {short} --apply"]
    assert "一样，不用再切换" in r.stdout


def test_host_release_preview_stop_also_stops_console(tmp_path):
    env, log, _, _ = _fake_env(tmp_path)
    r = _run("host-release.sh", ["stop"], env)
    assert r.returncode == 0, r.stderr
    lines = [line for line in r.stdout.splitlines() if line.startswith("将执行：")]
    assert lines[:5] == ["将执行：systemctl start spark-db-backup.service", "将执行：systemctl stop spark-worker.service",
                         "将执行：systemctl stop spark-api.service", "将执行：systemctl stop spark-console.service",
                         "将执行：systemctl stop spark-mailer.service"]


def _release_with_units(base, rel, with_console: bool):
    d = base / "releases" / rel / "cloud" / "deploy"
    (d / "scripts").mkdir(parents=True, exist_ok=True)
    for name in ("fetch-secrets", "backup-db", "Caddyfile", "scripts/host-release.sh"):
        (d / name).write_text("# x\n", encoding="utf-8")
    for u in DEPLOY.iterdir():
        if u.suffix in (".service", ".timer") and (with_console or u.name != "spark-console.service"):
            (d / u.name).write_text("# x\n", encoding="utf-8")


def test_switch_到没有管理后台单元的旧发布_停掉并disable(tmp_path):
    script, env, base, log = _fake_host(tmp_path)
    _release_with_units(base, "b" * 12, with_console=False)
    units_dir = tmp_path / "host" / "etc" / "systemd" / "system"
    (units_dir / "spark-console.service").write_text("# 新版本装过\n", encoding="utf-8")
    r = subprocess.run([_bash(), str(script), "switch", "b" * 12, "--after-snapshot", "--apply"], env=env,
                       capture_output=True, text=True, timeout=60, cwd=env["HOME"])
    assert r.returncode == 0, r.stdout + r.stderr
    calls = _calls(log)
    assert "systemctl stop spark-console.service" in calls
    assert "systemctl disable spark-console.service" in calls
    assert not any("enable spark-console" in c or "restart spark-console" in c for c in calls)
    assert not any(c.startswith("install ") and "spark-console.service" in c for c in calls)
    verify = [c for c in calls if c.startswith("systemd-analyze verify")]
    assert verify and "spark-console.service" not in verify[0] and "spark-api.service" in verify[0]
    assert "这个发布里没有 spark-console.service" in r.stdout
    # 单元文件留着，不删
    assert (units_dir / "spark-console.service").exists()


def test_switch_第一次装管理后台单元_不先停(tmp_path):
    script, env, base, log = _fake_host(tmp_path)
    _release_with_units(base, "b" * 12, with_console=True)
    r = subprocess.run([_bash(), str(script), "switch", "b" * 12, "--after-snapshot", "--apply"], env=env,
                       capture_output=True, text=True, timeout=60, cwd=env["HOME"])
    assert r.returncode == 0, r.stdout + r.stderr
    calls = _calls(log)
    # 主机上还没有这个单元：systemctl stop 不认识的单元会报错，所以不调
    assert "systemctl stop spark-console.service" not in calls
    assert "管理后台的单元还没装过" in r.stdout
    assert any(c.startswith("install ") and c.endswith("/systemd/system/spark-console.service") for c in calls)
    verify = [c for c in calls if c.startswith("systemd-analyze verify")]
    assert verify and "spark-console.service" in verify[0]


# ---------------------------------------------------------------- 发邮件那一批：发信单元跟着切换走

def _data_root_ready(tmp_path):
    """数据根目录建好了（有 cloud.json）：switch 会一直走到起服务。"""
    data = tmp_path / "host" / "mnt-spark"
    data.mkdir(parents=True, exist_ok=True)
    (data / "cloud.json").write_text("{}", encoding="utf-8")


def test_switch_到没有发信单元的旧发布_停掉并disable(tmp_path):
    script, env, base, log = _fake_host(tmp_path)
    _release_with_units(base, "b" * 12, with_console=True)
    _data_root_ready(tmp_path)
    d = base / "releases" / ("b" * 12) / "cloud" / "deploy"
    for name in ("spark-mailer.service", "spark-mailer-secrets.service"):
        (d / name).unlink()
    units_dir = tmp_path / "host" / "etc" / "systemd" / "system"
    (units_dir / "spark-mailer.service").write_text("# 新版本装过\n", encoding="utf-8")
    r = subprocess.run([_bash(), str(script), "switch", "b" * 12, "--after-snapshot", "--apply"], env=env,
                       capture_output=True, text=True, timeout=60, cwd=env["HOME"])
    assert r.returncode == 0, r.stdout + r.stderr
    calls = _calls(log)
    assert "systemctl stop spark-mailer.service" in calls and "systemctl disable spark-mailer.service" in calls
    assert not any("restart spark-mailer" in c or "enable spark-mailer" in c for c in calls)
    assert "systemctl restart spark-console.service" in calls
    assert (units_dir / "spark-mailer.service").exists()


def test_switch_第一次装发信单元_不先停_起不来只警告(tmp_path):
    script, env, base, log = _fake_host(tmp_path)
    _release_with_units(base, "b" * 12, with_console=True)
    _data_root_ready(tmp_path)
    bindir = pathlib.Path(env["PATH"].split(":")[0])
    (bindir / "systemctl").write_text(
        '#!/bin/sh\nprintf \'%s\\n\' "$(basename "$0") $*" >> "$FAKE_LOG"\n'
        'if [ "$1" = restart ] && [ "$2" = spark-mailer.service ]; then exit 1; fi\nexit 0\n', encoding="utf-8")
    r = subprocess.run([_bash(), str(script), "switch", "b" * 12, "--after-snapshot", "--apply"], env=env,
                       capture_output=True, text=True, timeout=60, cwd=env["HOME"])
    assert r.returncode == 0, r.stdout + r.stderr
    calls = _calls(log)
    assert "systemctl stop spark-mailer.service" not in calls
    assert "发信进程的单元还没装过" in r.stdout
    assert "systemctl restart spark-mailer.service" in calls
    assert "警告：发信进程没起来" in r.stdout


def test_cloud_setup_alert_filter_is_anchored_and_unit_limited():
    """接口访问日志里出现 SPARK_ALERT 这串字时，对不上日志告警的过滤条件：只认行首，只认 worker、mailer 单元。"""
    text = (DEPLOY / "scripts/gcp/cloud-setup.sh").read_text(encoding="utf-8")
    m = re.search(r"^ALERT_FILTER=(.+)$", text, re.M)
    assert m, "找不到 ALERT_FILTER"
    flt = m.group(1)
    assert '=~ "^SPARK_ALERT kind="' in flt                       # 行首锚定
    assert "jsonPayload._SYSTEMD_UNIT" in flt and "ALERT_UNITS" in flt
    units = re.search(r"^ALERT_UNITS='(.+)'$", text, re.M).group(1)
    assert units == "^spark-(worker|mailer)[.]service$"
    unit_re = re.compile(units)
    for ok in ("spark-worker.service", "spark-mailer.service"):
        assert unit_re.search(ok)
    for bad in ("spark-api.service", "spark-console.service", "spark-workerXservice", "xspark-worker.service",
                "spark-worker.service.evil", "sshd.service"):
        assert not unit_re.search(bad), bad
    # 正文：真告警行（alerts.emit 打的，没有前缀）对得上；接口访问日志里夹着这串字的行对不上
    sys.path.insert(0, str(ROOT))
    from cloud import alerts
    body_re = re.compile(r"^SPARK_ALERT kind=")
    assert body_re.search(alerts.line("budget_pause", "x"))
    forged = '127.0.0.1 "GET /SPARK_ALERT%20kind=budget_pause HTTP/1.1" 404 SPARK_ALERT kind=budget_pause'
    assert not body_re.search(forged)
    assert not body_re.search("[2026-12-05 10:00:00] 订阅 SPARK_ALERT kind=budget_pause")
    # 过滤条件里不再有全文搜索
    assert 'AND "SPARK_ALERT kind="' not in text


# ---------------------------------------------------------------- 首次部署向导 first-deploy.sh（静态核对，不跑它）
# 它会开浏览器、等人输入：测试只读文本，只跑 --help 和 bash -n。

WIZARD = SCRIPTS_DIR / "gcp" / "first-deploy.sh"
WIZARD_MARK = "# STAGES: author this section."


def _wizard_stage_code() -> str:
    """STAGES 标记以下的代码，去掉注释行。"""
    text = _text(WIZARD)
    assert WIZARD_MARK in text
    body = text.split(WIZARD_MARK, 1)[1]
    return "\n".join(ln for ln in body.splitlines() if not ln.strip().startswith("#"))


def test_wizard_exists_executable_bash_syntax():
    assert WIZARD.is_file()
    assert os.stat(WIZARD).st_mode & 0o100
    assert _text(WIZARD).splitlines()[0] == "#!/usr/bin/env bash"
    r = subprocess.run([_bash(), "-n", str(WIZARD)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_wizard_library_unchanged_from_template():
    """STAGES 标记以上的库代码跟模板一样（模板在本机 ~/.claude/skills/wizard/，没有就跳过）。"""
    tpl = pathlib.Path.home() / ".claude" / "skills" / "wizard" / "template.sh"
    if not tpl.is_file():
        pytest.skip("本机没有 wizard 模板")
    mine = _text(WIZARD).split(WIZARD_MARK, 1)[0]
    theirs = _text(tpl).split(WIZARD_MARK, 1)[0]
    assert mine == theirs


def test_wizard_total_stages_matches_stage_count():
    code = _wizard_stage_code()
    total = re.search(r"^TOTAL_STAGES=(\d+)$", code, re.M)
    assert total
    calls = re.findall(r'^stage "[^"]+"$', code, re.M)
    assert int(total.group(1)) == len(calls) == 16
    # 16 个 stage 函数 st01 … st16 都有，也都被主流程调到
    for n in range(1, 17):
        assert re.search(rf"^st{n:02d}\(\) \{{$", code, re.M), n
    assert '"st$(printf \'%02d\' "$n")"' in code


def test_wizard_secrets_only_via_secret_manager_stdin():
    code = _wizard_stage_code()
    # 钥匙只能这样放：printf 管道 + versions add + --data-file=-
    for m in re.finditer(r"--data-file=?(\S*)", code):
        assert m.group(1) == "-", m.group(0)
    adds = re.findall(r"^\s*printf '%s' (\S+) \| gcloud --project=\"\$P\" secrets versions add (\S+) --data-file=- \|\| rc=\$\?$",
                      code, re.M)
    assert len(adds) == 6
    assert {a[1] for a in adds} == {"spark-openrouter-key", "spark-asr-key", "spark-smtp-password"}
    assert "versions access" not in code
    assert "write_env" not in code and "set_secret" not in code and "set_var" not in code
    for bad in ("keys.env", "mailer.env", "SPARK_CLOUD_OPENROUTER_API_KEY", "SPARK_CLOUD_SMTP_PASSWORD",
                "SPARK_CLOUD_ASR_API_KEY", "gh secret"):
        assert bad not in code, bad
    # 钥匙变量不在命令行参数里：只出现在 printf 的参数（内建命令）、read_key/ask_secret 和 unset 里
    for var in ("OPENROUTER_KEY", "SMTP_KEY"):
        for ln in code.splitlines():
            if var not in ln:
                continue
            ok = (ln.strip().startswith(("read_key ", "unset ", "printf '%s' \"$" + var)) or
                  ln.strip().startswith(("OPENROUTER_KEY=", "SMTP_KEY=", "trap ")))
            assert ok, ln


def test_wizard_secret_variables_are_unset_after_use():
    code = _wizard_stage_code()
    lines = code.splitlines()
    for var in ("OPENROUTER_KEY", "SMTP_KEY"):
        reads = [i for i, ln in enumerate(lines) if ln.strip().startswith(f"read_key {var} ")]
        assert reads, var
        for i in reads:
            # 读到以后，同一段里先交给 printf 管道，紧接着 unset
            seg = "\n".join(lines[i:i + 4])
            assert f'printf \'%s\' "${var}" |' in seg and f"unset {var}" in seg, seg
    assert re.search(r"^trap 'unset OPENROUTER_KEY SMTP_KEY' EXIT$", code, re.M)
    # 读钥匙的函数：读完核对不过也 unset
    assert 'unset "$var"' in code
    # 钥匙变量从来不被 echo、say、step、note、warn 打印
    for ln in code.splitlines():
        if re.search(r"\$\{?(OPENROUTER_KEY|SMTP_KEY)\b", ln):
            assert not re.match(r"\s*(echo|say|step|note|warn|printf '%s\\n'|fail_stage)\b", ln), ln


def test_wizard_has_no_delete_commands():
    code = _wizard_stage_code()
    for verb in ("instances delete", "disks delete", "firewall-rules delete", "addresses delete", "secrets delete",
                 "versions destroy", "versions disable", "resource-policies delete", "snapshots delete",
                 "service-accounts delete", "channels delete", "policies delete", "uptime delete", "detach-disk",
                 "remove-iam-policy-binding", "rm -rf", "rm -r "):
        assert verb not in code, verb
    for ln in code.splitlines():
        if "gcloud" in ln:
            assert not re.search(r"\b(delete|destroy|disable|remove\S*)\b", ln), ln


def test_wizard_does_not_source_config_or_eval():
    code = _wizard_stage_code()
    for ln in code.splitlines():
        s = ln.strip()
        assert not re.match(r"(source|\.)\s", s), ln
        assert not re.search(r"\beval\b", s), ln
    # 配置文件按行读：用 cfg_read / cfg_write，不 sed -i 原文件
    assert "cfg_read()" in code and "cfg_write()" in code
    assert "sed -i" not in code


def test_wizard_config_and_state_stay_outside_repo():
    code = _wizard_stage_code()
    assert 'STATE_FILE="$CONFIG.wizard.state"' in code
    assert 'CONFIG="${SPARK_DEPLOY_CONFIG:-$HOME/.config/spark-cloud/spark-cloud.env}"' in code
    assert "ENV_FILE=/dev/null" in code          # 不让 ask_secret 去读当前目录里的 .env
    assert "--is-inside-work-tree" in code       # 配置文件在 git 仓库里就停
    # 状态文件只存这几个键，没有钥匙
    keys = set(re.findall(r"\bstate_set ([A-Z0-9_]+)\b", code))
    assert keys <= {"REF", "DONE", "SKIPPED", "IP", "PYTHON_SHA256", "MODEL", "ADMIN_EMAIL", "TARGET"}, keys


def test_wizard_every_gcloud_call_names_the_project():
    for ln in _wizard_stage_code().splitlines():
        if re.search(r"\bgcloud\s+(compute|services|iam|projects|secrets|monitoring|config)\b", ln):
            pytest.fail(f"gcloud 没带 --project：{ln}")
        for m in re.finditer(r"\bgcloud\s+--project=(\S+)", ln):
            assert m.group(1).strip("\"'").startswith("$P"), ln
    assert "gcloud config set" not in _text(WIZARD)


def test_wizard_apply_always_after_confirm():
    code = _wizard_stage_code()
    lines = code.splitlines()
    for i, ln in enumerate(lines):
        if "status.sh" in ln:
            continue    # status.sh 是只读的，--apply 只是让它真的去查
        if re.search(r"--apply\b", ln) and re.match(r"\s*call", ln):
            window = "\n".join(lines[max(0, i - 6):i])
            assert re.search(r"confirm \"", window), f"--apply 前面没有 confirm：{ln}"
    # 退出码 3 当作警告，不当成失败
    assert '[ "$rc" -eq 3 ]' in code


def test_wizard_release_uses_fixed_ref_and_resume():
    code = _wizard_stage_code()
    assert 'DEFAULT_REF="cloud-v0.1.1"' in code
    assert code.count('"$GCP_DIR/release.sh" "${SUB_CFG[@]}" --apply "$REF"') >= 3   # 第 8、10、12 步
    assert "--from" in code and "--ref" in code
    # 首次安装的参数从 gcp.sh 读，不在向导里再写一遍
    assert "gcp_const DATA_DEV DATA_DEVICE" in code and "gcp_const GCE_DNS_IP GCE_DNS" in code
    assert "/dev/disk/by-id" not in code and "169.254" not in code


def test_wizard_no_real_domains_project_ids_or_emails():
    text = _text(WIZARD)
    email = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
    assert not email.findall(text)
    assert PROJECT not in text and DOMAIN not in text
    for m in re.finditer(r"--project[= ]([^\s\;)]+)", text):
        assert m.group(1).strip("\"'").startswith("$"), m.group(0)
    # 真实域名的核对由 test_cloud_deploy_files.py::test_no_real_domains 做（扫 cloud/deploy/ 下所有文件）
    from tests.test_cloud_deploy_files import HOSTNAME, TLDS, _allowed_domain
    bad = [m.group(1) for m in HOSTNAME.finditer(text)
           if m.group(2).lower() in TLDS and not _allowed_domain(m.group(1))]
    assert not bad, bad


def test_wizard_ssh_commands_quote_only_checked_values():
    """拼进主机命令的值都先核对过格式（邮箱、域名、模型名、发件人名字、SHA-256），不含引号。"""
    code = _wizard_stage_code()
    for name in ("RE_DOMAIN", "RE_EMAIL", "RE_MODEL", "RE_FROM_NAME", "RE_SHA256", "RE_KEY"):
        m = re.search(rf"^{name}='(.+)'$", code, re.M)
        assert m, name
        assert "'" not in m.group(1) and '"' not in m.group(1) and "\\" not in m.group(1).replace("\\.", ""), name
    # 主机上的管理命令一律用 spark 用户、数据根目录 /mnt/spark，在 / 下跑
    assert 'ADMIN_CMD="cd / && sudo -u spark /opt/spark/app/venv/bin/python /opt/spark/app/bin/spark-cloud admin --data-root /mnt/spark"' in code
    assert "--max-items 5" in code and "--asr" not in code
    # 第 13 步的密码在主机的 tty 上输入：用 -t，向导不经手
    assert 'host_ssh_tty "$ADMIN_CMD account add' in code and "--role admin" in code
    # 第 15 步 mailer.conf 里没有密码
    mailer = re.search(r"remote=\"printf .+mailer\.conf\"$", code, re.M)
    assert mailer and "PASSWORD" not in mailer.group(0)


def test_wizard_help_runs_without_side_effects(tmp_path):
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    r = subprocess.run([_bash(), str(WIZARD), "--help"], capture_output=True, text=True, env=env, cwd=ROOT, timeout=30)
    assert r.returncode == 0, r.stderr
    assert "--from" in r.stdout and "--ref" in r.stdout
    assert not (tmp_path / ".config").exists()
    r = subprocess.run([_bash(), str(WIZARD), "--from", "99"], capture_output=True, text=True, env=env, cwd=ROOT,
                       timeout=30)
    assert r.returncode == 1
    assert not (tmp_path / ".config").exists()


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="没有 shellcheck")
def test_wizard_shellcheck():
    # SC2154/SC2034：变量在函数里赋值、在别的函数里用；库代码里有些变量只在库里用
    r = subprocess.run(["shellcheck", "-s", "bash", "-S", "warning", "-e", "SC2154,SC2034,SC2119,SC2120", str(WIZARD)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


def test_wizard_release_command_check_matches_release_output(tmp_path):
    """第 8 步核对 release.sh 打印的首次安装命令：取到的那一行就是向导自己拼的前缀（scp 那行不能混进来）。"""
    repo, _, _ = _mini_repo(tmp_path)
    env, _, state = _real_tools_env(tmp_path)
    env["SPARK_RELEASE_DIR"] = str(tmp_path / "rel")
    state.write_text(json.dumps({"host": {"ready": False}}))
    r = _release(tmp_path, repo, env, "--apply", "HEAD")
    assert r.returncode == 0, r.stderr
    code = _wizard_stage_code()
    m = re.search(r"grep (-F '[^']+') \"\$RELEASE_OUT\" \| head -n 1 \| sed '([^']+)'", code)
    assert m, "找不到第 8 步取命令的那行"
    pattern = m.group(1)[4:-1]
    lines = [ln for ln in r.stdout.splitlines() if pattern in ln]
    assert len(lines) == 1, lines
    printed = re.sub(r" --python-sha256.*$", "", lines[0].lstrip())
    consts = _text(GCP_LIB)
    dev = re.search(r'^DATA_DEVICE="(.*?)"', consts, re.M).group(1)
    dns = re.search(r'^GCE_DNS="(.*?)"', consts, re.M).group(1)
    assert printed == f"sudo bash ~/spark-deploy/host-install.sh --domain {DOMAIN} --data-device {dev} --upstream-dns {dns}"


def _wizard_harness(tmp_path, body, *, config=None, env_extra=None):
    """加载向导的步骤函数，用假服务验证行为，不执行主流程。"""
    script = tmp_path / "wizard-harness.sh"
    prefix = _text(WIZARD).split("# ── 主流程", 1)[0]
    script.write_text(prefix + '\n}\nrun_wizard "$@"\n' + body, encoding="utf-8")
    env = dict(os.environ, HOME=str(tmp_path), SPARK_NO_BROWSER="1")
    env.update(env_extra or {})
    args = [_bash(), str(script)]
    if config:
        args += ["--config", str(config)]
    return subprocess.run(args, input="", capture_output=True, text=True, env=env, cwd=ROOT, timeout=15)


def _wizard_config(tmp_path, name="deploy.env"):
    config = tmp_path / name
    config.write_text(
        f"SPARK_PROJECT={PROJECT}\nSPARK_REGION=europe-west2\nSPARK_ZONE=europe-west2-a\n"
        f"SPARK_DOMAIN={DOMAIN}\nSPARK_ALERT_EMAIL={EMAIL}\n", encoding="utf-8")
    return config


def test_wizard_resume_state_isolated_by_config(tmp_path):
    first = _wizard_config(tmp_path, "first.env")
    second = _wizard_config(tmp_path, "second.env")
    r = _wizard_harness(tmp_path, 'state_set DONE 8\n', config=first)
    assert r.returncode == 0, r.stderr
    r = _wizard_harness(tmp_path, 'test -z "$(state_get DONE)"\n', config=second)
    assert r.returncode == 0, r.stderr
    state = pathlib.Path(str(first) + ".wizard.state")
    assert state.stat().st_mode & 0o777 == 0o600


def test_wizard_resume_rejects_changed_project_before_remote_call(tmp_path):
    config = _wizard_config(tmp_path)
    r = _wizard_harness(tmp_path, 'load_cfg\n', config=config)
    assert r.returncode == 0, r.stderr
    config.write_text(config.read_text().replace(PROJECT, "other-project-4821"))
    r = _wizard_harness(tmp_path, 'load_cfg\nprintf UNREACHABLE\n', config=config)
    assert r.returncode == 1
    assert "项目、可用区或域名已改变" in r.stdout
    assert "UNREACHABLE" not in r.stdout


def test_wizard_rejects_state_symlink_without_overwriting_target(tmp_path):
    config = _wizard_config(tmp_path)
    target = tmp_path / "preserve.txt"
    target.write_text("keep")
    pathlib.Path(str(config) + ".wizard.state").symlink_to(target)
    r = _wizard_harness(tmp_path, 'state_set DONE 8\n', config=config)
    assert r.returncode == 1
    assert target.read_text() == "keep"


@pytest.mark.parametrize("account,accepted", [
    ("ops@example.test  admin active", True),
    ("ops@example.test  user active", False),
    ("ops@example.test  admin disabled", False),
    ("prefixops@example.test  admin active", False),
])
def test_wizard_admin_requires_exact_active_admin(tmp_path, account, accepted):
    config = _wizard_config(tmp_path)
    # prefix 匹配不应跳过创建；假 ssh 明确拒绝创建，以免误报成功。
    body = '''
ask_val() { printf -v "$1" '%s' 'ops@example.test'; }
host_ssh() { printf '%s\\n' "$FAKE_ACCOUNT"; }
host_ssh_tty() { return 23; }
pause() { :; }
CUR_STAGE=13
st13
'''
    r = _wizard_harness(tmp_path, body, config=config, env_extra={"FAKE_ACCOUNT": account})
    assert (r.returncode == 0) is accepted, r.stdout + r.stderr


def test_wizard_query_failure_cannot_create_secret(tmp_path):
    body = '''
gcloud() { return 17; }
if secret_has_value spark-openrouter-key; then :; else printf WOULD_CREATE; fi
'''
    r = _wizard_harness(tmp_path, body)
    assert r.returncode == 1
    assert "WOULD_CREATE" not in r.stdout


def test_wizard_secret_not_inherited_by_child_process(tmp_path):
    body = '''
read_key OPENROUTER_KEY "test" <<< "$FAKE_SECRET"
/usr/bin/env | /usr/bin/grep '^OPENROUTER_KEY=' && exit 44
unset OPENROUTER_KEY
'''
    # 仅合成字符串；检查继承来的 export 属性被移除。
    r = _wizard_harness(tmp_path, body, env_extra={
        "OPENROUTER_KEY": "synthetic-inherited-value", "FAKE_SECRET": "synthetic-test-value"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "synthetic-test-value" not in r.stdout + r.stderr


def test_wizard_backtrack_failure_resumes_failed_step(tmp_path):
    config = _wizard_config(tmp_path)
    state = pathlib.Path(str(config) + ".wizard.state")
    state.write_text("DONE=12\n")
    text = _text(WIZARD)
    before, after = text.split("# ── 主流程", 1)
    injected = '''
banner() { :; }
finish() { :; }
confirm() { return 0; }
verify_deploy_version() { :; }  # 这里只测试进度回退，版本一致性另有回归。
st08() { mark_done uploaded; }
st09() { fail_stage synthetic_failure; }
'''
    script = tmp_path / "resume.sh"
    script.write_text(before + injected + "\n# ── 主流程" + after)
    env = dict(os.environ, HOME=str(tmp_path), SPARK_NO_BROWSER="1")
    r = subprocess.run([_bash(), str(script), "--config", str(config), "--from", "8"],
                       capture_output=True, text=True, cwd=ROOT, env=env, timeout=15)
    assert r.returncode == 1
    assert "DONE=8\n" in state.read_text()
    # 默认续跑必须进入失败的第9步，而不是原先记录的第13步。
    script.write_text(before + injected + "\n# ── 主流程" + after)
    r = subprocess.run([_bash(), str(script), "--config", str(config)],
                       capture_output=True, text=True, cwd=ROOT, env=env, timeout=15)
    assert r.returncode == 1
    assert "第 9 步" in r.stdout and "synthetic_failure" in r.stdout


def test_wizard_new_version_cannot_resume_mid_deployment(tmp_path):
    env = dict(os.environ, HOME=str(tmp_path), SPARK_NO_BROWSER="1")
    r = subprocess.run([_bash(), str(WIZARD), "--from", "8", "--ref", "HEAD"],
                       capture_output=True, text=True, cwd=ROOT, env=env, timeout=15)
    assert r.returncode == 1
    assert "指定 --ref 时请从第 1 步开始" in r.stdout


def test_wizard_interrupted_ref_change_keeps_previous_pin_and_progress(tmp_path):
    config = _wizard_config(tmp_path)
    state = pathlib.Path(str(config) + '.wizard.state')
    pinned = 'a' * 40
    state.write_text(f'DONE=8\nREF={pinned}\n')
    prefix = _text(WIZARD).split('# ── 主流程', 1)[0]
    script = tmp_path / 'interrupted.sh'
    script.write_text(prefix + '\n}\nrun_wizard "$@"\nexit 130\n')
    env = dict(os.environ, HOME=str(tmp_path), SPARK_NO_BROWSER='1')
    result = subprocess.run([_bash(), str(script), '--config', str(config), '--ref', 'HEAD'],
                            env=env, cwd=ROOT, capture_output=True, text=True, timeout=15)
    assert result.returncode == 130
    assert state.read_text() == f'DONE=8\nREF={pinned}\n'


@pytest.mark.parametrize('stage', [7, 13])
def test_wizard_declined_first_secret_or_admin_creation_writes_nothing(tmp_path, stage):
    config = _wizard_config(tmp_path)
    marker = tmp_path / 'changed'
    body = '''
confirm() { return 1; }
pause() { :; }
open_url() { :; }
secret_has_value() { return 1; }
read_key() { printf -v "$1" '%s' synthetic-key; }
gcloud() { printf changed >> "$CHANGE_LOG"; }
ask_val() { printf -v "$1" '%s' ops@example.test; }
host_ssh() { :; }
host_ssh_tty() { printf changed >> "$CHANGE_LOG"; }
CUR_STAGE="$TEST_STAGE"
"st$(printf '%02d' "$TEST_STAGE")"
'''
    result = _wizard_harness(tmp_path, body, config=config,
                             env_extra={'CHANGE_LOG': str(marker), 'TEST_STAGE': str(stage)})
    assert result.returncode == 1
    assert not marker.exists()


@pytest.mark.parametrize('mismatch', [False, True])
def test_wizard_refuses_changed_deployment_scripts(tmp_path, mismatch):
    repo = tmp_path / 'version-repo'
    path = repo / 'cloud' / 'deploy' / 'README.md'
    path.parent.mkdir(parents=True)
    path.write_text('pinned scripts\n')
    for args in [['init', '-q'], ['add', '.'], ['-c', 'core.hooksPath=/dev/null', '-c', 'user.name=Test', '-c',
                 'user.email=test@example.invalid', 'commit', '-qm', 'fixture']]:
        subprocess.run(['git', *args], cwd=repo, check=True, capture_output=True)
    pinned = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
    if mismatch:
        path.write_text('other deployment version\n')
    result = _wizard_harness(tmp_path, 'cd "$VERSION_REPO"\nREF="$VERSION_REF"\nverify_deploy_version\nprintf VERIFIED\n',
                             env_extra={'VERSION_REPO': str(repo), 'VERSION_REF': pinned})
    assert (result.returncode == 0) is not mismatch
    assert ('VERIFIED' in result.stdout) is not mismatch
    if mismatch:
        assert '本地 cloud/deploy 与固定版本不一致' in result.stdout


def test_wizard_declined_asr_placeholder_preserves_existing_router_key(tmp_path):
    config = _wizard_config(tmp_path)
    marker = tmp_path / 'changed'
    body = '''
confirm() { return 1; }
pause() { :; }
open_url() { :; }
secret_has_value() { [ "$1" = spark-openrouter-key ]; }
gcloud() { printf changed >> "$CHANGE_LOG"; }
CUR_STAGE=7
st07
'''
    result = _wizard_harness(tmp_path, body, config=config, env_extra={'CHANGE_LOG': str(marker)})
    assert result.returncode == 1
    assert not marker.exists()
    assert '你选了不写入占位值' in result.stdout
