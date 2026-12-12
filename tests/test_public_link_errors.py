"""M8 个人版连接：令牌、错误、断开、不泄漏密码和令牌、真实的 HTTP 层（http.client）。"""
from __future__ import annotations

import http.server
import json
import logging
import threading
import time

import pytest

from cloud import db
from core import public_client, public_link, settings
from core.public_client import (AccountClosing, ApiError, LoginFailed, NetworkError, PublicClient, Response, TooLarge,
                                backoff_seconds)
from tests.public_link_support import DOMAIN, EMAIL_A, PW, URL, fast_hash, link, world  # noqa: F401

DOC = "Spark/信息/订阅一/20261105_文章一.md"


def _logins(link):
    return [x for x in link.log if x[1] == "/api/v1/auth/login"]


def _revoke_token(link):
    """让客户端手里的令牌失效（退出登录），模拟令牌过期。"""
    c = public_link._client_for(public_link.config())
    r = link.c.call("POST", "/api/v1/auth/logout", token=c._token)
    assert r.status_code == 200


def test_401_用钥匙串里的密码重新登录一次_然后成功(link):
    link.follow("t1")
    link.connect()
    assert link.sync()["ok"]
    _revoke_token(link)
    link.log.clear()
    res = link.sync()
    assert res["ok"]
    assert len(_logins(link)) == 1


def test_重新登录仍失败_停止同步_记登录失败_不循环(link):
    link.follow("t1")
    link.connect()
    link.sync()
    _revoke_token(link)
    link.kc.items[link.account] = "wrong password!"
    link.log.clear()
    res = link.sync()
    assert not res["ok"] and res["code"] == "login_failed"
    assert len(_logins(link)) == 1                                       # 只试了一次
    assert link.state()["halt"] == "login_failed"
    assert "登录失败" in link.state()["last"]["error"]
    link.log.clear()
    assert link.sync(manual=False)["skipped"] == "halted"                # 自动轮不再试
    assert link.log == []
    # 手动同步：密码对了就恢复
    link.kc.items[link.account] = PW
    assert link.sync(manual=True)["ok"]
    assert link.state()["halt"] == ""


def test_钥匙串里没有密码_停止_提示重新连接(link):
    link.follow("t1")
    link.connect()
    link.kc.items.clear()
    res = link.sync()
    assert res["code"] == "login_failed"
    assert link.state()["halt"] == "login_failed"


def test_账号注销中_停止同步_不重试(link):
    link.follow("t1")
    link.connect()
    assert link.sync()["ok"]
    conn = db.open_db(str(link.world["data"]))
    conn.execute("UPDATE accounts SET closing_at = ? WHERE id = ?", (int(time.time()), link.world["a"]["id"]))
    conn.commit()
    conn.close()
    link.log.clear()
    res = link.sync()
    assert not res["ok"] and res["code"] == "account_closing" and "注销" in res["error"]
    assert link.state()["halt"] == "closing"
    n = len(link.log)
    assert link.sync(manual=False)["skipped"] == "halted"
    assert len(link.log) == n                                            # 自动轮没有发请求
    st = public_link.status()
    assert st["halt"] == "closing"


def test_网络错误_记错误_不停_退避不超过一轮():
    assert [backoff_seconds(n, 1800) for n in (1, 2, 3, 4, 5, 6, 9)] == [60, 120, 240, 480, 960, 1800, 1800]


def test_网络错误_本轮记错误_状态保留(link, monkeypatch):
    link.follow("t1")
    link.connect()
    link.sync()
    good = public_link.TRANSPORT

    def down(*a, **k):
        raise NetworkError("连不上公共服务器（ConnectionRefusedError）")
    monkeypatch.setattr(public_link, "TRANSPORT", down)
    public_link._RT["client"] = None
    res = link.sync()
    assert not res["ok"] and res["code"] == "network"
    assert public_link._RT["fails"] == 1
    assert link.state()["halt"] == ""                                    # 网络错误不算停止
    assert DOC in link.state()["files"]                                  # 老记录还在
    monkeypatch.setattr(public_link, "TRANSPORT", good)
    public_link._RT["client"] = None
    assert link.sync()["ok"] and public_link._RT["fails"] == 0


def test_重定向不跟随_也不带令牌过去():
    sent = []

    def transport(method, url, headers, body, sink=None, max_bytes=0):
        sent.append(url)
        return Response(302, {"location": "http://evil.example.com/"})
    c = PublicClient("https://spark.example.com", "a@example.com", lambda: "pw", transport)
    c._token = "tok"
    with pytest.raises(NetworkError):
        c.tree()
    assert sent == ["https://spark.example.com/api/v1/follows/tree"]     # 没有第二个请求


def test_不许降级到http():
    for bad in ("http://spark.example.com", "ftp://x.example.com", "https://u:p@x.example.com", "https://x.example.com/a"):
        with pytest.raises(NetworkError):
            PublicClient(bad, "a@example.com", lambda: "pw")
    PublicClient("http://127.0.0.1:8000", "a@example.com", lambda: "pw")  # 本机测试例外


def test_密码令牌不进日志_状态文件_请求URL(link, caplog):
    caplog.set_level(logging.DEBUG)
    link.follow("t1")
    link.connect()
    link.sync()
    _revoke_token(link)
    link.kc.items[link.account] = "bad password!!"
    link.sync()
    link.kc.items[link.account] = PW
    link.sync()
    token = public_link._client_for(public_link.config())._token
    assert token
    text = caplog.text
    state_text = (link.home / "public-link.json").read_text("utf-8")
    settings_text = (link.home / "settings.json").read_text("utf-8")
    for secret in (PW, "bad password!!", token):
        assert secret not in text
        assert secret not in state_text
        assert secret not in settings_text
    assert not any(token in x[1] for x in link.log)                      # 令牌不在网址里
    # 日志里不带笔记正文
    assert "第一段" not in text


def test_令牌不落盘_不写进任何文件(link):
    link.follow("t1")
    link.connect()
    link.sync()
    token = public_link._client_for(public_link.config())._token
    for p in link.home.rglob("*"):
        if p.is_file():
            assert token.encode() not in p.read_bytes()
    for p in link.vault.rglob("*"):
        if p.is_file():
            assert token.encode() not in p.read_bytes()


def test_连接_密码不对_什么都没保存(link):
    out, code = public_link.connect(URL, EMAIL_A, "not the password")
    assert code == 401
    assert link.kc.items == {} and public_link.config() is None
    assert not (link.home / "settings.json").exists() and not (link.home / "public-link.json").exists()


def test_连接_非ASCII密码被拒_不发请求(link):
    for pw in ("密码password", "ｐａｓｓ１２３４５６７", "tab\tpass", ""):
        out, code = public_link.connect(URL, EMAIL_A, pw)
        assert code == 400
    assert link.log == [] and link.kc.items == {}


def test_连接_地址不是https被拒(link):
    out, code = public_link.connect("http://spark.example.com", EMAIL_A, PW)
    assert code == 400 and "https" in out["error"]
    assert link.log == []


def test_连接_密码只进钥匙串(link):
    link.connect()
    assert link.kc.items == {link.account: PW}
    s = settings.load()["public_server"]
    assert s == {"url": URL, "email": EMAIL_A, "count_highlights": True}


def test_断开_清干净_已下载的保留(link):
    link.follow("t1")
    link.connect()
    link.sync()
    assert link.local(DOC).is_file() and (link.home / "public-link.json").exists()
    out = public_link.disconnect()
    assert out == {"configured": False}
    assert link.kc.items == {}
    assert public_link.config() is None
    assert settings.load()["public_server"]["url"] == "" and settings.load()["public_server"]["email"] == ""
    assert not (link.home / "public-link.json").exists()
    assert not (link.home / "public-link-tmp").exists()
    assert public_link._RT["client"] is None
    assert link.local(DOC).is_file()                                     # 已下载的保留成普通文件
    link.log.clear()
    assert public_link.run_once()["skipped"] == "not_configured"
    assert link.log == [] and public_link.status() == {"configured": False}
    assert not (link.home / "public-link.json").exists()                 # 没有被在跑的一轮写回来


def test_断开时一轮正在跑_不会把状态文件写回来(link, monkeypatch):
    link.follow("t1")
    link.connect()
    started, release = threading.Event(), threading.Event()
    real = public_link.TRANSPORT

    def slow(method, url, headers, body, sink=None, max_bytes=1 << 30):
        if url.endswith("/follows/tree"):
            started.set()
            release.wait(5)
        return real(method, url, headers, body, sink, max_bytes)
    monkeypatch.setattr(public_link, "TRANSPORT", slow)
    public_link._RT["client"] = None
    out = {}
    t = threading.Thread(target=lambda: out.update(r=link.sync()))
    t.start()
    assert started.wait(5)
    public_link.disconnect()
    release.set()
    t.join(10)
    assert not (link.home / "public-link.json").exists()
    assert not link.local(DOC).exists()                                  # 断开以后这一轮不再放文件


def test_没填地址_零副作用(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("SPARK_SETTINGS_FILE", str(home / "settings.json"))
    monkeypatch.setenv("SPARK_HOME", str(home))
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path / "vault"))

    class Boom:
        def __getattr__(self, name):
            raise AssertionError(f"没连公共服务器却碰了 {name}")

    def boom(*a, **k):
        raise AssertionError("没连公共服务器却发了请求")
    monkeypatch.setattr(public_link, "KEYCHAIN", Boom())
    monkeypatch.setattr(public_link, "TRANSPORT", boom)
    monkeypatch.setattr(public_client.http.client, "HTTPSConnection", boom)
    monkeypatch.setattr(public_client.http.client, "HTTPConnection", boom)
    before = sorted(p.name for p in tmp_path.rglob("*"))
    assert public_link.config() is None
    assert public_link.start() is False and public_link._RT["thread"] is None
    assert public_link.trigger() is False
    assert public_link.run_once() == {"ok": True, "skipped": "not_configured"}
    assert public_link.run_once(manual=True)["skipped"] == "not_configured"
    assert public_link.status() == {"configured": False}
    assert public_link.disconnect() == {"configured": False}
    assert sorted(p.name for p in tmp_path.rglob("*")) == before        # 没有建任何文件
    assert not [r for r in caplog.records if r.name.startswith("spark")]   # 没有新日志
    assert threading.active_count() >= 1 and not any(t.name == "public-link" for t in threading.enumerate())


# ---------------------------------------------------------------- 真实的 HTTP 层：本机 http.server，不联网

class _Handler(http.server.BaseHTTPRequestHandler):
    seen: list = []
    mode = "ok"
    other_port = 0

    def log_message(self, *a):
        pass

    def do_GET(self):
        type(self).seen.append((self.path, dict(self.headers)))
        mode = type(self).mode
        if mode == "redirect":
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{type(self).other_port}/stolen")
            self.end_headers()
        elif mode == "slow":
            time.sleep(2)
            self.send_response(200)
            self.end_headers()
        elif mode == "trickle":
            self.send_response(200)
            self.send_header("Content-Length", "40")
            self.end_headers()
            try:
                for _ in range(40):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.1)
            except OSError:
                pass
        elif mode == "big":
            self.send_response(200)
            self.send_header("Content-Length", str(5 * 1024 * 1024))
            self.end_headers()
            try:
                self.wfile.write(b"x" * (5 * 1024 * 1024))
            except OSError:
                pass
        else:
            body = b'{"subscriptions": [], "count": 0}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


def _serve(handler):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture
def servers():
    class Main(_Handler):
        seen = []
    class Other(_Handler):
        seen = []
    a, b = _serve(Main), _serve(Other)
    Main.other_port = b.server_address[1]
    yield Main, Other, a.server_address[1], b.server_address[1]
    a.shutdown()
    b.shutdown()


def test_真实HTTP_UA只有Spark_1_0_令牌在头里(servers):
    Main, Other, port, _ = servers
    c = PublicClient(f"http://127.0.0.1:{port}", "a@example.com", lambda: "pw")
    c._token = "tok123"
    assert c.tree() == {"subscriptions": [], "count": 0}
    path, headers = Main.seen[0]
    assert headers["User-Agent"] == "Spark/1.0"
    assert headers["Authorization"] == "Bearer tok123"
    assert "tok123" not in path


def test_真实HTTP_重定向到别的地方_不跟随_令牌不会送过去(servers):
    Main, Other, port, _ = servers
    Main.mode = "redirect"
    c = PublicClient(f"http://127.0.0.1:{port}", "a@example.com", lambda: "pw")
    c._token = "tok123"
    with pytest.raises(NetworkError):
        c.tree()
    assert Other.seen == []


def test_真实HTTP_读超时(servers, monkeypatch):
    Main, _, port, _ = servers
    Main.mode = "slow"
    monkeypatch.setattr(public_client, "READ_TIMEOUT", 0.3)
    c = PublicClient(f"http://127.0.0.1:{port}", "a@example.com", lambda: "pw")
    c._token = "t"
    with pytest.raises(NetworkError):
        c.tree()
    assert public_client.CONNECT_TIMEOUT == 10 and public_client.READ_TIMEOUT == 0.3


def test_真实HTTP_下载超过上限中止(servers, tmp_path):
    Main, _, port, _ = servers
    Main.mode = "big"
    c = PublicClient(f"http://127.0.0.1:{port}", "a@example.com", lambda: "pw")
    c._token = "t"
    with pytest.raises(TooLarge):
        c.download("Spark/x.md", str(tmp_path / "out"), 1000)


def test_真实HTTP_连不上_是网络错误():
    c = PublicClient("http://127.0.0.1:1", "a@example.com", lambda: "pw")
    c._token = "t"
    with pytest.raises(NetworkError):
        c.tree()
