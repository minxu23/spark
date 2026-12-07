"""管理后台公网入口的部署那一半（Spark Cloud v0.3 第 d 批，方案 6a.2、6a.4、6a.5）。

- Caddyfile：片段 spark_console_public 只转 /admin/*，覆盖 X-Spark-Via、X-Forwarded-For、Host；Caddyfile 自己不 import 它。
- spark-release：site.env 没有 SPARK_CONSOLE_PUBLIC=1 时，生成的站点块不 import 它（/admin/ 落到兜底的 404）；有就 import。
  set-domain 改写 site.env 时不丢这个开关。两步验证的钥匙文件在停服务以后、起管理后台以前建（root:spark 0640）。
- 假主机：所有 /etc/ 换成临时目录，systemctl、install、caddy 都是只记录的假程序（tests/test_cloud_deploy_scripts._fake_host）。
"""

import os
import re
import shutil
import subprocess

import pytest

from tests.test_cloud_deploy_domain import SITE, _host_paths, _setdomain, _setdomain_host, _switch
from tests.test_cloud_deploy_files import CADDYFILE, _caddy_all_code, _caddy_code, _handle_block
from tests.test_cloud_deploy_scripts import DOMAIN, _calls, _fake_host, _text

SNIPPET = re.compile(r"^\(spark_console_public\) \{\n(.*?)^\}\n", re.M | re.S)


def _snippet() -> str:
    m = SNIPPET.search(_caddy_all_code())
    assert m, "没有片段 spark_console_public"
    return m.group(1)


def test_片段只转admin_覆盖三个请求头_转给8781():
    body = _snippet()
    assert re.findall(r"^\s*@console_public\s+(.+)$", body, re.M) == ["path /admin/*"]
    block = _handle_block(body, "@console_public")
    assert re.findall(r"reverse_proxy\s+(\S+)", block) == ["127.0.0.1:8781"]
    lines = [x.strip() for x in block.splitlines() if x.strip().startswith("header_up")]
    assert lines == ["header_up X-Spark-Via public", "header_up X-Forwarded-For {remote_host}", "header_up Host {host}"]
    assert re.search(r"^\s*request_buffers\s+64KiB\s*$", block, re.M)
    # 不去前缀（管理后台自己核对 /admin/ 前缀）、不改写路径、只有这一个 handle
    for word in ("handle_path", "uri", "rewrite", "strip_prefix", "route", "redir"):
        assert not re.search(rf"^\s*{word}\b", body, re.M), word
    assert len(re.findall(r"^\s*handle\b", body, re.M)) == 1


def test_Caddyfile自己不import公网片段_站点块里也没有admin规则():
    code = _caddy_all_code()
    assert not re.search(r"^\s*import\s+spark_console_public\b", code, re.M)
    site = _caddy_code()
    assert "/admin" not in site and "8781" not in site and "X-Spark-Via" not in site
    # 兜底的 404 还是站点块里最后一个 handle
    tail = site.split("\n\thandle {", 1)[1]
    assert re.match(r"\s*respond 404\s*\}", tail)


def _switch_host(tmp_path, flag=None):
    script, env, base, log = _fake_host(tmp_path)
    P = _host_paths(base)
    text = SITE.format(d=DOMAIN, a="", n="spark")
    if flag is not None:
        text += f"SPARK_CONSOLE_PUBLIC={flag}\n"
    P["site"].write_text(text)
    return script, env, base, log, P


def test_开关没开_站点块不import公网片段_admin落到404(tmp_path):
    script, env, base, log, P = _switch_host(tmp_path)
    r = _switch(script, env)
    assert r.returncode == 0, r.stdout + r.stderr
    sites = P["sites"].read_text()
    assert f"{DOMAIN} {{\n\timport spark_site\n}}" in sites
    assert "spark_console_public" not in sites
    assert "公网入口：关" in r.stdout


def test_开关打开_站点块import公网片段(tmp_path):
    script, env, base, log, P = _switch_host(tmp_path, "1")
    r = _switch(script, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"{DOMAIN} {{\n\timport spark_site\n\timport spark_console_public\n}}" in P["sites"].read_text()
    assert "公网入口：开" in r.stdout


@pytest.mark.parametrize("bad", ["yes", "true", "0", "1 "])
def test_开关只认1_别的值停下_站点块不动(tmp_path, bad):
    script, env, base, log, P = _switch_host(tmp_path, bad)
    r = _switch(script, env)
    assert r.returncode != 0
    assert "SPARK_CONSOLE_PUBLIC 只能是 1" in r.stderr
    assert not P["sites"].exists()


def test_钥匙文件_停服务以后_起管理后台以前建_root_spark_0640(tmp_path):
    script, env, base, log, P = _switch_host(tmp_path)
    from tests.test_cloud_deploy_scripts import _release_with_units
    _release_with_units(base, "b" * 12, with_console=True)
    r = _switch(script, env)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = _calls(log)
    key = str(P["etc"] / "spark" / "console-totp.key")
    inst = [i for i, c in enumerate(calls) if c.startswith("install -o root -g spark -m 0640 ") and c.endswith(" " + key)]
    assert len(inst) == 1, calls
    # 停 worker 那一步在前（假主机上 worker 单元还没装过，不调 systemctl stop，按步骤标题核对顺序）
    assert r.stdout.index("== 停 worker") < r.stdout.index("== 管理后台两步验证的钥匙")
    # 在装单元文件（含 spark-console.service）之前：起管理后台以前一定在。
    # 假主机没有数据根目录，switch 在起服务以前就停了，起服务的顺序由 host-release.sh 的步骤顺序保证（下面静态核对）
    units = [i for i, c in enumerate(calls) if c.startswith("install ") and c.endswith("spark-console.service")]
    assert units and inst[0] < units[0], calls
    text = _text(CADDYFILE.parent / "scripts" / "host-release.sh")
    body = text.split("cmd_switch() {", 1)[1]
    assert body.index("ensure_totp_key") < body.index("run systemctl restart spark-console.service")
    # 临时文件删了；内容不经命令行参数（参数里只有临时文件名）
    assert not list((P["etc"] / "spark").glob("console-totp.key.*"))


def test_钥匙文件已在_不覆盖内容_只核对属主权限(tmp_path):
    script, env, base, log, P = _switch_host(tmp_path)
    bindir = env["PATH"].split(":")[0]
    for name in ("chown", "chmod"):
        p = os.path.join(bindir, name)
        with open(p, "w") as f:
            f.write("#!/bin/sh\nprintf '%s\\n' \"$(basename \"$0\") $*\" >> \"$FAKE_LOG\"\nexit 0\n")
        os.chmod(p, 0o755)
    key = P["etc"] / "spark" / "console-totp.key"
    key.write_text("ORIGINAL\n")
    r = _switch(script, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert key.read_text() == "ORIGINAL\n"
    calls = _calls(log)
    assert f"chown root:spark {key}" in calls and f"chmod 0640 {key}" in calls
    assert not any(c.startswith("install ") and c.endswith(str(key)) for c in calls)


def test_钥匙文件是符号链接_停下(tmp_path):
    script, env, base, log, P = _switch_host(tmp_path)
    key = P["etc"] / "spark" / "console-totp.key"
    key.symlink_to(tmp_path / "elsewhere")
    r = _switch(script, env)
    assert r.returncode != 0 and "符号链接" in r.stderr


def test_set_domain_不丢开关_站点块照样import_重启管理后台(tmp_path):
    script, env, base, log, P = _setdomain_host(tmp_path)
    P["site"].write_text(SITE.format(d=DOMAIN, a="", n="spark") + "SPARK_CONSOLE_PUBLIC=1\n")
    (P["etc"] / "systemd" / "system" / "spark-console.service").write_text("[Service]\n")
    r = _setdomain(script, env, "new.example.test", "--keep-alias", DOMAIN, "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "SPARK_CONSOLE_PUBLIC=1" in P["site"].read_text().splitlines()
    assert f"new.example.test {DOMAIN} {{\n\timport spark_site\n\timport spark_console_public\n}}" in P["sites"].read_text()
    assert "systemctl restart spark-console.service" in _calls(log)


def test_host_install_建钥匙文件_已有不覆盖():
    text = _text(CADDYFILE.parent / "scripts" / "host-install.sh")
    part = text.split("TOTP_KEY=/etc/spark/console-totp.key", 1)[1].split("SRC_RELEASE=", 1)[0]
    assert 'run install -o root -g spark -m 0640 "$totp_tmp" "$TOTP_KEY"' in part
    assert 'elif [ -f "$TOTP_KEY" ]' in part and 'run chmod 0640 "$TOTP_KEY"' in part
    assert "/dev/urandom" in part


def test_caddy_validate_两种站点块_if_installed(tmp_path):
    caddy = shutil.which("caddy")
    if not caddy:
        pytest.skip("本机没装 caddy：在主机上核对")
    for extra in ("", "\timport spark_console_public\n"):
        sites = tmp_path / "spark-sites.caddy"
        sites.write_text(f"spark.example.com {{\n\timport spark_site\n{extra}}}\n", encoding="utf-8")
        cf = tmp_path / "Caddyfile"
        cf.write_text(_text(CADDYFILE).replace("/etc/caddy/spark-sites.caddy", str(sites)), encoding="utf-8")
        r = subprocess.run([caddy, "adapt", "--config", str(cf), "--adapter", "caddyfile"],
                           env=dict(os.environ, HOME=str(tmp_path)), capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        assert ("8781" in r.stdout) == bool(extra)
