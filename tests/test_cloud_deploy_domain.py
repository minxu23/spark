"""域名可以改、一个项目能放多套部署（站点设置 site.env、部署名 SPARK_NAME）。

- 部署名：gcp.sh 的资源名都由 SPARK_NAME 推出；SPARK_NAME=spark 时跟以前逐字一样；fetch-secrets、向导、gcp.sh
  三处拼名字的规则一致。
- 站点设置：spark-release switch 从旧配置生成 site.env（可重复、两边不一致就停）；set-domain 改主域名和旧域名。
- 换域名脚本 change-domain.sh：预览、--apply、失败停下。
- 防止再写死：cloud/ 下没有写死的域名；gcp.sh 以外没有写死的资源名。
- 向导：版本比向导旧时停在第 1 步；TARGET 只在云资源建好以后才写；临时文件退出时删。
不连网、不调真的 gcloud、不碰真的 /etc。
"""

import io
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import tokenize

import pytest

from tests.test_cloud_deploy_files import ALLOWED_DOMAIN_SUFFIXES, HOSTNAME, TLDS
from tests.test_cloud_deploy_scripts import (
    COMMON, DEPLOY, DOMAIN, EMAIL, FAKE_LOGGER, GCP_LIB, PROJECT, README_FILE, ROOT, SCRIPTS_DIR, WIZARD, _bash,
    _calls, _config, _fake_env, _fake_host, _gcloud_calls, _make_snapshot, _real_tools_env, _run, _snap, _text,
    _wizard_config, _wizard_harness, _wizard_run, fake_open, _release_with_units, _data_root_ready, _git,
)

FETCH = DEPLOY / "fetch-secrets"
GCP_DIR = SCRIPTS_DIR / "gcp"

# SPARK_NAME=spark 时，推出来的名字必须跟这些以前写死的逐字相同
OLD_VARS = {
    "SA_NAME": "spark-vm", "IP_NAME": "spark-ip", "VM_NAME": "spark-server", "NET_TAG": "spark-server",
    "DATA_DISK": "spark-data", "OPENROUTER_SECRET": "spark-openrouter-key", "ASR_SECRET": "spark-asr-key",
    "SMTP_SECRET": "spark-smtp-password", "SECRET_NAMES": "spark-openrouter-key spark-asr-key",
    "DATA_DEVICE": "/dev/disk/by-id/google-spark-data", "DATA_DEVICE_NAME": "spark-data",
}
OLD_SUFFIXED = {
    "allow-https": "spark-allow-https", "allow-iap-ssh": "spark-allow-iap-ssh",
    "deny-other-ingress": "spark-deny-other-ingress", "data-daily": "spark-data-daily",
    "boot-weekly": "spark-boot-weekly", "health": "spark-health", "alert-email": "spark-alert-email",
    "health-failing": "spark-health-failing", "alert-lines": "spark-alert-lines",
    "worker-heartbeat": "spark-worker-heartbeat", "worker-heartbeat-missing": "spark-worker-heartbeat-missing",
    "data-before-0123456789ab": "spark-data-before-0123456789ab",
}
NAMES = ["spark", "prod-two", "abc", "a1-b2-c3", "x" * 27]


def _derive(name):
    """用 gcp.sh 推出一套名字：{变量名: 值}，加上 rname 的结果。"""
    suffixed = " ".join(OLD_SUFFIXED)
    code = (f'SPARK_NAME={name}; . "{COMMON}"; . "{GCP_LIB}"; gcp_names; '
            + "".join(f'echo "{v}=${{{v}}}"; ' for v in OLD_VARS)
            + f'for s in {suffixed}; do echo "rname:$s=$(rname "$s")"; done')
    r = subprocess.run([_bash(), "-c", code], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return dict(ln.split("=", 1) for ln in r.stdout.splitlines())


def test_default_spark_name_derives_the_old_names_verbatim():
    got = _derive("spark")
    for var, want in OLD_VARS.items():
        assert got[var] == want, var
    for suffix, want in OLD_SUFFIXED.items():
        assert got[f"rname:{suffix}"] == want, suffix
    # 不给 SPARK_NAME：同样是 spark
    r = subprocess.run([_bash(), "-c", f'unset SPARK_NAME; . "{COMMON}"; . "{GCP_LIB}"; echo "$VM_NAME $SPARK_NAME"'],
                       capture_output=True, text=True)
    assert r.stdout.strip() == "spark-server spark"


@pytest.mark.parametrize("name", NAMES[1:])
def test_other_names_replace_only_the_prefix(name):
    got = _derive(name)
    for var, old in OLD_VARS.items():
        if var in ("DATA_DEVICE", "DATA_DEVICE_NAME"):
            assert got[var] == old, var                 # 设备名固定：主机侧 /dev/disk/by-id/google-spark-data 不变
        else:
            assert got[var] == old.replace("spark-", f"{name}-"), var
    for suffix, old in OLD_SUFFIXED.items():
        assert got[f"rname:{suffix}"] == name + old[len("spark"):], suffix


@pytest.mark.parametrize("name,ok", [("spark", True), ("abc", True), ("x" * 27, True), ("ab", False), ("x" * 28, False),
                                     ("Abc", False), ("1abc", False), ("abc-", False), ("a_b", False), ("a.b", False)])
def test_spark_name_rule_and_length_limit(tmp_path, name, ok):
    env, _, _, _ = _fake_env(tmp_path)
    r = _run("gcp/status.sh", ["--config", str(_config(tmp_path, SPARK_NAME=name))], env)
    assert (r.returncode == 0) == ok, r.stdout + r.stderr
    if not ok:
        assert "SPARK_NAME" in r.stderr


def test_longest_derived_names_fit_gcp_limits():
    got = _derive("x" * 27)
    assert len(got["SA_NAME"]) == 30                      # 服务账号 id 最长 30：这就是部署名上限 27 的来源
    for var in ("IP_NAME", "VM_NAME", "DATA_DISK", "OPENROUTER_SECRET", "ASR_SECRET", "SMTP_SECRET"):
        assert len(got[var]) <= 63, var
    for suffix in OLD_SUFFIXED:
        assert len(got[f"rname:{suffix}"]) <= 63, suffix   # 资源名上限 63（快照、防火墙规则、日志指标…）
    assert len(_derive("abc")["SA_NAME"]) == 6              # 最短 3 个字符：服务账号 id 至少 6


def _setup_mutations(tmp_path, **config):
    env, log, state = _real_tools_env(tmp_path)
    r = _run("gcp/cloud-setup.sh", ["--config", str(_config(tmp_path, **config)), "--apply", "--monitoring"], env)
    assert r.returncode == 0, r.stdout + r.stderr
    muts = []
    for c in _gcloud_calls(log):
        if "list" in c or "describe" in c or "get-iam-policy" in c or "list-configs" in c:
            continue
        muts.append([a for a in c if not a.startswith("--policy-from-file")])
    return muts, json.loads(state.read_text()), r


def test_cloud_setup_with_other_name_creates_only_prefixed_names_and_is_idempotent(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    default_muts, _, _ = _setup_mutations(tmp_path / "a")
    muts, st, r = _setup_mutations(tmp_path / "b", SPARK_NAME="prod-two")
    # 只把 spark- 前缀换成部署名：两套的创建命令逐条一样（设备名 spark-data 固定，两边都是它）
    flat = json.dumps(muts)
    assert flat.replace("prod-two-", "spark-") == json.dumps(default_muts)
    # 云上的资源名全带部署名；只有设备名 spark-data 是固定的
    # （spark-worker 是日志过滤条件里的 systemd 单元名 spark-worker.service，不是云资源）
    names = set(re.findall(r"(?<![A-Za-z0-9_])spark-[a-z0-9-]+(?!\.service)", flat.replace("spark-worker.service", "")))
    assert names <= {"spark-data"}, names
    assert "device-name=spark-data" in flat
    assert set(st["fw"]) == {"prod-two-allow-https", "prod-two-allow-iap-ssh", "prod-two-deny-other-ingress"}
    assert set(st["secrets"]) == {"prod-two-openrouter-key", "prod-two-asr-key", "prod-two-smtp-password"}
    assert set(st["instances"]) == {"prod-two-server"} and st["instances"]["prod-two-server"][1] == "spark-data"
    assert "prod-two-data" in st["disks"]
    assert set(st["policies"]) == {"prod-two-data-daily", "prod-two-boot-weekly"}
    assert st["uptime"] == ["prod-two-health"] and st["channels"] == ["prod-two-alert-email"]
    assert st["metrics"] == ["prod-two-worker-heartbeat"]
    assert sorted(a["displayName"] for a in st["alerts"]) == [
        "prod-two-alert-lines", "prod-two-health-failing", "prod-two-worker-heartbeat-missing"]
    assert any(f"prod-two-vm@{PROJECT}.iam.gserviceaccount.com" in json.dumps(b) for b in st["bindings"])
    assert "prod-two-worker-heartbeat" in json.dumps(st["alerts"])
    # 第二遍：只查询
    env, log, state = _real_tools_env(tmp_path / "b")
    log.write_text("")
    r2 = _run("gcp/cloud-setup.sh", ["--config", str(_config(tmp_path / "b", SPARK_NAME="prod-two")), "--apply",
                                     "--monitoring"], env)
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert [c for c in _gcloud_calls(log) if any(w in c for w in ("create", "enable", "add-iam-policy-binding",
                                                                   "attach-disk", "add-resource-policies"))] == []


def test_other_scripts_use_the_derived_names(tmp_path):
    env, log, _, _ = _fake_env(tmp_path)
    cfg = str(_config(tmp_path, SPARK_NAME="prod-two"))
    r = _run("gcp/status.sh", ["--config", cfg], env)
    assert r.returncode == 0, r.stderr
    assert "prod-two-server" in r.stdout and "prod-two-ip" in r.stdout and "prod-two-openrouter-key" in r.stdout
    assert not re.search(r"(?<![A-Za-z0-9_])spark-(server|ip|openrouter-key|asr-key)", r.stdout)
    for script, args in (("gcp/rollback.sh", []), ("gcp/console-tunnel.sh", [])):
        r = _run(script, ["--config", cfg, *args], env)
        assert r.returncode == 0, r.stderr
        assert "prod-two-server" in r.stdout and not re.search(r"(?<![A-Za-z0-9_])spark-server", r.stdout)


def test_release_snapshot_name_and_install_command_use_the_name(tmp_path):
    from tests.test_cloud_deploy_scripts import _mini_repo
    repo, old, sha = _mini_repo(tmp_path)
    env, log, state = _real_tools_env(tmp_path)
    env["SPARK_RELEASE_DIR"] = str(tmp_path / "rel")
    state.write_text(json.dumps({"host": {"ready": True, "installed": True, "current": old[:12]}}))
    cfg = _config(tmp_path, SPARK_NAME="prod-two")
    r = _run("release.sh", ["--config", str(cfg), "--apply", "HEAD"], env, timeout=180,
             scripts_dir=repo / "cloud" / "deploy" / "scripts" / "gcp")
    assert r.returncode == 0, r.stdout + r.stderr
    snaps = [next(a for a in c if a.startswith("--snapshot-names=")) for c in _gcloud_calls(log)
             if c[:3] == ["compute", "disks", "snapshot"]]
    assert snaps == [f"--snapshot-names=prod-two-data-before-{sha[:12]}"]
    snap_call = [c for c in _gcloud_calls(log) if c[:3] == ["compute", "disks", "snapshot"]][0]
    assert "prod-two-data" in snap_call
    ssh = [c for c in _gcloud_calls(log) if c[:2] == ["compute", "ssh"]]
    assert all("prod-two-server" in c for c in ssh)
    got = subprocess.run([_bash(), "-c", f'. "{COMMON}"; . "{GCP_LIB}"; host_install_cmd d.example.test prod-two abc'],
                         capture_output=True, text=True).stdout
    assert "--deploy-name prod-two" in got and "--domain d.example.test" in got


# ---------------------------------------------------------------- fetch-secrets、gcp.sh、向导：同一条拼名规则

FAKE_GCLOUD_SECRET = '#!/bin/sh\nprintf "%s\\n" "$*" >> "$FAKE_LOG"\nprintf "valueABC"\n'


def _fetch_secret_names(tmp_path, site_env_text, mailer=False):
    out_dir = tmp_path / "run"
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "gcloud.log"
    g = bindir / "gcloud"
    g.write_text(FAKE_GCLOUD_SECRET, encoding="utf-8")
    g.chmod(0o755)
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path), "FAKE_LOG": str(log),
           "SPARK_SECRETS_DIR": str(out_dir), "SPARK_KEYS_FILE": str(tmp_path / "none.env"),
           "SPARK_MAILER_KEYS_FILE": str(tmp_path / "none-mailer.env"), "LANG": "C.UTF-8"}
    if site_env_text is not None:
        site = tmp_path / "site.env"
        site.write_text(site_env_text, encoding="utf-8")
        env["SPARK_SITE_ENV"] = str(site)
    else:
        env["SPARK_SITE_ENV"] = str(tmp_path / "no-such-site.env")
    r = subprocess.run([_bash(), str(FETCH), *(["--mailer"] if mailer else [])], env=env, capture_output=True, text=True)
    names = [m.group(1) for ln in (log.read_text().splitlines() if log.exists() else [])
             for m in [re.search(r"--secret=(\S+)", ln)] if m]
    return r, names


@pytest.mark.parametrize("name", NAMES)
def test_fetch_secrets_and_gcp_lib_derive_the_same_secret_names(tmp_path, name):
    got = _derive(name)
    (tmp_path / "w").mkdir()
    (tmp_path / "m").mkdir()
    r, names = _fetch_secret_names(tmp_path / "w", f"SPARK_CLOUD_DOMAIN=a.example.test\nSPARK_DEPLOY_NAME={name}\n")
    assert r.returncode == 0, r.stderr
    assert names == [got["OPENROUTER_SECRET"], got["ASR_SECRET"]]
    r, names = _fetch_secret_names(tmp_path / "m", f"SPARK_DEPLOY_NAME={name}\n", mailer=True)
    assert r.returncode == 0, r.stderr
    assert names == [got["SMTP_SECRET"]]


def test_fetch_secrets_without_site_env_uses_spark(tmp_path):
    r, names = _fetch_secret_names(tmp_path, None)
    assert r.returncode == 0, r.stderr
    assert names == ["spark-openrouter-key", "spark-asr-key"]
    (tmp_path / "x").mkdir()
    r, names = _fetch_secret_names(tmp_path / "x", "SPARK_CLOUD_DOMAIN=a.example.test\n")        # 有文件但没有这一行
    assert names == ["spark-openrouter-key", "spark-asr-key"]


@pytest.mark.parametrize("bad", ["Prod", "ab", "x" * 28, "a b", "a;b", "$(x)", "a-", ""])
def test_fetch_secrets_rejects_bad_deploy_name(tmp_path, bad):
    r, names = _fetch_secret_names(tmp_path, f"SPARK_DEPLOY_NAME={bad}\n")
    assert r.returncode == 1 and "SPARK_DEPLOY_NAME" in r.stderr
    assert not names                                              # 没调 gcloud
    assert not (tmp_path / "run" / "secrets.env").exists()


@pytest.mark.parametrize("name", NAMES)
def test_wizard_derives_the_same_names_as_gcp_lib(tmp_path, name):
    config = _wizard_config(tmp_path)
    config.write_text(config.read_text() + f"SPARK_NAME={name}\n")
    body = ('load_consts\nprintf "%s|%s|%s|%s|%s\\n" "$VM" "$IPNAME" "$OPENROUTER_SECRET" "$ASR_SECRET" "$SMTP_SECRET"\n')
    r = _wizard_harness(tmp_path, body, config=config)
    assert r.returncode == 0, r.stdout + r.stderr
    got = _derive(name)
    assert r.stdout.strip() == "|".join([got["VM_NAME"], got["IP_NAME"], got["OPENROUTER_SECRET"], got["ASR_SECRET"],
                                         got["SMTP_SECRET"]])


# ---------------------------------------------------------------- 防止再写死（B4）

# 代码里的属性名、点号链，不是域名
NOT_DOMAINS = {
    "tracking.run": "cloud/processing：模块属性", "core.layout.is": "cloud/admin/init.py：模块属性",
    "layout.is": "模块属性", "config.SITE": "cloud/admin/site.py 里的 config.SITE_ENV（文字里的常量名）",
    "store.STORE": "模块属性", "c.is": "cloud/accounts/follows.py：变量属性", "Worker.run": "类的方法",
    "guard.host": "cloud/console：模块属性", "s.is": "模板里的变量属性",
}
# 示例域名：保留给文档的域名（RFC 2606、RFC 6761），不是真的
EXAMPLE_HOSTS = re.compile(r"(^|\.)example\.(com|org)$")


def _cloud_files():
    out = []
    for root, dirs, files in os.walk(ROOT / "cloud"):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for f in files:
            p = pathlib.Path(root) / f
            if f == "README.md" or f.endswith((".pyc", ".woff2", ".png", ".ico")):      # README 由 test_cloud_deploy_files 的 test_no_real_domains 核对
                continue
            out.append(p)
    return out


def _scannable_text(p: pathlib.Path):
    try:
        text = p.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None
    if p.suffix == ".py":       # 代码里只看字符串和注释：点号链（x.is、a.run）不是域名
        parts = [t.string for t in tokenize.generate_tokens(io.StringIO(text).readline)
                 if t.type in (tokenize.STRING, tokenize.COMMENT)]
        return "\n".join(parts)
    return text


def test_cloud_has_no_hardcoded_domains():
    """cloud/ 下（不含 README、样例文件、测试）没有写死的域名：域名只在站点设置 site.env 和配置文件里。"""
    bad = {}
    allowed = ALLOWED_DOMAIN_SUFFIXES
    for p in _cloud_files():
        text = _scannable_text(p)
        if text is None:
            continue
        for m in HOSTNAME.finditer(text):
            host, tld = m.group(1), m.group(2).lower()
            if tld not in TLDS or host in NOT_DOMAINS or EXAMPLE_HOSTS.search(host.lower()):
                continue
            if any(host.lower() == s or host.lower().endswith("." + s) for s in allowed):
                continue
            bad.setdefault(str(p.relative_to(ROOT)), set()).add(host)
    assert not bad, f"cloud/ 里有写死的域名：{ {k: sorted(v) for k, v in bad.items()} }"


# 资源名的后缀（gcp.sh 的 rname 用）。gcp.sh 以外不许出现 spark-<后缀>
RESOURCE_SUFFIX = ("ip|server|vm|data|health|alert-email|alert-lines|worker-heartbeat|allow-https|allow-iap-ssh|"
                   "deny-other-ingress|data-daily|boot-weekly|openrouter-key|asr-key|smtp-password|data-before")
RESOURCE_NAME = re.compile(rf"(?<![A-Za-z0-9_])spark-({RESOURCE_SUFFIX})(?![A-Za-z0-9_])")
# 确实要写死的：(文件, 出现的串) → 理由
FIXED_NAMES = {
    ("cloud/deploy/scripts/host-install.sh", "spark-data"):
        "主机侧的数据盘设备名 /dev/disk/by-id/google-spark-data：挂盘时固定写 spark-data，不跟部署名走（一台主机一套部署）",
}


def test_no_hardcoded_resource_names_outside_gcp_lib():
    bad = []
    lib = GCP_DIR / "gcp.sh"
    for p in _cloud_files():
        if p == lib or p.suffix in (".html", ".js", ".css", ".svg"):
            continue
        text = _scannable_text(p)
        if text is None:
            continue
        rel = str(p.relative_to(ROOT))
        for m in RESOURCE_NAME.finditer(text):
            if (rel, m.group(0)) in FIXED_NAMES:
                continue
            bad.append(f"{rel}：{m.group(0)}")
    assert not bad, ("gcp.sh 以外写死了资源名（改用 rname <后缀> 或 gcp.sh 推出来的变量；确实要写死的放进 FIXED_NAMES 并写理由）："
                     f"{bad}")
    # 白名单里的每一条都真的还在用：用不到的删掉
    for (rel, name), why in FIXED_NAMES.items():
        assert why and name in (ROOT / rel).read_text(encoding="utf-8"), (rel, name)


def test_gcp_lib_is_the_only_place_with_the_suffixes():
    text = _text(GCP_LIB)
    for suffix in ("vm", "ip", "server", "data", "openrouter-key", "asr-key", "smtp-password"):
        assert re.search(rf'"{suffix}"', text), suffix


# ---------------------------------------------------------------- spark-admin 的路径和 host-release.sh 的 APP、DATA 一致（A8）

def test_spark_admin_paths_match_host_release_constants():
    admin = _text(DEPLOY / "spark-admin")
    rel = _text(SCRIPTS_DIR / "host-release.sh")
    base = re.search(r'^BASE="([^"]+)"', rel, re.M).group(1)
    app = re.search(r'^APP="([^"]+)"', rel, re.M).group(1).replace("$BASE", base)
    data = re.search(r'^DATA="([^"]+)"', rel, re.M).group(1)
    assert f"{app}/venv/bin/python {app}/bin/spark-cloud admin --data-root {data}" in admin
    # host-release.sh 自己的 admin() 也是同一条命令（用 $APP、$DATA）
    assert '"$APP/venv/bin/python" "$APP/bin/spark-cloud" admin --data-root "$DATA"' in rel


# ---------------------------------------------------------------- 站点设置：switch 的迁移（B1）

SITE = "SPARK_CLOUD_DOMAIN={d}\nSPARK_CLOUD_DOMAIN_ALIASES={a}\nSPARK_DEPLOY_NAME={n}\n"


def _host_paths(base):
    etc = base.parent / "etc"
    return {"site": etc / "spark" / "site.env", "sites": etc / "caddy" / "spark-sites.caddy",
            "dropin": etc / "systemd" / "system" / "caddy.service.d" / "spark.conf", "etc": etc,
            "data": base.parent / "mnt-spark"}


def _switch(script, env, target="b" * 12, *extra):
    return subprocess.run([_bash(), str(script), "switch", target, "--after-snapshot", "--apply", *extra], env=env,
                          capture_output=True, text=True, timeout=60, cwd=env["HOME"])


def _site_values(path):
    return dict(ln.split("=", 1) for ln in path.read_text().splitlines() if "=" in ln and not ln.startswith("#"))


def test_switch_migrates_old_host_creating_site_env_and_rewriting_dropin(tmp_path):
    script, env, base, log = _fake_host(tmp_path)
    P = _host_paths(base)
    r = _switch(script, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _site_values(P["site"]) == {"SPARK_CLOUD_DOMAIN": DOMAIN, "SPARK_CLOUD_DOMAIN_ALIASES": "",
                                       "SPARK_DEPLOY_NAME": "spark"}
    assert (P["site"].stat().st_mode & 0o777) == 0o644
    # caddy 附加配置：EnvironmentFile、Environment=SPARK_DOMAIN（回滚到 v0.1.1 用）、ExecReload=
    assert P["dropin"].read_text() == f"[Service]\nEnvironmentFile=-{P['site']}\nEnvironment=SPARK_DOMAIN={DOMAIN}\nExecReload=\n"
    # 站点块：主域名，没有旧域名
    assert f"\n{DOMAIN} {{\n\timport spark_site\n}}" in P["sites"].read_text()
    assert "来源：caddy 附加配置的 SPARK_DOMAIN" in r.stdout
    assert not list(P["site"].parent.glob("site.env.*"))               # 临时文件没留下


def test_switch_rewrites_dropin_that_was_migrated_without_the_dash(tmp_path):
    """已经按旧写法（EnvironmentFile= 没有 -）迁移过的主机再跑 switch：附加配置改成带 - 的新写法，不报错，旧的留备份。"""
    script, env, base, log = _fake_host(tmp_path)
    P = _host_paths(base)
    assert _switch(script, env).returncode == 0
    old = f"[Service]\nEnvironmentFile={P['site']}\nEnvironment=SPARK_DOMAIN={DOMAIN}\nExecReload=\n"
    P["dropin"].write_text(old)
    site_before = P["site"].read_bytes()
    baks_before = set(P["dropin"].parent.glob("spark.conf.bak-*"))
    r = _switch(script, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert P["dropin"].read_text() == f"[Service]\nEnvironmentFile=-{P['site']}\nEnvironment=SPARK_DOMAIN={DOMAIN}\nExecReload=\n"
    new_baks = set(P["dropin"].parent.glob("spark.conf.bak-*")) - baks_before
    assert len(new_baks) == 1 and next(iter(new_baks)).read_text() == old        # 旧写法留了一份备份
    assert P["site"].read_bytes() == site_before
    r = _switch(script, env)                                   # 再跑一次：没变，不再备份
    assert r.returncode == 0 and len(set(P["dropin"].parent.glob("spark.conf.bak-*")) - baks_before) == 1


def test_switch_migration_is_repeatable_and_keeps_existing_site_env(tmp_path):
    script, env, base, log = _fake_host(tmp_path)
    P = _host_paths(base)
    assert _switch(script, env).returncode == 0
    first = {k: P[k].read_bytes() for k in ("site", "sites", "dropin")}
    inode = P["site"].stat().st_ino
    r = _switch(script, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert {k: P[k].read_bytes() for k in ("site", "sites", "dropin")} == first
    assert P["site"].stat().st_ino == inode                              # 没改文件（内容一样就不写）
    assert "已有" in r.stdout and "没变：" in r.stdout
    # 手工留下的旧域名不会被迁移冲掉
    P["site"].write_text(SITE.format(d=DOMAIN, a="old.example.test", n="spark"))
    r = _switch(script, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"{DOMAIN} old.example.test {{" in P["sites"].read_text()
    assert _site_values(P["site"])["SPARK_CLOUD_DOMAIN_ALIASES"] == "old.example.test"


def test_switch_migration_from_cloud_json_when_dropin_has_no_domain(tmp_path):
    script, env, base, log = _fake_host(tmp_path)
    P = _host_paths(base)
    P["dropin"].write_text("[Service]\nExecReload=\n")
    P["data"].mkdir()
    cj = P["data"] / "cloud.json"
    cj.write_text(json.dumps({"domain": "fromjson.example.test", "model": "m"}, indent=2) + "\n")
    raw = cj.read_bytes()
    r = _switch(script, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _site_values(P["site"])["SPARK_CLOUD_DOMAIN"] == "fromjson.example.test"
    assert "cloud.json 的 domain" in r.stdout
    assert cj.read_bytes() == raw                                        # cloud.json 的 domain 不删、不改


def test_switch_migration_stops_when_dropin_and_cloud_json_disagree(tmp_path):
    script, env, base, log = _fake_host(tmp_path)
    P = _host_paths(base)
    P["data"].mkdir()
    (P["data"] / "cloud.json").write_text(json.dumps({"domain": "other.example.test"}))
    before_dropin = P["dropin"].read_bytes()
    r = _switch(script, env)
    assert r.returncode != 0
    assert "不一致" in r.stderr and DOMAIN in r.stderr and "other.example.test" in r.stderr
    assert not P["site"].exists() and not P["sites"].exists()
    assert P["dropin"].read_bytes() == before_dropin
    assert not any(c.startswith(("systemctl stop", "systemctl start", "systemctl restart", "systemctl daemon-reload"))
                   for c in _calls(log)), _calls(log)                   # 什么都没停、没重启（核对 mask 的 is-enabled 是只读的）
    assert os.readlink(base / "app") == "releases/" + "a" * 12          # 链接没动


def test_switch_stops_when_cloud_json_domain_is_neither_primary_nor_alias(tmp_path):
    script, env, base, log = _fake_host(tmp_path)
    P = _host_paths(base)
    P["site"].write_text(SITE.format(d=DOMAIN, a="", n="spark"))
    P["data"].mkdir()
    (P["data"] / "cloud.json").write_text(json.dumps({"domain": "other.example.test"}))
    r = _switch(script, env)
    assert r.returncode != 0 and "set-domain" in r.stderr and "拒绝启动" in r.stderr
    assert os.readlink(base / "app") == "releases/" + "a" * 12
    # 是别名之一就不算不一致
    P["site"].write_text(SITE.format(d=DOMAIN, a="other.example.test", n="spark"))
    _data_root_ready(tmp_path)
    r = _switch(script, env)
    assert r.returncode == 0, r.stdout + r.stderr


def test_switch_rejects_malformed_site_env(tmp_path):
    script, env, base, log = _fake_host(tmp_path)
    P = _host_paths(base)
    for text, word in ((SITE.format(d="Not_A_Domain", a="", n="spark"), "SPARK_CLOUD_DOMAIN"),
                       (SITE.format(d=DOMAIN, a="bad_alias", n="spark"), "ALIASES"),
                       (SITE.format(d=DOMAIN, a="", n="Bad"), "SPARK_DEPLOY_NAME")):
        P["site"].write_text(text)
        r = _switch(script, env)
        assert r.returncode != 0 and word in r.stderr, (text, r.stderr)


def test_switch_with_old_caddyfile_keeps_spark_domain_env_in_dropin(tmp_path):
    """目标发布的 Caddyfile 还是旧写法（回滚到 site.env 之前的发布）：附加配置里仍有 Environment=SPARK_DOMAIN。"""
    script, env, base, log = _fake_host(tmp_path)
    P = _host_paths(base)
    deploy = base / "releases" / ("b" * 12) / "cloud" / "deploy"
    deploy.mkdir(parents=True)
    (deploy / "Caddyfile").write_text("{$SPARK_DOMAIN} {\n}\n")
    r = _switch(script, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert P["dropin"].read_text() == f"[Service]\nEnvironmentFile=-{P['site']}\nEnvironment=SPARK_DOMAIN={DOMAIN}\nExecReload=\n"


def test_switch_preview_mentions_site_settings_and_writes_nothing(tmp_path):
    script, env, base, log = _fake_host(tmp_path)
    P = _host_paths(base)
    r = subprocess.run([_bash(), str(script), "switch", "b" * 12, "--after-snapshot"], env=env, capture_output=True,
                       text=True, timeout=60, cwd=env["HOME"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "站点设置" in r.stdout and "site.env" in r.stdout
    assert not P["site"].exists() and not P["sites"].exists()


# ---------------------------------------------------------------- set-domain（B1）

def _setdomain_host(tmp_path, *, aliases="", with_mailer=True, with_cloud_json=True):
    script, env, base, log = _fake_host(tmp_path)
    P = _host_paths(base)
    P["site"].write_text(SITE.format(d=DOMAIN, a=aliases, n="spark"))
    deploy = base / "releases" / ("a" * 12) / "cloud" / "deploy"
    deploy.mkdir(parents=True, exist_ok=True)
    (deploy / "Caddyfile").write_text("(spark_site) {\n}\nimport /etc/caddy/spark-sites.caddy\n")
    P["sites"].write_text(f"{DOMAIN} {{\n\timport spark_site\n}}\n")
    if with_mailer:
        (P["etc"] / "systemd" / "system" / "spark-mailer.service").write_text("[Service]\n")
    if with_cloud_json:
        P["data"].mkdir()
        (P["data"] / "cloud.json").write_text(json.dumps({"domain": DOMAIN, "model": "m"}, indent=2) + "\n")
    return script, env, base, log, P


def _setdomain(script, env, *args):
    return subprocess.run([_bash(), str(script), "set-domain", *args], env=env, capture_output=True, text=True,
                          timeout=60, cwd=env["HOME"])


def test_set_domain_preview_prints_steps_and_changes_nothing(tmp_path):
    script, env, base, log, P = _setdomain_host(tmp_path)
    before = {k: P[k].read_bytes() for k in ("site", "sites")}
    r = _setdomain(script, env, "new.example.test", "--keep-alias", DOMAIN)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "只预览" in r.stdout and "以上只是预览" in r.stdout
    assert f"SPARK_CLOUD_DOMAIN=new.example.test" in r.stdout and f"SPARK_CLOUD_DOMAIN_ALIASES={DOMAIN}" in r.stdout
    assert "将执行：systemctl restart caddy.service" in r.stdout
    assert {k: P[k].read_bytes() for k in ("site", "sites")} == before
    assert _calls(log) == [], _calls(log)                                # 假程序一个都没被调用


def test_set_domain_apply_keeps_old_domain_as_alias_and_restarts(tmp_path):
    script, env, base, log, P = _setdomain_host(tmp_path)
    r = _setdomain(script, env, "new.example.test", "--keep-alias", DOMAIN, "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    assert P["site"].read_text() == (
        "# Spark 站点设置（spark-release 写的；改域名用 spark-release set-domain，不要手改）。不保密。\n"
        + SITE.format(d="new.example.test", a=DOMAIN, n="spark"))
    assert (P["site"].stat().st_mode & 0o777) == 0o644
    assert f"new.example.test {DOMAIN} {{\n\timport spark_site\n}}" in P["sites"].read_text()
    calls = _calls(log)
    restarts = [c for c in calls if c.startswith("systemctl restart")]
    assert restarts == ["systemctl restart caddy.service", "systemctl restart spark-api.service",
                        "systemctl restart spark-mailer.service"]
    # cloud.json 的 domain 同步成新主域名：以 spark 身份调 admin site sync-domain
    assert any("runuser" in c and "site sync-domain --domain new.example.test" in c for c in calls), calls
    # 重启之后用新 Host 头核对接口
    last_restart = max(i for i, c in enumerate(calls) if c.startswith("systemctl restart"))
    health = [c for c in calls[last_restart:] if c.startswith("curl")]
    assert health and "Host: new.example.test" in health[0] and "127.0.0.1:8780/api/v1/health" in health[0]
    # validate 在重启之前
    assert any("caddy validate" in c for c in calls[:last_restart]) or any(c.startswith("runuser") and "caddy" in c for c in calls)
    left = [p.name for p in list(P["site"].parent.glob("site.env.*")) + list(P["sites"].parent.glob("spark-sites.caddy.*"))
            if ".bak-" not in p.name]
    assert not left, left                                              # 临时文件没留下（备份 .bak-<时间戳> 留着）
    assert len(list(P["site"].parent.glob("site.env.bak-*"))) == 1


def test_set_domain_without_keep_alias_drops_the_old_primary(tmp_path):
    script, env, base, log, P = _setdomain_host(tmp_path)
    r = _setdomain(script, env, "new.example.test", "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _site_values(P["site"])["SPARK_CLOUD_DOMAIN_ALIASES"] == ""
    assert "警告：现在的主域名" in r.stdout and DOMAIN in r.stdout
    assert P["sites"].read_text().count(DOMAIN) == 0


def test_set_domain_drop_alias_and_idempotent(tmp_path):
    script, env, base, log, P = _setdomain_host(tmp_path, aliases=f"old1.example.test old2.example.test")
    r = _setdomain(script, env, DOMAIN, "--drop-alias", "old1.example.test", "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _site_values(P["site"])["SPARK_CLOUD_DOMAIN_ALIASES"] == "old2.example.test"
    assert _site_values(P["site"])["SPARK_CLOUD_DOMAIN"] == DOMAIN
    log.write_text("")
    r = _setdomain(script, env, DOMAIN, "--drop-alias", "old1.example.test", "--apply")       # 再跑一遍
    assert r.returncode == 0 and "已经是这样" in r.stdout
    assert not any(c.startswith("systemctl restart") for c in _calls(log))
    # 同样的命令再 --keep-alias 一个已有的：不重复
    r = _setdomain(script, env, DOMAIN, "--keep-alias", "old2.example.test", "--apply")
    assert r.returncode == 0 and "已经是这样" in r.stdout


def test_set_domain_new_primary_is_removed_from_aliases(tmp_path):
    script, env, base, log, P = _setdomain_host(tmp_path, aliases="new.example.test")
    r = _setdomain(script, env, "new.example.test", "--keep-alias", DOMAIN, "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _site_values(P["site"])["SPARK_CLOUD_DOMAIN_ALIASES"] == DOMAIN


@pytest.mark.parametrize("args,word", [
    ([], "新域名"), (["Bad_Domain"], "小写域名"), (["https://x.example.test"], "小写域名"),
    (["a.example.test", "b.example.test"], "只能给一个"), (["a.example.test", "--keep-alias", "BAD"], "小写域名"),
    (["a.example.test", "--nope"], "不认识"),
])
def test_set_domain_rejects_bad_arguments(tmp_path, args, word):
    script, env, base, log, P = _setdomain_host(tmp_path)
    r = _setdomain(script, env, *args)
    assert r.returncode != 0 and word in r.stderr, r.stderr
    assert _calls(log) == []


def test_set_domain_apply_without_site_env_stops(tmp_path):
    script, env, base, log, P = _setdomain_host(tmp_path)
    P["site"].unlink()
    r = _setdomain(script, env, "new.example.test", "--apply")
    assert r.returncode != 0 and "switch" in r.stderr
    assert not any(c.startswith("systemctl restart") for c in _calls(log))


def test_set_domain_restores_files_when_caddy_validate_fails(tmp_path):
    script, env, base, log, P = _setdomain_host(tmp_path)
    (tmp_path / "fakebin" / "runuser").write_text('#!/bin/sh\nprintf "%s\\n" "runuser $*" >> "$FAKE_LOG"\n'
                                                  'case "$*" in *"caddy validate"*) exit 1;; esac\nexit 0\n')
    before = {k: P[k].read_bytes() for k in ("site", "sites")}
    r = _setdomain(script, env, "new.example.test", "--keep-alias", DOMAIN, "--apply")
    assert r.returncode != 0 and "已还原" in r.stderr
    assert {k: P[k].read_bytes() for k in ("site", "sites")} == before
    assert not any(c.startswith("systemctl restart") for c in _calls(log))


def test_set_domain_health_failure_stops_with_the_way_back(tmp_path):
    script, env, base, log, P = _setdomain_host(tmp_path)
    (tmp_path / "fakebin" / "curl").write_text('#!/bin/sh\nexit 22\n')
    (tmp_path / "fakebin" / "sleep").write_text('#!/bin/sh\nexit 0\n')
    (tmp_path / "fakebin" / "sleep").chmod(0o755)
    r = _setdomain(script, env, "new.example.test", "--keep-alias", DOMAIN, "--apply")
    assert r.returncode != 0 and "set-domain " + DOMAIN in r.stderr and "400" not in r.stderr


# ---------------------------------------------------------------- change-domain.sh（B3）

def _cd_env(tmp_path, *, dig_answer="192.0.2.10", http_code="200", with_uptime=True, update_fails=False, site_env=None):
    env, log, state = _real_tools_env(tmp_path)
    bindir = tmp_path / "fakebin"
    dig = bindir / "dig"
    dig.write_text(f'#!/bin/sh\nprintf "%s\\n" "dig $*" >> "$FAKE_LOG"\nprintf "%s" "$FAKE_DIG"\n', encoding="utf-8")
    dig.chmod(0o755)
    curl = bindir / "curl"
    curl.write_text('#!/bin/sh\nprintf "%s\\n" "curl $*" >> "$FAKE_LOG"\n'
                    'case "$*" in *http_code*) printf "%s" "$FAKE_HTTP";; *) printf \'{"ok": true}\';; esac\nexit 0\n',
                    encoding="utf-8")
    curl.chmod(0o755)
    env["FAKE_DIG"] = dig_answer
    env["FAKE_HTTP"] = http_code
    env["SPARK_CHANGE_DOMAIN_WAIT"] = "0"
    st = {}
    if with_uptime:
        st["uptime"] = ["spark-health"]
    if site_env is None:      # 主机上的站点设置：默认还是旧域名（本机配置里的也是它）
        site_env = SITE.format(d="old.example.test", a="", n="spark")
    st["host"] = {"site_env": site_env, "ready": True}
    state.write_text(json.dumps(st))
    if update_fails:
        env["FAKE_FAIL"] = "monitoring uptime update"
    return env, log, state


def _cd(tmp_path, env, *args, config=None):
    cfg = config or _config(tmp_path, SPARK_DOMAIN="old.example.test")
    return _run("gcp/change-domain.sh", ["new.example.test", "--config", str(cfg), *args], env)


def test_change_domain_preview_lists_every_step_and_runs_nothing(tmp_path):
    env, log, _, _ = _fake_env(tmp_path)
    r = _cd(tmp_path, env)
    assert r.returncode == 0, r.stdout + r.stderr
    for step in ("1. 查 new.example.test", "2. 经 IAP", "3. 从本机访问", "4. 改本机部署配置", "5. 存活检查", "6. 接下来"):
        assert step in r.stdout, step
    # 预览不连主机：读 site.env 和 --keep-alias 的值都写成占位（apply 时按主机上的主域名和别名填）
    assert "cat /etc/spark/site.env" in r.stdout and "set-domain new.example.test --keep-alias <主机上现在的主域名>" in r.stdout
    assert "以上只是预览" in r.stdout
    assert _calls(log) == [], _calls(log)
    assert "SPARK_DOMAIN=old.example.test" in pathlib.Path(tmp_path / "cfg" / "spark-cloud.env").read_text()


def test_change_domain_apply_runs_all_steps_in_order(tmp_path):
    env, log, state = _cd_env(tmp_path)
    r = _cd(tmp_path, env, "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    calls = _calls(log)
    kinds = []
    for c in calls:
        if c.startswith("dig "):
            kinds.append("dns")
        elif c.startswith("["):
            argv = json.loads(c)[1:]
            if "ssh" in argv:
                kinds.append("ssh")
            elif "update" in argv:
                kinds.append("uptime-update")
        elif c.startswith("curl ") and "https://new.example.test/api/v1/health" in c:
            kinds.append("https")
    collapsed = [k for i, k in enumerate(kinds) if i == 0 or k != kinds[i - 1]]
    assert collapsed == ["dns", "ssh", "https", "uptime-update"], collapsed
    ssh = [c for c in _gcloud_calls(log) if c[:2] == ["compute", "ssh"]]
    cmds = [next(a for a in c if a.startswith("--command=")) for c in ssh]
    assert cmds[0] == "--command=sudo cat /etc/spark/site.env"          # 第 2 步先读主机上的站点设置
    cmd = cmds[1]
    assert cmd == "--command=sudo /opt/spark/bin/spark-release set-domain new.example.test --keep-alias old.example.test --apply"
    cfg = (tmp_path / "cfg" / "spark-cloud.env").read_text()
    assert "SPARK_DOMAIN=new.example.test" in cfg and "old.example.test" not in cfg
    assert [ln for ln in cfg.splitlines() if ln.startswith("SPARK_PROJECT=")] == [f"SPARK_PROJECT={PROJECT}"]   # 别的行不变
    assert not list((tmp_path / "cfg").glob("spark-cloud.env.*"))
    st = json.loads(state.read_text())
    assert st["uptime_updates"] == {"spark-health-a1b2": f"host=new.example.test,project_id={PROJECT}"}
    assert "--drop-old --apply" in r.stdout
    assert [c for c in _gcloud_calls(log) if "delete" in c] == []


def test_change_domain_dns_not_pointing_stops_at_step_1_and_names_the_a_record(tmp_path):
    env, log, state = _cd_env(tmp_path, dig_answer="203.0.113.7")
    r = _cd(tmp_path, env, "--apply")
    assert r.returncode == 1
    assert "A 记录：new.example.test -> 192.0.2.10" in r.stderr
    assert "停在：第 1 步" in r.stderr and "--apply" in r.stderr and "new.example.test" in r.stderr
    assert not any(c[:2] == ["compute", "ssh"] for c in _gcloud_calls(log))              # 没去动主机
    assert "SPARK_DOMAIN=old.example.test" in (tmp_path / "cfg" / "spark-cloud.env").read_text()


def test_change_domain_skip_dns_check_only_warns(tmp_path):
    env, log, state = _cd_env(tmp_path, dig_answer="")
    r = _cd(tmp_path, env, "--apply", "--skip-dns-check")
    assert r.returncode == 3, r.stdout + r.stderr                       # 做完了，但有警告
    assert "警告：" in r.stderr and "--skip-dns-check" in r.stderr
    assert any(c[:2] == ["compute", "ssh"] for c in _gcloud_calls(log))


def test_change_domain_https_never_200_stops_at_step_3_and_keeps_config(tmp_path):
    env, log, state = _cd_env(tmp_path, http_code="502")
    r = _cd(tmp_path, env, "--apply")
    assert r.returncode == 1
    assert "停在：第 3 步" in r.stderr and "旧域名没动" in r.stderr
    assert "SPARK_DOMAIN=old.example.test" in (tmp_path / "cfg" / "spark-cloud.env").read_text()
    assert json.loads(state.read_text()).get("uptime_updates") is None


def test_change_domain_host_command_failure_stops_at_step_2(tmp_path):
    env, log, state = _cd_env(tmp_path)
    env["FAKE_FAIL"] = "compute ssh"
    r = _cd(tmp_path, env, "--apply")
    assert r.returncode != 0 and "停在：第 2 步" in r.stderr
    assert "SPARK_DOMAIN=old.example.test" in (tmp_path / "cfg" / "spark-cloud.env").read_text()


def test_change_domain_uptime_update_fails_then_creates_new_check_and_never_deletes(tmp_path):
    env, log, state = _cd_env(tmp_path, update_fails=True)
    r = _cd(tmp_path, env, "--apply")
    assert r.returncode == 3, r.stdout + r.stderr
    st = json.loads(state.read_text())
    assert st["uptime"] == ["spark-health", "spark-health-new-example-test"]
    assert st["uptime_flags"]["spark-health-new-example-test"].startswith("host=new.example.test")
    assert "控制台" in r.stderr and "spark-health-failing" in r.stderr and "未验证" in r.stderr
    assert [c for c in _gcloud_calls(log) if "delete" in c] == []
    # 再跑一遍：已有带新域名的检查，不再建
    log.write_text("")
    env.pop("FAKE_FAIL")
    st = json.loads(state.read_text())
    st["host"]["site_env"] = SITE.format(d="new.example.test", a="old.example.test", n="spark")   # 第一遍以后主机上的状态
    state.write_text(json.dumps(st))
    r = _cd(tmp_path, env, "--apply", config=tmp_path / "cfg" / "spark-cloud.env")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "已有带新域名的存活检查" in r.stdout
    assert json.loads(state.read_text())["uptime"] == ["spark-health", "spark-health-new-example-test"]


def test_change_domain_without_uptime_check_skips_step_5(tmp_path):
    env, log, state = _cd_env(tmp_path, with_uptime=False)
    r = _cd(tmp_path, env, "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "没有存活检查" in r.stdout
    assert not any(c[:3] == ["monitoring", "uptime", "update"] for c in _gcloud_calls(log))


def test_change_domain_rerun_after_success_is_idempotent(tmp_path):
    env, log, state = _cd_env(tmp_path)
    assert _cd(tmp_path, env, "--apply").returncode == 0
    log.write_text("")
    # 第一遍已经让主机成了「新域名为主、旧域名为别名」：第二遍从主机读到这个状态（假主机是静态的，这里改一下）
    st = json.loads(state.read_text())
    st["host"]["site_env"] = SITE.format(d="new.example.test", a="old.example.test", n="spark")
    state.write_text(json.dumps(st))
    r = _cd(tmp_path, env, "--apply", config=tmp_path / "cfg" / "spark-cloud.env")     # 配置里已经是新域名
    assert r.returncode == 0, r.stdout + r.stderr
    ssh = [c for c in _gcloud_calls(log) if c[:2] == ["compute", "ssh"]]
    cmds = [next(a for a in c if a.startswith("--command=")) for c in ssh]
    assert cmds[0] == "--command=sudo cat /etc/spark/site.env"                         # 先读主机
    # 主机上的主域名已经是新的：不再 --keep-alias 它；原有的别名 old 照旧保留（不悄悄丢）
    assert cmds[1] == "--command=sudo /opt/spark/bin/spark-release set-domain new.example.test --keep-alias old.example.test --apply"
    assert "已经是 new.example.test" in r.stdout


def test_change_domain_drop_old_reads_aliases_from_host(tmp_path):
    env, log, state = _cd_env(tmp_path, site_env=SITE.format(d="new.example.test", a="old.example.test x2.example.test",
                                                              n="spark"))
    cfg = _config(tmp_path, SPARK_DOMAIN="new.example.test")
    r = _cd(tmp_path, env, "--drop-old", "--apply", config=cfg)
    assert r.returncode == 0, r.stdout + r.stderr
    cmds = [a for c in _gcloud_calls(log) if c[:2] == ["compute", "ssh"] for a in c if a.startswith("--command=")]
    assert cmds[0] == "--command=sudo cat /etc/spark/site.env"
    assert cmds[1] == ("--command=sudo /opt/spark/bin/spark-release set-domain new.example.test "
                       "--drop-alias old.example.test --drop-alias x2.example.test --apply")
    assert "只剩 new.example.test" in r.stdout


def test_change_domain_drop_old_without_aliases_does_nothing_on_host(tmp_path):
    env, log, state = _cd_env(tmp_path, site_env=SITE.format(d="new.example.test", a="", n="spark"))
    r = _cd(tmp_path, env, "--drop-old", "--apply", config=_config(tmp_path, SPARK_DOMAIN="new.example.test"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "没有旧域名" in r.stdout
    cmds = [a for c in _gcloud_calls(log) if c[:2] == ["compute", "ssh"] for a in c if a.startswith("--command=")]
    assert cmds == ["--command=sudo cat /etc/spark/site.env"]


def test_change_domain_uses_deploy_name_for_resources(tmp_path):
    env, log, state = _cd_env(tmp_path)
    json_state = json.loads(state.read_text())
    json_state["uptime"] = ["prod-two-health"]
    state.write_text(json.dumps(json_state))
    cfg = _config(tmp_path, SPARK_DOMAIN="old.example.test", SPARK_NAME="prod-two")
    r = _cd(tmp_path, env, "--apply", config=cfg)
    assert r.returncode == 0, r.stdout + r.stderr
    ssh = [c for c in _gcloud_calls(log) if c[:2] == ["compute", "ssh"]]
    assert "prod-two-server" in ssh[0]
    assert json.loads(state.read_text())["uptime_updates"] == {"prod-two-health-a1b2": f"host=new.example.test,project_id={PROJECT}"}


@pytest.mark.parametrize("args,word", [([], "新域名"), (["Bad_Domain"], "SPARK_DOMAIN"), (["a.example.test", "b.example.test"], "只能给一个"),
                                       (["a.example.test", "--nope"], "不认识")])
def test_change_domain_rejects_bad_arguments(tmp_path, args, word):
    env, log, _, _ = _fake_env(tmp_path)
    r = _run("gcp/change-domain.sh", [*args, "--config", str(_config(tmp_path))], env)
    assert r.returncode != 0 and word in r.stderr
    assert _calls(log) == []


# ---------------------------------------------------------------- 向导：版本比向导旧、TARGET、--from、临时文件（A2、A5、A6、A9）

def _prereq_env(tmp_path):
    """向导的 prereq 步要 gcloud（已登录）、git、curl、dig：用假的。"""
    bindir = tmp_path / "wbin"
    bindir.mkdir()
    for name, body in (("gcloud", 'if [ "$1" = auth ]; then echo someone; fi\nexit 0\n'), ("curl", "exit 0\n"),
                       ("dig", "exit 0\n")):
        (bindir / name).write_text("#!/bin/sh\n" + body)
        (bindir / name).chmod(0o755)
    return {"PATH": f"{bindir}:{os.environ['PATH']}"}


def _prereq_body():
    return 'confirm() { return 0; }\npause() { :; }\nCUR_ID=prereq\nst_prereq\nprintf "REACHED_END"\n'


def test_wizard_prereq_ok_when_the_version_has_all_needed_files(tmp_path):
    repo, sha = _snap()
    r = _wizard_harness(tmp_path, _prereq_body(), env_extra=_prereq_env(tmp_path), config=_wizard_config(tmp_path))
    assert "比向导旧" not in r.stdout + r.stderr, r.stdout
    assert "REACHED_END" in r.stdout or "当前不在仓库根目录" in r.stdout    # 快照仓库里跑：能走到末尾


@pytest.mark.parametrize("missing", ["cloud/deploy/spark-admin", "cloud/admin/mail.py", "cloud/admin/site.py",
                                     "cloud/deploy/scripts/gcp/change-domain.sh"])
def test_wizard_stops_at_step_1_when_the_version_is_older_than_the_wizard(tmp_path, missing):
    """用临时 git 仓库造一个缺文件的版本（比向导旧）：向导停在第 1 步，写明请用 --ref 指定更新的版本。"""
    snap = _make_snapshot(tmp_path / "old", remove=[missing])
    r = _wizard_harness(tmp_path, _prereq_body(), env_extra=_prereq_env(tmp_path), config=_wizard_config(tmp_path),
                        snap=snap)
    out = r.stdout + r.stderr
    assert r.returncode == 1, out
    assert "这个版本比向导旧，请用 --ref 指定更新的版本" in out
    assert missing in out and "第 1 步（prereq" in out
    assert "REACHED_END" not in out


def test_wizard_default_version_is_checked_against_the_wizard_too(tmp_path):
    """默认版本 = 最新的 cloud-v* 标签：标签打在没有 spark-admin 和 mail.py 的旧提交上（比如 cloud-v0.1），向导停在第 1 步。"""
    repo, sha = _make_snapshot(tmp_path / "old", remove=["cloud/deploy/spark-admin", "cloud/admin/mail.py"])
    _git(repo, "tag", "cloud-v0.1")
    # 往后再提交一次，把缺的文件补回来：HEAD 比标签新，默认版本仍是标签
    for rel in ("cloud/deploy/spark-admin", "cloud/admin/mail.py"):
        (repo / rel).write_text((ROOT / rel).read_text(encoding="utf-8"), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "newer")
    script = tmp_path / "w.sh"
    prefix = _text(WIZARD).split("# ── 主流程", 1)[0]
    script.write_text(prefix + '\n}\nrun_wizard "$@"\n' + _prereq_body(), encoding="utf-8")
    env = dict(os.environ, HOME=str(tmp_path), SPARK_NO_BROWSER="1", **_prereq_env(tmp_path))
    r = _wizard_run([_bash(), str(script), "--config", str(_wizard_config(tmp_path))], input="", capture_output=True,
                       text=True, env=env, cwd=repo, timeout=15)
    out = r.stdout + r.stderr
    assert r.returncode == 1 and "cloud-v0.1" in out and "比向导旧" in out and "--ref" in out, out


def test_wizard_from_with_default_version_is_refused(tmp_path):
    repo, sha = _make_snapshot(tmp_path / "tagged")
    _git(repo, "tag", "cloud-v0.1")
    config = _wizard_config(tmp_path)
    env = dict(os.environ, HOME=str(tmp_path), SPARK_NO_BROWSER="1")
    r = _wizard_run([_bash(), str(repo / "cloud/deploy/scripts/gcp/first-deploy.sh"), "--config", str(config),
                        "--from", "keys"], input="", capture_output=True, text=True, env=env, cwd=repo, timeout=15)
    out = r.stdout + r.stderr
    assert r.returncode == 1 and "第 1 步" in out and "--ref" in out, out
    assert "没有给 --ref" in out
    # 状态文件里已经有版本时（上一趟第 1 步记下的）可以用 --from
    pathlib.Path(str(config) + ".wizard.state").write_text(f"WIZARD_FORMAT=2\nREF={sha}\n")
    r = _wizard_run([_bash(), str(repo / "cloud/deploy/scripts/gcp/first-deploy.sh"), "--config", str(config),
                        "--from", "keys"], input="\n\n\n", capture_output=True, text=True, env=env, cwd=repo, timeout=15)
    assert "没有给 --ref" not in r.stdout + r.stderr


def test_wizard_switch_checks_the_host_link_before_marking_done(tmp_path):
    config = _wizard_config(tmp_path)
    sha = _snap()[1]
    body = '''
confirm() { return 0; }
pause() { :; }
CUR_ID=switch
call() { LAST_RC=0; }
host_ssh() { printf '%s' "$FAKE_LINK"; }
st_switch
printf 'DONE'
'''
    r = _wizard_harness(tmp_path, body, config=config, env_extra={"FAKE_LINK": f"releases/{sha[:12]}"})
    assert r.returncode == 0 and "DONE" in r.stdout, r.stdout + r.stderr
    assert f"/opt/spark/app → releases/{sha[:12]}" in r.stdout
    state = pathlib.Path(str(config) + ".wizard.state").read_text()
    assert "switch" in state
    pathlib.Path(str(config) + ".wizard.state").write_text(f"WIZARD_FORMAT=2\nREF={sha}\n")
    r = _wizard_harness(tmp_path, body, config=config, env_extra={"FAKE_LINK": "releases/" + "0" * 12})
    assert r.returncode == 1 and "DONE" not in r.stdout
    assert "切换没成功" in r.stdout and "releases/" + sha[:12] in r.stdout
    assert "switch" not in pathlib.Path(str(config) + ".wizard.state").read_text().replace("CUR", "")
    r = _wizard_harness(tmp_path, body.replace("printf '%s' \"$FAKE_LINK\"", "return 1"), config=config)
    assert r.returncode == 1 and "DONE" not in r.stdout


def _upload_body(inner):
    return f'''
confirm() {{ return 0; }}
pause() {{ :; }}
CUR_ID=upload
call() {{ LAST_RC=0; }}
{inner}
st_upload
printf 'AFTER'
'''


def _default_sigint():
    # 后台跑 pytest 时 SIGINT 被继承成「忽略」：子进程里改回默认，Ctrl-C 的测试才有意义
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def _wizard_tmp_leftovers(tmp_path):
    return sorted(p.name for p in tmp_path.glob("spark-wizard-*"))


def test_wizard_release_temp_file_is_removed_on_success_failure_and_ctrl_c(tmp_path):
    config = _wizard_config(tmp_path)
    env = {"TMPDIR": str(tmp_path)}
    # 成功
    r = _wizard_harness(tmp_path, _upload_body('call_tee() { printf "x" > "$1"; LAST_RC=0; }'), config=config, env_extra=env)
    assert "AFTER" in r.stdout, r.stdout + r.stderr
    assert _wizard_tmp_leftovers(tmp_path) == []
    # 出错（call_tee 里 fail_stage）
    r = _wizard_harness(tmp_path, _upload_body('call_tee() { printf "x" > "$1"; fail_stage synthetic; }'), config=config,
                        env_extra=env)
    assert r.returncode == 1 and "synthetic" in r.stdout and "AFTER" not in r.stdout
    assert _wizard_tmp_leftovers(tmp_path) == []
    # Ctrl-C（SIGINT）
    r = _wizard_harness(tmp_path, _upload_body('call_tee() { printf "x" > "$1"; kill -INT $$; sleep 1; }'), config=config,
                        env_extra=env, preexec=_default_sigint)
    assert r.returncode == 130 and "AFTER" not in r.stdout, (r.returncode, r.stdout, r.stderr)
    assert _wizard_tmp_leftovers(tmp_path) == []
    # SIGTERM
    r = _wizard_harness(tmp_path, _upload_body('call_tee() { printf "x" > "$1"; kill -TERM $$; sleep 1; }'), config=config,
                        env_extra=env)
    assert r.returncode == 143
    assert _wizard_tmp_leftovers(tmp_path) == []


def test_wizard_host_install_line_temp_file_is_removed(tmp_path):
    config = _wizard_config(tmp_path)
    r = _wizard_harness(tmp_path, 'load_consts\nhost_install_line a.example.test abc\n', config=config,
                        env_extra={"TMPDIR": str(tmp_path)})
    assert r.returncode == 0, r.stdout + r.stderr
    assert _wizard_tmp_leftovers(tmp_path) == []


def test_wizard_config_step_asks_for_deploy_name_and_keeps_domain_changeable(tmp_path):
    code = _text(WIZARD)
    assert 'cfg_write SPARK_NAME "$NEW_NAME"' in code and 'ask_val NEW_NAME' in code
    assert "$P/$Z/$NAME" in code and "$D\"" not in code.split("local target=", 1)[1].split("\n", 1)[0]


def test_wizard_needed_files_list_names_the_new_files():
    code = _text(WIZARD)
    block = code.split("NEED_FILES=(", 1)[1].split(")", 1)[0]
    for rel in ("cloud/deploy/spark-admin", "cloud/admin/mail.py", "cloud/admin/site.py",
                "cloud/deploy/scripts/gcp/change-domain.sh", "cloud/deploy/scripts/host-release.sh"):
        assert rel in block, rel
        assert (ROOT / rel).is_file(), rel


# ---------------------------------------------------------------- README

def test_readme_has_the_new_sections_and_mentions():
    text = _text(README_FILE)
    assert re.search(r"^### 4\.8 换域名$", text, re.M) and re.search(r"^### 4\.9 一个项目放多套部署$", text, re.M)
    for word in ("SPARK_NAME", "site.env", "spark-release set-domain", "change-domain.sh", "--drop-old", "--keep-alias",
                 "从 v0.1.1（提交 `3267d93`）升级到 v0.2", "mail check --mailer-conf -", "spark-sites.caddy"):
        assert word in text, word
    # 第 6 节有 site.env 的核对项
    sec6 = text.split("## 6. 要在主机上核对的", 1)[1].split("## 项目负责人", 1)[0]
    assert "site.env" in sec6 and "EnvironmentFile" in sec6 and "spark-sites.caddy" not in "" and "uptime update" in sec6
    # 示例配置里有 SPARK_NAME
    assert "SPARK_NAME" in _text(DEPLOY / "spark-cloud.env.example")


def test_change_domain_script_is_registered_as_a_gcp_script():
    from tests.test_cloud_deploy_scripts import GCP_SCRIPTS
    assert "gcp/change-domain.sh" in GCP_SCRIPTS


# ---------------------------------------------------------------- host-install.sh 写站点设置

def test_host_install_preview_writes_site_env_and_a_dropin_with_only_environment_file(tmp_path):
    env, log, _, _ = _fake_env(tmp_path)
    r = _run("host-install.sh", ["--domain", DOMAIN, "--deploy-name", "prod-two"], env)
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "将写 /etc/spark/site.env（root:root 0644" in out
    assert f"    SPARK_CLOUD_DOMAIN={DOMAIN}\n    SPARK_CLOUD_DOMAIN_ALIASES=\n    SPARK_DEPLOY_NAME=prod-two\n" in out
    # caddy 附加配置的内容跟 spark-release 写的一样（逐行），所以 switch 不会再改它
    assert (f"    [Service]\n    EnvironmentFile=-/etc/spark/site.env\n    Environment=SPARK_DOMAIN={DOMAIN}\n"
            "    ExecReload=\n") in out
    assert _calls(log) == []


@pytest.mark.parametrize("name", ["Prod", "ab", "x" * 28, "a_b"])
def test_host_install_rejects_bad_deploy_name(tmp_path, name):
    env, log, _, _ = _fake_env(tmp_path)
    r = _run("host-install.sh", ["--domain", DOMAIN, "--deploy-name", name], env)
    assert r.returncode != 0 and "--deploy-name" in r.stderr
    assert _calls(log) == []


def test_host_install_and_host_release_write_the_same_dropin_text(tmp_path):
    script, env, base, log = _fake_host(tmp_path)
    P = _host_paths(base)
    assert _switch(script, env).returncode == 0
    env2, _, _, _ = _fake_env(tmp_path / "x") if (tmp_path / "x").mkdir() is None else (None, None, None, None)
    r = _run("host-install.sh", ["--domain", DOMAIN], env2)
    preview = r.stdout.split("将写 /etc/systemd/system/caddy.service.d/spark.conf（root:root 0644），内容：\n", 1)[1]
    lines = []
    for ln in preview.splitlines():
        if not ln.startswith("    "):
            break
        lines.append(ln[4:])
    assert "\n".join(lines) == P["dropin"].read_text().rstrip("\n").replace(str(P["site"]), "/etc/spark/site.env")


# ---------------------------------------------------------------- 从在跑的 v0.1.1（提交 3267d93）升级

V011 = "3267d93"


def _v011(path):
    r = subprocess.run(["git", "-C", str(ROOT), "show", f"{V011}:{path}"], capture_output=True)
    if r.returncode != 0:
        pytest.skip(f"这个仓库里没有提交 {V011}（v0.1.1）")
    return r.stdout.decode("utf-8")


def _v011_host(tmp_path):
    """假主机，起点是 v0.1.1 主机的实际状态：
    - caddy 单元附加配置（host-install 写的）：/etc/systemd/system/caddy.service.d/spark.conf =
      [Service] / Environment=SPARK_DOMAIN=<域名> / ExecReload=；没有 site.env、没有 spark-sites.caddy
    - cloud.json（admin init 写的）：domain、port、model、check_interval、max_items
    - /opt/spark/bin 里只有 spark-release、fetch-secrets、backup-db，没有 spark-admin
    - 当前发布 a：v0.1.1 的 Caddyfile（直接用 {$SPARK_DOMAIN}）和单元；新发布 b：工作区里现在的 cloud/deploy
    两个发布的迁移文件一样（切换不需要快照，也能切回去）。"""
    script, env, base, log = _fake_host(tmp_path)
    P = _host_paths(base)
    old_text = _v011("cloud/deploy/scripts/host-install.sh")
    assert "Environment=SPARK_DOMAIN=${SITE_DOMAIN}\nExecReload=" in old_text       # 起点真是 v0.1.1 写的那样
    P["dropin"].write_text(f"[Service]\nEnvironment=SPARK_DOMAIN={DOMAIN}\nExecReload=\n")
    old_dep = base / "releases" / ("a" * 12) / "cloud" / "deploy"
    old_dep.mkdir(parents=True, exist_ok=True)
    (old_dep / "Caddyfile").write_text(_v011("cloud/deploy/Caddyfile"), encoding="utf-8")
    for unit in ("spark-api.service", "spark-worker.service", "spark-mailer.service"):
        (old_dep / unit).write_text(_v011(f"cloud/deploy/{unit}"), encoding="utf-8")
    new_dep = base / "releases" / ("b" * 12) / "cloud" / "deploy"
    shutil.copytree(DEPLOY, new_dep, ignore=shutil.ignore_patterns("__pycache__"))
    (base / "releases" / ("b" * 12) / "cloud" / "db" / "migrations" / "0002_jobs.sql").unlink()
    (base / "bin").mkdir(exist_ok=True)
    for n in ("spark-release", "fetch-secrets", "backup-db"):
        (base / "bin" / n).write_text("old\n")
    P["data"].mkdir()
    (P["data"] / "cloud.json").write_text(json.dumps({"domain": DOMAIN, "port": 8780, "model": "vendor/m",
                                                      "check_interval": 3600, "max_items": 5}, indent=2) + "\n")
    return script, env, base, log, P


def _backups(P):
    return sorted(p.name for p in P["dropin"].parent.glob("spark.conf.bak-*"))


def test_upgrade_from_v011_migrates_site_env_dropin_and_installs_spark_admin(tmp_path):
    script, env, base, log, P = _v011_host(tmp_path)
    cj = (P["data"] / "cloud.json").read_bytes()
    r = _switch(script, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert os.readlink(base / "app") == "releases/" + "b" * 12 and os.readlink(base / "app.prev") == "releases/" + "a" * 12
    assert _site_values(P["site"]) == {"SPARK_CLOUD_DOMAIN": DOMAIN, "SPARK_CLOUD_DOMAIN_ALIASES": "",
                                       "SPARK_DEPLOY_NAME": "spark"}
    assert P["dropin"].read_text() == (f"[Service]\nEnvironmentFile=-{P['site']}\nEnvironment=SPARK_DOMAIN={DOMAIN}\n"
                                       "ExecReload=\n")
    # 旧附加配置先备份在同目录，名字带时间戳；内容就是 v0.1.1 写的
    baks = _backups(P)
    assert len(baks) == 1 and re.fullmatch(r"spark\.conf\.bak-\d{14}", baks[0]), baks
    assert (P["dropin"].parent / baks[0]).read_text() == f"[Service]\nEnvironment=SPARK_DOMAIN={DOMAIN}\nExecReload=\n"
    assert f"{DOMAIN} {{\n\timport spark_site\n}}" in P["sites"].read_text()
    assert (P["data"] / "cloud.json").read_bytes() == cj                        # cloud.json 一个字节没动
    calls = _calls(log)
    assert any(c.startswith("install ") and c.endswith(f"{base}/bin/spark-admin") for c in calls)     # 装 spark-admin
    # 顺序：先核对 caddy 配置，再停 worker、改链接
    first_validate = next(i for i, c in enumerate(calls) if "caddy validate" in c)
    first_install = next(i for i, c in enumerate(calls) if c.startswith("install "))     # 装脚本、单元、Caddyfile 在链接改了以后
    assert first_validate < first_install
    assert any(c.startswith("systemctl restart caddy") for c in calls)
    assert not list(P["site"].parent.glob("site.env.*")) and not list(P["sites"].parent.glob("spark-sites.caddy.*"))


def test_upgrade_from_v011_second_run_changes_nothing(tmp_path):
    script, env, base, log, P = _v011_host(tmp_path)
    assert _switch(script, env).returncode == 0
    snap = {k: (P[k].read_bytes(), P[k].stat().st_ino) for k in ("site", "sites", "dropin")}
    baks = _backups(P)
    r = _switch(script, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert {k: (P[k].read_bytes(), P[k].stat().st_ino) for k in ("site", "sites", "dropin")} == snap
    assert _backups(P) == baks                                                    # 没有新备份
    assert "没变：" in r.stdout


def test_upgrade_from_v011_caddy_validate_failure_restores_and_stops_before_touching_anything(tmp_path):
    script, env, base, log, P = _v011_host(tmp_path)
    old_dropin = P["dropin"].read_text()
    (tmp_path / "fakebin" / "runuser").write_text('#!/bin/sh\nprintf "%s\\n" "runuser $*" >> "$FAKE_LOG"\n'
                                                  'case "$*" in *"caddy validate"*) echo "caddy: bad config" >&2; exit 1;; esac\nexit 0\n')
    r = _switch(script, env)
    assert r.returncode != 0
    assert "还原" in r.stdout + r.stderr and "链接没动" in r.stderr and "服务没动" in r.stderr
    assert "同一条命令" in r.stderr                                                # 写清楚怎么恢复
    assert os.readlink(base / "app") == "releases/" + "a" * 12 and not (base / "app.prev").exists()
    assert P["dropin"].read_text() == old_dropin                                   # 附加配置还原成 v0.1.1 的
    assert not P["site"].exists() and not P["sites"].exists()                      # 新建的也删了
    calls = _calls(log)
    assert not any(c.startswith(("systemctl stop", "systemctl start", "systemctl restart", "systemctl daemon-reload"))
                   for c in calls), calls
    assert not any(c.startswith("install ") for c in calls)                        # 脚本、单元、Caddyfile 都没装
    # 修好以后重跑同一条命令就能升
    (tmp_path / "fakebin" / "runuser").write_text(FAKE_LOGGER)
    assert _switch(script, env).returncode == 0
    assert os.readlink(base / "app") == "releases/" + "b" * 12


def test_upgrade_from_v011_stops_when_domain_in_two_places_disagree_and_changes_nothing(tmp_path):
    script, env, base, log, P = _v011_host(tmp_path)
    (P["data"] / "cloud.json").write_text(json.dumps({"domain": "other.example.test"}))
    old = P["dropin"].read_text()
    r = _switch(script, env)
    assert r.returncode != 0 and "不一致" in r.stderr
    assert P["dropin"].read_text() == old and not P["site"].exists() and not _backups(P)
    assert os.readlink(base / "app") == "releases/" + "a" * 12


def test_rollback_to_v011_after_upgrade_caddy_still_gets_the_domain(tmp_path):
    script, env, base, log, P = _v011_host(tmp_path)
    assert _switch(script, env).returncode == 0
    log.write_text("")
    r = _switch(script, env, "a" * 12)                          # 切回 v0.1.1 的发布
    assert r.returncode == 0, r.stdout + r.stderr
    assert os.readlink(base / "app") == "releases/" + "a" * 12
    # v0.1.1 的 Caddyfile 读 {$SPARK_DOMAIN}：附加配置里还有它，值就是主域名
    assert "{$SPARK_DOMAIN}" in (base / "releases" / ("a" * 12) / "cloud" / "deploy" / "Caddyfile").read_text()
    dropin = P["dropin"].read_text()
    assert f"Environment=SPARK_DOMAIN={DOMAIN}\n" in dropin
    # v0.1.1 的 spark-release 从这一行读域名（domain_from_caddy_dropin）：这条 sed 在新附加配置上取得到
    got = subprocess.run(["sed", "-n", "s/^Environment=SPARK_DOMAIN=//p", str(P["dropin"])], capture_output=True,
                         text=True).stdout.strip()
    assert got == DOMAIN
    assert P["site"].exists()                                   # site.env 留着，对 v0.1.1 没有影响（它不读）
    assert any("caddy validate" in c and f"SPARK_DOMAIN={DOMAIN}" in c for c in _calls(log))
    # 旧版单元没有 EnvironmentFile，不依赖 site.env
    assert "EnvironmentFile=/etc/spark/site.env" not in (base / "releases" / ("a" * 12) / "cloud" / "deploy"
                                                         / "spark-api.service").read_text()
    # 再升回来：不变
    assert _switch(script, env).returncode == 0
    assert os.readlink(base / "app") == "releases/" + "b" * 12


def test_v011_units_and_caddyfile_work_without_site_env():
    """v0.1.1 的单元不读 site.env，Caddyfile 只认 SPARK_DOMAIN。"""
    assert "site.env" not in _v011("cloud/deploy/spark-api.service")
    assert "site.env" not in _v011("cloud/deploy/spark-mailer.service")
    assert "{$SPARK_DOMAIN}" in _v011("cloud/deploy/Caddyfile")


def test_change_domain_uses_the_hosts_primary_not_the_local_config(tmp_path):
    """本机配置里写的域名跟主机上的主域名不一样（比如上一趟只做了一半）：以主机上的为准，原有别名也保留。"""
    env, log, state = _cd_env(tmp_path, site_env=SITE.format(d="host.example.test", a="al1.example.test al2.example.test",
                                                              n="spark"))
    r = _cd(tmp_path, env, "--apply")                                  # 本机配置里是 old.example.test
    assert r.returncode == 3, r.stdout + r.stderr                       # 有一条警告
    assert "以主机上的为准" in r.stderr
    cmds = [a for c in _gcloud_calls(log) if c[:2] == ["compute", "ssh"] for a in c if a.startswith("--command=")]
    assert cmds[0] == "--command=sudo cat /etc/spark/site.env"
    assert cmds[1] == ("--command=sudo /opt/spark/bin/spark-release set-domain new.example.test "
                       "--keep-alias host.example.test --keep-alias al1.example.test --keep-alias al2.example.test --apply")
    assert "old.example.test" not in cmds[1]


def test_change_domain_drop_old_stops_when_the_host_primary_is_not_the_new_domain(tmp_path):
    env, log, state = _cd_env(tmp_path, site_env=SITE.format(d="host.example.test", a="old.example.test", n="spark"))
    r = _cd(tmp_path, env, "--drop-old", "--apply", config=_config(tmp_path, SPARK_DOMAIN="new.example.test"))
    assert r.returncode == 1 and "host.example.test" in r.stderr and "--drop-old" in r.stderr
    cmds = [a for c in _gcloud_calls(log) if c[:2] == ["compute", "ssh"] for a in c if a.startswith("--command=")]
    assert cmds == ["--command=sudo cat /etc/spark/site.env"]           # 没有去动主机
    assert "停在：第 2 步" in r.stderr


def test_change_domain_stops_when_the_host_has_no_site_env(tmp_path):
    env, log, state = _cd_env(tmp_path, site_env="")
    r = _cd(tmp_path, env, "--apply")
    assert r.returncode == 1 and "site.env" in r.stderr and "停在：第 2 步" in r.stderr
    cmds = [a for c in _gcloud_calls(log) if c[:2] == ["compute", "ssh"] for a in c if a.startswith("--command=")]
    assert cmds == ["--command=sudo cat /etc/spark/site.env"]


# ---------------------------------------------------------------- 评审补的几条

def test_set_domain_sync_failure_restores_the_three_files_and_cloud_json_stays(tmp_path):
    script, env, base, log, P = _setdomain_host(tmp_path)
    P["dropin"].write_text(f"[Service]\nEnvironment=SPARK_DOMAIN={DOMAIN}\nExecReload=\n")        # v0.1.1 写法的起点
    before = {k: P[k].read_bytes() for k in ("site", "sites", "dropin")}
    (tmp_path / "fakebin" / "runuser").write_text('#!/bin/sh\nprintf "%s\\n" "runuser $*" >> "$FAKE_LOG"\n'
                                                  'case "$*" in *"sync-domain --domain new"*) exit 1;; esac\nexit 0\n')
    r = _setdomain(script, env, "new.example.test", "--keep-alias", DOMAIN, "--apply")
    assert r.returncode != 0 and "已还原" in r.stderr and "同一条命令" in r.stderr
    assert {k: P[k].read_bytes() for k in ("site", "sites", "dropin")} == before
    calls = _calls(log)
    assert not any(c.startswith("systemctl restart") for c in calls)      # 同步失败在重启之前
    assert any(c.startswith("systemctl daemon-reload") for c in calls[-3:]) or "systemctl daemon-reload" in calls


def test_set_domain_restart_failure_restores_files_and_puts_cloud_json_back(tmp_path):
    script, env, base, log, P = _setdomain_host(tmp_path)
    before = {k: P[k].read_bytes() for k in ("site", "sites", "dropin")}
    (tmp_path / "fakebin" / "systemctl").write_text('#!/bin/sh\nprintf "%s\\n" "systemctl $*" >> "$FAKE_LOG"\n'
                                                    'case "$*" in "restart spark-api.service") exit 1;; esac\nexit 0\n')
    r = _setdomain(script, env, "new.example.test", "--keep-alias", DOMAIN, "--apply")
    assert r.returncode != 0 and "重启 spark-api.service 失败" in r.stderr
    assert {k: P[k].read_bytes() for k in ("site", "sites", "dropin")} == before
    syncs = [c for c in _calls(log) if "site sync-domain" in c]
    assert [c.rsplit("--domain ", 1)[1] for c in syncs] == ["new.example.test", DOMAIN]     # 同步过去，失败后改回来


def test_api_starts_without_site_env_using_cloud_json_domain(tmp_path):
    """从 v0.1.1 首次升级、旧 spark-release 中途停下时，site.env 还没有：接口单元的 EnvironmentFile 带 -，
    进程读不到环境变量，config.load 退回 cloud.json 的 domain。"""
    import sys as _sys
    _sys.path.insert(0, str(ROOT))
    from cloud import config, db
    from cloud.api.app import create_app
    (tmp_path / "cloud.json").write_text(json.dumps({"domain": "fromjson.example.com"}))
    db.open_db(str(tmp_path)).close()
    cfg = config.load(type("A", (), {"data_root": str(tmp_path)})(), {})        # 环境里什么都没有
    assert cfg.domain == "fromjson.example.com" and cfg.aliases == ()
    client = create_app(str(tmp_path), cfg.domain, aliases=cfg.aliases).test_client()
    assert client.get("/api/v1/health", headers={"Host": "fromjson.example.com"}).status_code == 200


def test_host_install_dropin_domain_comes_from_existing_site_env(tmp_path):
    """重跑 host-install.sh 时，附加配置的 SPARK_DOMAIN 取 site.env 里的主域名，--domain 不能改它。"""
    text = _text(SCRIPTS_DIR / "host-install.sh")
    func = re.search(r"^dropin_domain\(\) \{\n.*?^\}\n", text, re.M | re.S).group(0)
    site = tmp_path / "site.env"
    site.write_text(SITE.format(d="kept.example.test", a="", n="spark"))
    run = lambda path, arg: subprocess.run([_bash(), "-c", f'{func}\ndropin_domain "{path}" "{arg}"'],
                                           capture_output=True, text=True).stdout
    assert run(site, "other.example.test") == "kept.example.test"
    assert run(tmp_path / "none.env", "fresh.example.test") == "fresh.example.test"      # 没有 site.env：用 --domain
    assert "DROPIN_DOMAIN" in text and "Environment=SPARK_DOMAIN=${DROPIN_DOMAIN}" in text
    assert 'Environment=SPARK_DOMAIN=${SITE_DOMAIN}' not in text


def test_cloud_setup_log_filters_are_limited_to_this_deployments_vm(tmp_path):
    env, log, state = _real_tools_env(tmp_path)
    r = _run("gcp/cloud-setup.sh", ["--config", str(_config(tmp_path, SPARK_NAME="prod-two")), "--apply", "--monitoring"],
             env)
    assert r.returncode == 0, r.stdout + r.stderr
    st = json.loads(state.read_text())
    want = 'labels."compute.googleapis.com/resource_name"="prod-two-server"'
    alert = next(a for a in st["alerts"] if a["displayName"] == "prod-two-alert-lines")
    assert want in alert["conditions"][0]["conditionMatchedLog"]["filter"]
    assert want in st["metric_filters"]["prod-two-worker-heartbeat"]
    assert 'resource.type="gce_instance"' in st["metric_filters"]["prod-two-worker-heartbeat"]
    # 默认部署名：主机名是 spark-server
    (tmp_path / "d").mkdir()
    env2, log2, state2 = _real_tools_env(tmp_path / "d")
    r = _run("gcp/cloud-setup.sh", ["--config", str(_config(tmp_path / "d")), "--apply", "--monitoring"], env2)
    assert 'resource_name"="spark-server"' in json.loads(state2.read_text())["metric_filters"]["spark-worker-heartbeat"]
    # README 3.11 节的核对步骤里有这一项（字段名未验证）
    sec = _text(README_FILE).split("### 3.11 ", 1)[1].split("### 3.12 ", 1)[0]
    assert "compute.googleapis.com/resource_name" in sec and "未验证" in sec
