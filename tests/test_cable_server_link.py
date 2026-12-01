"""数据线同步给手机发设备入口的连接信息（E1，core/cable_sync.push_server_link）。

SPARK_HOME、设置文件、笔记库都指到临时目录。手机用模拟器传输：_sim_container 换成临时目录，
不调 simctl、不调 devicectl。证书用本机 openssl 生成到临时 SPARK_HOME。
"""

import json
import os
import re
import shutil
import stat
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import cable_sync as cs
from core import settings
from core.api_v1 import credentials
import apps.summit2md.server  # noqa: E402,F401  同 test_cable_sync：登记服务函数

needs_openssl = pytest.mark.skipif(not shutil.which("openssl"), reason="没有 openssl")

IFCONFIG = """lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384
\tinet 127.0.0.1 netmask 0xff000000
\tinet6 ::1 prefixlen 128
en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tether aa:bb:cc:dd:ee:ff
\tinet 192.168.1.20 netmask 0xffffff00 broadcast 192.168.1.255
bridge100: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet 192.168.64.1 netmask 0xffffff00 broadcast 192.168.64.255
utun4: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1280
\tinet 100.101.1.2 --> 100.101.1.2 netmask 0xffffffff
utun5: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1280
\tinet 10.8.0.2 --> 10.8.0.1 netmask 0xffffffff
en5: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet 169.254.3.4 netmask 0xffff0000 broadcast 169.254.255.255
en7: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet 8.8.4.4 netmask 0xffffff00 broadcast 8.8.4.255
en1: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet 10.0.0.5 netmask 0xffffff00 broadcast 10.0.0.255
\tinet 192.168.1.20 netmask 0xffffff00 broadcast 192.168.1.255
"""
HOSTS = ["minxu-mac.local", "192.168.1.20", "10.0.0.5", "192.168.64.1", "169.254.3.4"]


def _write(path, text="x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "spark_home"
    home.mkdir()
    monkeypatch.setenv("SPARK_HOME", str(home))
    monkeypatch.setenv("SPARK_SETTINGS_FILE", str(home / "settings.json"))
    monkeypatch.delenv("SPARK_DEVICE_PORT", raising=False)
    monkeypatch.setenv(cs.SIMULATORS_ENV, "1")
    v = tmp_path / "vault"
    monkeypatch.setenv("SPARK_VAULT", str(v))
    _write(str(v / "Spark" / "剪藏" / "a.md"), "正文")
    monkeypatch.setitem(cs._CALL, "fn", None)
    monkeypatch.setitem(cs._BOOK, "book", None)
    monkeypatch.setitem(cs._LINK_NOTE, "last", "")
    monkeypatch.setattr(cs, "_local_hostname", lambda: "minxu-mac")
    monkeypatch.setattr(cs, "_ifconfig_text", lambda: IFCONFIG)
    data, group = tmp_path / "phone-data", tmp_path / "phone-group"
    monkeypatch.setattr(cs.Transport, "_sim_container", lambda self, g: str(group if g else data))
    tr = cs.Transport({"id": "sim", "udid": "sim", "name": "模拟器", "transport": "simulator"})
    return {"home": home, "vault": v, "data": data, "group": group, "tr": tr}


def _enable():
    settings.save({"device_entry": {"enabled": True}})


def _link_file(env):
    return env["group"] / cs.SERVER_LINK_DIR / cs.SERVER_LINK_FILE


def _all_text(root):
    """root 下所有文件的内容（按字节解成文本），找令牌用。"""
    out = []
    for dirpath, _dirs, files in os.walk(root):
        for n in files:
            with open(os.path.join(dirpath, n), "rb") as f:
                out.append((os.path.join(dirpath, n), f.read().decode("utf-8", "replace")))
    return out


# ---------------------------------------------------------------- 地址

def test_parse_ifconfig_按网卡取IPv4():
    pairs = cs.parse_ifconfig(IFCONFIG)
    assert ("lo0", "127.0.0.1") in pairs and ("en0", "192.168.1.20") in pairs and ("utun4", "100.101.1.2") in pairs
    assert all(re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip) for _i, ip in pairs)


def test_lan_ipv4_只要局域网_去掉回环隧道公网_en排前_链路本地排最后():
    assert cs.lan_ipv4(cs.parse_ifconfig(IFCONFIG)) == HOSTS[1:]


def test_lan_ipv4_最多几个():
    pairs = [("en0", f"192.168.1.{i}") for i in range(1, 20)]
    assert len(cs.lan_ipv4(pairs)) == cs.SERVER_LINK_MAX_HOSTS


def test_link_hosts_本机名在前(env):
    assert cs.link_hosts() == HOSTS


# ---------------------------------------------------------------- 不发的情况

def test_设备入口没开_不写_手机上旧的那份不动_记一行(env, capfd):
    old = _link_file(env)
    _write(str(old), '{"old": true}')
    r = cs.sync_device({"id": "sim", "udid": "sim", "name": "模拟器", "transport": "simulator"}, transport=env["tr"])
    assert r["ok"] and r["server_link"] == "off"
    assert old.read_text(encoding="utf-8") == '{"old": true}'
    err = capfd.readouterr().err
    assert "设备入口没开，没给手机发连接信息" in err
    assert not os.path.exists(credentials.token_path())     # 只读：没开时不生成令牌
    assert not os.path.exists(credentials.cert_path())      # 也不生成证书


def test_开了但证书还没生成_不写(env, capfd):
    _enable()
    credentials.device_token()
    assert cs.push_server_link(env["tr"]) == "no_cert"
    assert not _link_file(env).exists()
    assert not os.path.exists(credentials.cert_path())
    assert "证书还没生成" in capfd.readouterr().err


@needs_openssl
def test_开了但令牌文件没了_不写也不生成(env):
    _enable()
    credentials.ensure_certificate()
    assert cs.push_server_link(env["tr"]) == "no_token"
    assert not _link_file(env).exists() and not os.path.exists(credentials.token_path())


def test_传输层不支持AppGroup_不发():
    class Old:
        def push(self, local_dir, dest):
            raise AssertionError("不该推")
    assert cs.push_server_link(Old()) == "unsupported"


def test_同一句日志不重复记(env, capfd):
    for _ in range(3):
        cs.push_server_link(env["tr"])
    assert capfd.readouterr().err.count("设备入口没开") == 1


# ---------------------------------------------------------------- 发的情况

@needs_openssl
def test_字段齐全_写在AppGroup的Library下_0600(env):
    _enable()
    token = credentials.device_token()
    credentials.ensure_certificate()
    r = cs.sync_device({"id": "sim", "udid": "sim", "name": "模拟器", "transport": "simulator"}, transport=env["tr"])
    assert r["server_link"] == "sent"
    f = _link_file(env)
    obj = json.loads(f.read_text(encoding="utf-8"))
    assert set(obj) == {"version", "format_version", "token", "fingerprint", "port", "hosts", "generated_at"}
    assert obj["version"] == cs.SERVER_LINK_VERSION == 1
    assert obj["format_version"] == 1
    assert obj["token"] == token
    assert obj["fingerprint"] == credentials.fingerprint() and re.fullmatch(r"[0-9a-f]{64}", obj["fingerprint"])
    assert obj["port"] == 8770
    assert obj["hosts"] == HOSTS
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600
    # Caches 下：不进 iCloud 和本机备份；真机 devicectl 只让写 App Group 的 Library/
    assert cs.SERVER_LINK_DIR.startswith("Library/Caches/")
    assert f.relative_to(env["group"]).as_posix() == "Library/Caches/Spark/server-link/server.json"


@needs_openssl
def test_端口跟环境变量走(env, monkeypatch):
    _enable()
    credentials.device_token()
    credentials.ensure_certificate()
    monkeypatch.setenv("SPARK_DEVICE_PORT", "9001")
    assert cs.push_server_link(env["tr"]) == "sent"
    assert json.loads(_link_file(env).read_text(encoding="utf-8"))["port"] == 9001
    monkeypatch.setenv("SPARK_DEVICE_PORT", "abc")
    assert cs.push_server_link(env["tr"]) == "bad_port"


@needs_openssl
def test_本地临时文件0600_推完就删(env, monkeypatch):
    _enable()
    credentials.device_token()
    credentials.ensure_certificate()
    seen = {}

    def push_group(local_dir, dest):
        f = os.path.join(local_dir, cs.SERVER_LINK_FILE)
        seen.update(dir=local_dir, dest=dest, mode=stat.S_IMODE(os.stat(f).st_mode),
                    dir_mode=stat.S_IMODE(os.stat(local_dir).st_mode), names=os.listdir(local_dir))

    monkeypatch.setattr(env["tr"], "push_group", push_group)
    assert cs.push_server_link(env["tr"]) == "sent"
    assert seen["mode"] == 0o600 and seen["dir_mode"] == 0o700
    assert seen["names"] == [cs.SERVER_LINK_FILE] and seen["dest"] == cs.SERVER_LINK_DIR
    assert not os.path.exists(seen["dir"])


@needs_openssl
def test_日志和同步结果里没有令牌_推送失败时也没有(env, monkeypatch, capfd, caplog):
    _enable()
    token = credentials.device_token()
    credentials.ensure_certificate()
    dev = {"id": "sim", "udid": "sim", "name": "模拟器", "transport": "simulator"}
    r = cs.sync_device(dev, transport=env["tr"])
    assert r["server_link"] == "sent" and token not in json.dumps(r, ensure_ascii=False)

    def boom(local_dir, dest):
        with open(os.path.join(local_dir, cs.SERVER_LINK_FILE), encoding="utf-8") as f:
            raise cs.CableError("devicectl 报错，回显了内容：" + f.read())

    monkeypatch.setattr(env["tr"], "push_group", boom)
    r2 = cs.sync_device(dev, transport=env["tr"])
    assert r2["ok"] and r2["server_link"] == "failed"
    out, err = capfd.readouterr()
    assert "给手机发连接信息失败" in err and "***" in err
    assert token not in out and token not in err and token not in caplog.text
    assert token not in json.dumps(cs.status(), ensure_ascii=False)


# ---------------------------------------------------------------- 不会回到电脑、不进笔记库

@needs_openssl
def test_拉回方向不带回连接信息_笔记库和电脑这边都没有令牌(env):
    _enable()
    token = credentials.device_token()
    credentials.ensure_certificate()
    dev = {"id": "sim", "udid": "sim", "name": "模拟器", "transport": "simulator"}
    cs.sync_device(dev, transport=env["tr"])
    assert _link_file(env).exists()
    # 再同步一次：这次会把手机 App Group 里能拉的都拉一遍
    cs.sync_device(dev, transport=env["tr"])

    # 拉回的三个地方都碰不到连接信息
    for name in (cs.OUTBOX, cs.READLOG):
        d = env["home"].parent / f"pulled-{name.rsplit('/', 1)[1]}"
        d.mkdir()
        env["tr"].pull_group_dir(name, str(d))
        assert all(token not in text for _p, text in _all_text(d))
        assert not any(cs.SERVER_LINK_FILE in files for _dp, _ds, files in os.walk(d))
    assert cs.SERVER_LINK_FILE not in env["tr"].list_group_files(cs.PDF_OUTBOX)
    for pulled in (cs.OUTBOX, cs.READLOG, cs.PDF_OUTBOX, *cs.LEGACY_DIRS.values()):
        assert not pulled.startswith("Library/Caches/")
        assert not (cs.SERVER_LINK_DIR + "/").startswith(pulled.rstrip("/") + "/")
        assert not (pulled + "/").startswith(cs.SERVER_LINK_DIR + "/")

    # 笔记库、手机那份笔记库、电脑上的运行目录（除了令牌本身所在的 device-entry/）都没有令牌
    entry = os.path.realpath(credentials.entry_dir())
    for root in (env["vault"], env["data"], env["home"]):
        for path, text in _all_text(root):
            if os.path.realpath(path).startswith(entry + os.sep):
                continue
            assert token not in text, path
    assert not (env["data"] / cs.DEST / cs.SERVER_LINK_FILE).exists()


def test_push_group_只许写Library下(env):
    with pytest.raises(cs.CableError):
        env["tr"].push_group(str(env["home"]), "server-link")
