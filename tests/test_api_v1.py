"""/api/v1/ 的两个入口和公共约定（docs/电脑端演进方案.md 决定 8，D1；约定见 docs/api-v1.md）。

证书、私钥、令牌都在临时 SPARK_HOME 里生成。真的 TLS 服务只监听 127.0.0.1 的随机端口，测完关掉。
"""

import errno
import http.client
import json
import logging
import os
import shutil
import socket
import ssl
import stat
import subprocess
import threading
import time

import pytest
from werkzeug.test import Client

from core import settings
from core.api_v1 import app as api_app
from core.api_v1 import credentials, device, sandbox
from core.api_v1.errors import ApiError
from core.api_v1.idempotency import IdempotencyStore

HAS_OPENSSL = shutil.which("openssl") is not None
needs_openssl = pytest.mark.skipif(not HAS_OPENSSL, reason="没有 openssl 命令")
V = {api_app.CLIENT_VERSION_HEADER: str(api_app.MIN_CLIENT_VERSION)}


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "spark_home"
    h.mkdir()
    monkeypatch.setenv("SPARK_HOME", str(h))
    monkeypatch.setenv("SPARK_SETTINGS_FILE", str(h / "settings.json"))
    return h


@pytest.fixture
def token(home):
    return credentials.device_token()


def _auth(tok):
    return {"Authorization": f"Bearer {tok}"}


def _err(resp):
    body = json.loads(resp.get_data(as_text=True) if hasattr(resp, "get_data") else resp)
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message"}
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]
    return body["error"]["code"]


def _device_client(api=None):
    return Client(device.wsgi_app(api))


# ---------------------------------------------------------------- 真的 TLS 服务

@pytest.fixture
def tls_server(home, token):
    srv = device.make_server("127.0.0.1", 0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    t.join(5)


def _client_ctx():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE   # 手机按指纹认证书；这里另外核对指纹
    return ctx


def _https(srv, method, path, headers=None, body=None):
    c = http.client.HTTPSConnection("127.0.0.1", srv.server_port, context=_client_ctx(), timeout=10)
    try:
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        return r.status, dict(r.getheaders()), r.read()
    finally:
        c.close()


@needs_openssl
def test_TLS服务_带令牌能访问health和info(tls_server, token):
    status, _, body = _https(tls_server, "GET", "/api/v1/health", _auth(token))
    assert status == 200 and json.loads(body) == {"ok": True}
    status, _, body = _https(tls_server, "GET", "/api/v1/info", _auth(token))
    assert status == 200 and json.loads(body)["format_version"] == api_app.FORMAT_VERSION


LEGACY_PATHS = ["/", "/summit/", "/summit/api/env", "/notes/", "/read/", "/review/", "/api/apps",
                "/api/settings", "/api/activity", "/static/index.html", "/settings", "/api/v2/health",
                "/apiv1/health", "/api/v1health"]


@needs_openssl
def test_TLS服务_旧接口一律404(tls_server, token):
    for path in LEGACY_PATHS:
        for method in ("GET", "POST"):
            status, _, body = _https(tls_server, method, path, _auth(token))
            assert status == 404, (method, path)
            assert _err(body) == "not_found"


@needs_openssl
def test_TLS服务_不加密的连接被拒(tls_server):
    c = http.client.HTTPConnection("127.0.0.1", tls_server.server_port, timeout=10)
    with pytest.raises((ConnectionError, http.client.HTTPException, OSError)):
        c.request("GET", "/api/v1/health")
        c.getresponse()
    c.close()
    # 拒掉以后服务照常可用
    status, _, _ = _https(tls_server, "GET", "/api/v1/health", _auth(credentials.device_token()))
    assert status == 200


@needs_openssl
def test_TLS服务_只连不握手不会卡住别的连接(tls_server, token):
    idle = socket.create_connection(("127.0.0.1", tls_server.server_port), timeout=5)
    try:
        status, _, _ = _https(tls_server, "GET", "/api/v1/health", _auth(token))
        assert status == 200
    finally:
        idle.close()


def _start(srv):
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return t


def _stop(srv, t):
    srv.shutdown()
    srv.server_close()
    t.join(5)


def _closed_within(sock, seconds):
    """在 seconds 秒内被服务端断开返回 True。"""
    sock.settimeout(seconds)
    try:
        return sock.recv(100) == b""
    except socket.timeout:
        return False
    except (OSError, ssl.SSLError):
        return True


@needs_openssl
def test_TLS服务_并发连接有上限_超出的立刻关掉(home, token):
    srv = device.make_server("127.0.0.1", 0, max_connections=4, header_deadline=30)
    t = _start(srv)
    time.sleep(0.3)
    base = threading.active_count()
    socks = [socket.create_connection(("127.0.0.1", srv.server_port), timeout=5) for _ in range(12)]
    try:
        time.sleep(1.0)
        assert threading.active_count() <= base + 4
        closed = sum(_closed_within(s, 0.5) for s in socks)
        assert closed >= 8
    finally:
        for s in socks:
            s.close()
    # 慢连接放掉以后名额收回，正常请求照常
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and threading.active_count() > base:
        time.sleep(0.1)
    try:
        assert _https(srv, "GET", "/api/v1/health", _auth(token))[0] == 200
    finally:
        _stop(srv, t)


@needs_openssl
def test_TLS服务_慢速补字节的连接到整体时限被断开(home, token):
    srv = device.make_server("127.0.0.1", 0, header_deadline=1.0)
    t = _start(srv)
    raw = socket.create_connection(("127.0.0.1", srv.server_port), timeout=5)
    s = _client_ctx().wrap_socket(raw)
    s.sendall(b"GET /api/v1/health HTTP/1.1\r\n")
    stop = threading.Event()

    def drip():   # 每 0.3 秒补 1 字节，远小于单次读的超时
        while not stop.wait(0.3):
            try:
                s.sendall(b"X")
            except (OSError, ssl.SSLError):
                return
    dt = threading.Thread(target=drip, daemon=True)
    dt.start()
    started = time.monotonic()
    try:
        assert _closed_within(s, 6)
        assert time.monotonic() - started < 4
    finally:
        stop.set()
        dt.join(2)
        s.close()
        _stop(srv, t)


@needs_openssl
def test_TLS服务_只连不握手的连接到整体时限被断开(home):
    srv = device.make_server("127.0.0.1", 0, header_deadline=1.0)
    t = _start(srv)
    raw = socket.create_connection(("127.0.0.1", srv.server_port), timeout=5)
    started = time.monotonic()
    try:
        assert _closed_within(raw, 6)
        assert time.monotonic() - started < 4   # 单次读的超时是 10 秒，这里靠整体时限
    finally:
        raw.close()
        _stop(srv, t)


@needs_openssl
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic x"}])
def test_TLS服务_没令牌或错令牌401(tls_server, headers):
    status, hdrs, body = _https(tls_server, "GET", "/api/v1/health", headers)
    assert status == 401
    assert _err(body) == "unauthorized"
    assert hdrs.get("WWW-Authenticate", "").startswith("Bearer")


@needs_openssl
def test_TLS服务_出示的证书就是指纹对应的那份(tls_server):
    import hashlib
    with socket.create_connection(("127.0.0.1", tls_server.server_port), timeout=5) as raw:
        with _client_ctx().wrap_socket(raw) as s:
            der = s.getpeercert(binary_form=True)
            assert s.version() in ("TLSv1.2", "TLSv1.3")
    assert hashlib.sha256(der).hexdigest() == credentials.fingerprint()


@needs_openssl
def test_TLS服务_令牌不出现在日志和响应里(tls_server, token, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    seen = []
    for method, path in [("GET", "/api/v1/health"), ("GET", "/api/v1/info"), ("GET", "/api/v1/nope"),
                         ("GET", "/summit/"), ("POST", "/api/v1/health")]:
        for headers in (_auth(token), {}, {"Authorization": f"Bearer {token}x"}):
            status, hdrs, body = _https(tls_server, method, path, headers)
            seen.append(json.dumps(hdrs) + body.decode("utf-8", "replace"))
    out, err = capfd.readouterr()
    assert all(token not in s for s in seen)
    assert token not in out and token not in err
    assert token not in caplog.text
    # 设置文件里也没有令牌
    settings.save({"device_entry": {"enabled": True}})
    with open(settings.settings_path(), encoding="utf-8") as f:
        assert token not in f.read()


# ---------------------------------------------------------------- 设备入口：路由和鉴权

@pytest.mark.parametrize("path", LEGACY_PATHS)
def test_设备入口_旧接口404_不带令牌也一样(home, token, path):
    c = _device_client()
    for headers in (_auth(token), {}):
        r = c.get(path, headers=headers)
        assert r.status_code == 404 and _err(r) == "not_found"


@pytest.mark.parametrize("path", ["/api/v1/health", "/api/v1/info", "/api/v1/nope", "/api/v1"])
def test_设备入口_api_v1下面都要令牌(home, token, path):
    c = _device_client()
    r = c.get(path)
    assert r.status_code == 401 and _err(r) == "unauthorized"


@pytest.mark.parametrize("auth", [None, "", "Bearer", "Bearer ", "bearer wrong", "Token {t}", "{t}",
                                  "Bearer {t}x", "Bearer x{t}", "Basic {t}"])
def test_设备入口_各种不对的令牌都401(home, token, auth):
    c = _device_client()
    headers = {} if auth is None else {"Authorization": auth.format(t=token)}
    r = c.get("/api/v1/health", headers=headers)
    assert r.status_code == 401 and _err(r) == "unauthorized"


def test_设备入口_对令牌200_bearer不分大小写(home, token):
    c = _device_client()
    assert c.get("/api/v1/health", headers=_auth(token)).status_code == 200
    assert c.get("/api/v1/health", headers={"Authorization": f"bearer {token}"}).status_code == 200


def test_设备入口_没有令牌文件时一律401(home):
    assert not os.path.exists(credentials.token_path())
    r = _device_client().get("/api/v1/health", headers={"Authorization": "Bearer "})
    assert r.status_code == 401
    # 鉴权不会顺手生成令牌
    assert not os.path.exists(credentials.token_path())


def test_设备入口_换令牌后旧令牌失效(home, token):
    new = credentials.rotate_token()
    assert new != token
    c = _device_client()
    assert c.get("/api/v1/health", headers=_auth(token)).status_code == 401
    assert c.get("/api/v1/health", headers=_auth(new)).status_code == 200
    assert stat.S_IMODE(os.stat(credentials.token_path()).st_mode) == 0o600


def test_令牌比对用compare_digest(home, token, monkeypatch):
    import hmac
    calls = []
    real = hmac.compare_digest
    monkeypatch.setattr(credentials.hmac, "compare_digest", lambda a, b: calls.append(1) or real(a, b))
    assert credentials.token_matches(token)
    assert not credentials.token_matches(token + "x")
    assert len(calls) == 2


def test_info和health不返回令牌_路径_用户信息(home, token):
    c = _device_client()
    for path in ("/api/v1/health", "/api/v1/info"):
        r = c.get(path, headers=_auth(token))
        text = r.get_data(as_text=True)
        assert token not in text
        assert str(home) not in text and os.path.expanduser("~") not in text
        assert token not in json.dumps(dict(r.headers))
    info = c.get("/api/v1/info", headers=_auth(token)).get_json()
    assert set(info) == {"server", "server_version", "format_version", "min_client_version", "entry"}
    assert info["entry"] == "device" and info["server"] == "Spark"


# ---------------------------------------------------------------- 本机入口

@pytest.fixture(scope="module")
def local_client():
    import spark
    return Client(spark.application)


def test_本机入口_挂了api_v1_不要令牌(local_client):
    r = local_client.get("/api/v1/health", headers={"Host": "127.0.0.1:8760"})
    assert r.status_code == 200 and r.get_json() == {"ok": True}
    assert local_client.get("/api/v1/info", headers={"Host": "localhost:8760"}).get_json()["entry"] == "local"


def test_本机入口_旧接口照常在(local_client):
    assert local_client.get("/api/apps", headers={"Host": "127.0.0.1:8760"}).status_code == 200


@pytest.mark.parametrize("host", ["evil.example:8760", "127.0.0.1.nip.io:8760", "localhost.:8760",
                                  "[::ffff:127.0.0.1]:8760", "192.168.1.5:8760"])
def test_本机入口_来源检查对api_v1同样生效(local_client, host):
    r = local_client.get("/api/v1/health", headers={"Host": host})
    assert r.status_code == 403 and _err(r) == "forbidden_origin"


def test_本机入口_跨站写请求被拒():
    app = api_app.create_app(api_app.LOCAL)
    app.add_url_rule("/w", "w", lambda: {"ok": True}, methods=["POST"])
    c = app.test_client()
    h = {"Host": "127.0.0.1:8760", "Idempotency-Key": "k1", **V}
    r = c.post("/w", headers={**h, "Origin": "https://evil.example"})
    assert r.status_code == 403 and _err(r) == "forbidden_origin"
    assert c.post("/w", headers={**h, "Origin": "http://127.0.0.1:8760"}).status_code == 200


def test_本机入口_带了令牌也不看(local_client):
    r = local_client.get("/api/v1/health", headers={"Host": "127.0.0.1:8760", "Authorization": "Bearer wrong"})
    assert r.status_code == 200


def test_api_v1响应带安全头和格式版本(local_client):
    r = local_client.get("/api/v1/info", headers={"Host": "127.0.0.1:8760"})
    assert r.headers["X-Spark-Format-Version"] == str(api_app.FORMAT_VERSION)
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Cache-Control"] == "no-store"
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]


# ---------------------------------------------------------------- 统一错误格式

def _local_app():
    app = api_app.create_app(api_app.LOCAL)
    c = app.test_client()
    return app, c


H = {"Host": "127.0.0.1:8760"}


def test_错误格式_404_405_500_ApiError():
    app, c = _local_app()

    def boom():
        raise RuntimeError("secret detail /Users/x")

    def api_err():
        raise ApiError(418, "teapot", "我是茶壶")
    app.add_url_rule("/boom", "boom", boom)
    app.add_url_rule("/api_err", "api_err", api_err)

    r = c.get("/nope", headers=H)
    assert r.status_code == 404 and _err(r) == "not_found"
    r = c.post("/health", headers={**H, **V, "Idempotency-Key": "k"})
    assert r.status_code == 405 and _err(r) == "method_not_allowed"
    r = c.get("/boom", headers=H)
    assert r.status_code == 500 and _err(r) == "internal_error"
    assert "secret detail" not in r.get_data(as_text=True)
    r = c.get("/api_err", headers=H)
    assert r.status_code == 418 and _err(r) == "teapot"
    assert r.get_json()["error"]["message"] == "我是茶壶"


# ---------------------------------------------------------------- 版本协商

def _write_app(counter=None):
    app, c = _local_app()
    counter = counter if counter is not None else []

    def write():
        from flask import request
        counter.append(request.get_data())
        return {"n": len(counter)}, 201
    app.add_url_rule("/w", "w", write, methods=["POST", "PUT", "PATCH", "DELETE"])
    app.add_url_rule("/r", "r", lambda: {"ok": True})
    return app, c, counter


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_版本_写请求没带版本或版本过低回409(method):
    _, c, counter = _write_app()
    for extra in ({}, {api_app.CLIENT_VERSION_HEADER: "0"}):
        r = c.open("/w", method=method, headers={**H, "Idempotency-Key": "k", **extra})
        assert r.status_code == 409 and _err(r) == "client_too_old"
        assert "升级" in r.get_json()["error"]["message"]
    assert counter == []


def test_版本_最低版本提高后旧客户端的写请求409_读请求照常(monkeypatch):
    monkeypatch.setattr(api_app, "MIN_CLIENT_VERSION", 3)
    _, c, counter = _write_app()
    old = {api_app.CLIENT_VERSION_HEADER: "2"}
    r = c.post("/w", headers={**H, **old, "Idempotency-Key": "k"})
    assert r.status_code == 409 and _err(r) == "client_too_old"
    assert c.get("/r", headers={**H, **old}).status_code == 200
    r = c.post("/w", headers={**H, api_app.CLIENT_VERSION_HEADER: "3", "Idempotency-Key": "k"})
    assert r.status_code == 201 and len(counter) == 1


def test_版本_读请求可以不带版本():
    _, c, _ = _write_app()
    assert c.get("/r", headers=H).status_code == 200


@pytest.mark.parametrize("bad", ["abc", "-1", "1.0", "", " ", "1e3", "9999999999"])
def test_版本_写法不对回400(bad):
    _, c, counter = _write_app()
    for method in ("GET", "POST"):
        r = c.open("/r" if method == "GET" else "/w", method=method,
                   headers={**H, api_app.CLIENT_VERSION_HEADER: bad, "Idempotency-Key": "k"})
        assert r.status_code == 400 and _err(r) == "bad_client_version"
    assert counter == []


def test_版本_设备入口也一样(home, token):
    api = api_app.create_app(api_app.DEVICE)
    api.add_url_rule("/w", "w", lambda: {"ok": True}, methods=["POST"])
    c = _device_client(api)
    r = c.post("/api/v1/w", headers={**_auth(token), "Idempotency-Key": "k"})
    assert r.status_code == 409 and _err(r) == "client_too_old"
    # 鉴权在版本之前：没令牌先 401
    assert c.post("/api/v1/w", headers={"Idempotency-Key": "k"}).status_code == 401
    assert c.post("/api/v1/w", headers={**_auth(token), **V, "Idempotency-Key": "k"}).status_code == 200


# ---------------------------------------------------------------- Idempotency-Key

def test_幂等_同一个键重复提交只执行一次():
    _, c, counter = _write_app()
    h = {**H, **V, "Idempotency-Key": "abc-123"}
    r1 = c.post("/w", headers=h, data=b'{"x":1}', content_type="application/json")
    r2 = c.post("/w", headers=h, data=b'{"x":1}', content_type="application/json")
    assert len(counter) == 1
    assert r1.status_code == r2.status_code == 201
    assert r1.get_data() == r2.get_data()
    assert r2.headers.get("Idempotency-Replayed") == "true"
    assert r2.headers["Content-Type"] == r1.headers["Content-Type"]
    # 换一个键就再执行一次
    c.post("/w", headers={**h, "Idempotency-Key": "abc-124"}, data=b'{"x":1}')
    assert len(counter) == 2


def test_幂等_同一个键换了请求内容回422():
    _, c, counter = _write_app()
    h = {**H, **V, "Idempotency-Key": "k"}
    c.post("/w", headers=h, data=b"a")
    r = c.post("/w", headers=h, data=b"b")
    assert r.status_code == 422 and _err(r) == "idempotency_key_reused"
    r = c.put("/w", headers=h, data=b"a")
    assert r.status_code == 422
    assert len(counter) == 1


@pytest.mark.parametrize("key", [None, "", "有中文", "a b", "x" * 201])
def test_幂等_写请求没带键或键不合规回400(key):
    _, c, counter = _write_app()
    h = {**H, **V}
    if key is not None:
        h["Idempotency-Key"] = key
    r = c.post("/w", headers=h)
    assert r.status_code == 400 and _err(r) in ("idempotency_key_required", "bad_idempotency_key")
    assert counter == []


def test_幂等_读请求不要键():
    _, c, _ = _write_app()
    assert c.get("/r", headers=H).status_code == 200


@pytest.mark.parametrize("status", [408, 409, 423, 425, 429])
def test_幂等_暂时性结果不记_同一个键可以重试(status):
    app, c = _local_app()
    calls = []

    def busy():
        calls.append(1)
        return ({"error": {"code": "busy", "message": "忙"}}, status) if len(calls) == 1 else ({"ok": True}, 201)
    app.add_url_rule("/b", "b", busy, methods=["POST"])
    h = {**H, **V, "Idempotency-Key": "k"}
    assert c.post("/b", headers=h).status_code == status
    r = c.post("/b", headers=h)
    assert r.status_code == 201 and "Idempotency-Replayed" not in r.headers
    assert c.post("/b", headers=h).headers.get("Idempotency-Replayed") == "true"
    assert len(calls) == 2


def test_幂等_400这类确定的结果照常记():
    app, c = _local_app()
    calls = []

    def bad():
        calls.append(1)
        return {"error": {"code": "x", "message": "x"}}, 400
    app.add_url_rule("/x", "x", bad, methods=["POST"])
    h = {**H, **V, "Idempotency-Key": "k"}
    c.post("/x", headers=h)
    assert c.post("/x", headers=h).headers.get("Idempotency-Replayed") == "true"
    assert len(calls) == 1


def test_幂等_执行出错5xx后同一个键可以重试():
    app, c = _local_app()
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("first time fails")
        return {"ok": True}
    app.add_url_rule("/f", "f", flaky, methods=["POST"])
    h = {**H, **V, "Idempotency-Key": "k"}
    assert c.post("/f", headers=h).status_code == 500
    assert c.post("/f", headers=h).status_code == 200
    assert c.post("/f", headers=h).headers.get("Idempotency-Replayed") == "true"
    assert len(calls) == 2


def test_幂等_同一个键还在执行时再来回409():
    app, c = _local_app()
    entered, release = threading.Event(), threading.Event()
    calls = []

    def slow():
        calls.append(1)
        entered.set()
        release.wait(10)
        return {"ok": True}
    app.add_url_rule("/s", "s", slow, methods=["POST"])
    h = {**H, **V, "Idempotency-Key": "k"}
    results = []
    t = threading.Thread(target=lambda: results.append(app.test_client().post("/s", headers=h).status_code))
    t.start()
    assert entered.wait(10)
    r = c.post("/s", headers=h)
    release.set()
    t.join(10)
    assert r.status_code == 409 and _err(r) == "idempotency_in_progress"
    assert results == [200] and len(calls) == 1


def test_幂等_存储过期后同一个键重新执行():
    now = [1000.0]
    store = IdempotencyStore(ttl=60, clock=lambda: now[0])
    assert store.begin("k", "fp")[0] == "new"
    store.finish("k", "fp", 200, [], b"x")
    assert store.begin("k", "fp")[0] == "done"
    now[0] += 61
    assert store.begin("k", "fp")[0] == "new"


def test_幂等_存储有上限_执行中的不丢():
    store = IdempotencyStore(max_entries=3)
    store.begin("p", "fp")                       # 执行中
    for k in ("a", "b", "c", "d"):
        assert store.begin(k, "fp")[0] == "new"
        store.finish(k, "fp", 200, [], b"")
    assert len(store) <= 3
    assert store.begin("p", "fp")[0] == "pending"


def test_幂等_每个应用一份存储_设备入口也生效(home, token):
    counter = []
    api = api_app.create_app(api_app.DEVICE)

    def w():
        counter.append(1)
        return {"n": len(counter)}
    api.add_url_rule("/w", "w", w, methods=["POST"])
    c = _device_client(api)
    h = {**_auth(token), **V, "Idempotency-Key": "k"}
    assert c.post("/api/v1/w", headers=h).get_json() == {"n": 1}
    assert c.post("/api/v1/w", headers=h).get_json() == {"n": 1}
    assert counter == [1]


# ---------------------------------------------------------------- 路径沙箱

@pytest.fixture
def vault(tmp_path):
    root = tmp_path / "vault"
    (root / "Spark" / "sub").mkdir(parents=True)
    (root / "Spark" / "sub" / "a.md").write_text("x")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("s")
    os.symlink(outside, root / "escape_dir")
    os.symlink(outside / "secret.md", root / "Spark" / "escape_file.md")
    os.symlink(root / "Spark" / "sub", root / "inside_link")
    os.symlink("../../outside", root / "Spark" / "rel_escape")
    return root


@pytest.mark.parametrize("rel", [
    "", None, 123, b"Spark/a.md",
    "/etc/passwd", "//etc/passwd", "/", "~/x", "~", "C:/Windows", "c:x", "C:\\x",
    "..", "../x", "Spark/../../x", "Spark/..", "a/./b", ".", "./a", "a/.",
    "a//b", "a/", "Spark/sub/",
    "Spark\\..\\..\\x", "a\\b",
    "a\x00b", "a\nb", "a\tb", "a\x7fb",
    "x" * 1025,
])
def test_沙箱_写法不对一律拒绝(vault, rel):
    with pytest.raises(ApiError) as e:
        sandbox.resolve(str(vault), rel)
    assert e.value.status == 400 and e.value.code == "bad_path"


@pytest.mark.parametrize("rel", [".obsidian", ".obsidian/plugins/x/main.js", ".git/hooks/pre-commit", ".trash/a.md",
                                 "Spark/.hidden.md", "Spark/sub/.DS_Store", "..hidden", "...", ".a/b", "a/.b/c"])
def test_沙箱_点开头的段一律拒绝(vault, rel):
    with pytest.raises(ApiError) as e:
        sandbox.resolve(str(vault), rel)
    assert e.value.code == "bad_path"


@pytest.mark.parametrize("rel", ["escape_dir", "escape_dir/secret.md", "Spark/escape_file.md",
                                 "Spark/rel_escape", "Spark/rel_escape/secret.md", "escape_dir/new.md"])
def test_沙箱_符号链接逃逸被拒(vault, rel):
    with pytest.raises(ApiError) as e:
        sandbox.resolve(str(vault), rel)
    assert e.value.code == "bad_path"


@pytest.mark.parametrize("rel", ["Spark", "Spark/sub/a.md", "Spark/sub/new.md", "新建/文件 名.md",
                                 "inside_link/a.md", "a..b", "a.", "Spark/x.md.bak"])
def test_沙箱_库内路径放行_返回库内的绝对路径(vault, rel):
    out = sandbox.resolve(str(vault), rel)
    root = os.path.realpath(vault)
    assert os.path.isabs(out)
    assert out.startswith(root + os.sep)


def test_沙箱_根目录本身是符号链接也行(vault, tmp_path):
    link = tmp_path / "vault_link"
    os.symlink(vault, link)
    out = sandbox.resolve(str(link), "Spark/sub/a.md")
    assert out == os.path.join(os.path.realpath(vault), "Spark", "sub", "a.md")


def test_沙箱_兄弟目录前缀相同也算越界(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    sib = tmp_path / "vault2"
    sib.mkdir()
    os.symlink(sib, root / "s")
    with pytest.raises(ApiError):
        sandbox.resolve(str(root), "s/x")


def test_沙箱_按设置的笔记库(vault, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(vault))
    assert sandbox.vault_path("Spark/sub/a.md").endswith(os.path.join("Spark", "sub", "a.md"))
    with pytest.raises(ApiError):
        sandbox.vault_path("../x")


# ---------------------------------------------------------------- 令牌、证书、开关

def test_令牌_首次生成_以后不变_权限0600(home):
    assert not os.path.exists(credentials.token_path())
    t1 = credentials.device_token()
    t2 = credentials.device_token()
    assert t1 == t2 and len(t1) >= 43
    assert stat.S_IMODE(os.stat(credentials.token_path()).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(credentials.entry_dir()).st_mode) == 0o700
    assert os.path.realpath(credentials.token_path()).startswith(os.path.realpath(home))


def test_令牌_文件权限被放宽后读取时收回0600(home):
    credentials.device_token()
    os.chmod(credentials.token_path(), 0o644)
    credentials.device_token()
    assert stat.S_IMODE(os.stat(credentials.token_path()).st_mode) == 0o600


def test_令牌_并发首次生成只有一份(home):
    out = []
    ts = [threading.Thread(target=lambda: out.append(credentials.device_token())) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(set(out)) == 1
    assert [n for n in os.listdir(credentials.entry_dir()) if n.startswith(".")] == []


@needs_openssl
def test_证书_首次生成_私钥0600_指纹稳定_跟openssl算的一致(home):
    cert, key = credentials.ensure_certificate()
    assert stat.S_IMODE(os.stat(key).st_mode) == 0o600
    assert os.path.realpath(key).startswith(os.path.realpath(home))
    fp = credentials.fingerprint()
    assert len(fp) == 64 and fp == fp.lower()
    assert credentials.ensure_certificate() == (cert, key)
    assert credentials.fingerprint() == fp
    out = subprocess.run(["openssl", "x509", "-in", cert, "-noout", "-fingerprint", "-sha256"],
                         capture_output=True, text=True, check=True).stdout
    assert out.strip().split("=", 1)[1].replace(":", "").lower() == fp
    assert [n for n in os.listdir(credentials.entry_dir()) if n.startswith(".")] == []


def test_证书_没有openssl时报清楚的错(home, monkeypatch):
    monkeypatch.setattr(credentials.shutil, "which", lambda _n: None)
    with pytest.raises(credentials.CertError):
        credentials.ensure_certificate()


def test_设备入口默认不开(home, monkeypatch):
    assert settings.builtin()["device_entry"] == {"enabled": False}
    assert settings.load()["device_entry"]["enabled"] is False
    assert device.enabled() is False
    made = []
    monkeypatch.setattr(device, "make_server", lambda *a, **k: made.append(1))
    assert device.start() is None
    assert made == []
    # 没开时不生成令牌和证书
    assert not os.path.exists(credentials.entry_dir())


def test_设备入口开关_能存能读_类型不对报错(home):
    settings.save({"device_entry": {"enabled": True}})
    assert device.enabled() is True
    with pytest.raises(settings.SettingsError):
        settings.validate({"device_entry": {"enabled": "yes"}})
    with pytest.raises(settings.SettingsError):
        settings.validate({"device_entry": {"port": 1}})
    assert settings.describe()["fields"]["device_entry.enabled"]["value"] is True


def test_设备入口_端口和监听地址(monkeypatch):
    monkeypatch.delenv(device.PORT_ENV, raising=False)
    monkeypatch.delenv(device.HOST_ENV, raising=False)
    assert device.port() == device.DEFAULT_PORT != 8760
    assert device.host() == "0.0.0.0"
    monkeypatch.setenv(device.PORT_ENV, "9999")
    assert device.port() == 9999
    monkeypatch.delenv(device.PORT_ENV)
    assert device.DEFAULT_PORT == 8770 and device.port() == 8770


# ---------------------------------------------------------------- 来源过滤（只放行局域网和本机）

LAN_IPS = ["10.0.0.1", "10.255.255.255", "172.16.0.1", "172.31.255.254", "192.168.1.5", "169.254.10.20",
           "127.0.0.1", "127.8.9.10", "fc00::1", "fd12:3456::1", "fe80::1", "fe80::1%en0", "::1",
           "::ffff:192.168.1.5", "::ffff:10.1.2.3", "::ffff:127.0.0.1"]
PUBLIC_IPS = ["8.8.8.8", "1.1.1.1", "172.15.255.255", "172.32.0.1", "192.169.0.1", "11.0.0.1", "100.64.0.1",
              "0.0.0.0", "255.255.255.255", "224.0.0.1",
              "2001:4860::8888", "2001:4860:4860::8888", "::", "ff02::1", "fec0::1",
              "::ffff:8.8.8.8", "::ffff:172.32.0.1", "", "not-an-ip", None, 12345]


@pytest.mark.parametrize("ip", LAN_IPS)
def test_来源过滤_局域网和本机放行(ip):
    assert device.is_lan_address(ip) is True


@pytest.mark.parametrize("ip", PUBLIC_IPS)
def test_来源过滤_公网和写法不对的拒绝(ip):
    assert device.is_lan_address(ip) is False


def test_来源过滤_IPv4映射的IPv6按IPv4判断():
    assert device.is_lan_address("::ffff:192.168.0.9") is device.is_lan_address("192.168.0.9") is True
    assert device.is_lan_address("::ffff:8.8.4.4") is device.is_lan_address("8.8.4.4") is False


@needs_openssl
@pytest.mark.parametrize("addr", [("8.8.8.8", 5555), ("2001:4860::8888", 5555, 0, 0), ("::ffff:8.8.8.8", 1, 0, 0)])
def test_来源过滤_服务器的判定_公网被拒(home, token, addr):
    srv = device.make_server("127.0.0.1", 0)
    try:
        assert srv.verify_request(None, addr) is False
        assert srv.verify_request(None, ("192.168.1.2", 5555)) is True
        assert srv.verify_request(None, ("fe80::2", 5555, 0, 3)) is True
    finally:
        srv.server_close()


@needs_openssl
def test_来源过滤_真实TLS服务_本机放行(tls_server, token):
    status, _, _ = _https(tls_server, "GET", "/api/v1/health", _auth(token))
    assert status == 200


@needs_openssl
def test_来源过滤_被拒的连接握手前关掉_不占名额(home, token, monkeypatch):
    """把 127.0.0.1 当成公网地址：连接要在握手前被关掉，名额一次都不占，也不起线程。"""
    srv = device.make_server("127.0.0.1", 0, max_connections=1, header_deadline=30)
    acquired = []
    real_acquire = srv._slots.acquire

    def spy(*a, **k):
        acquired.append(1)
        return real_acquire(*a, **k)
    monkeypatch.setattr(srv._slots, "acquire", spy)
    monkeypatch.setattr(device, "is_lan_address", lambda ip: False)
    t = _start(srv)
    time.sleep(0.3)
    base = threading.active_count()
    socks = [socket.create_connection(("127.0.0.1", srv.server_port), timeout=5) for _ in range(5)]
    try:
        assert all(_closed_within(s, 2) for s in socks)
        assert acquired == []
        assert threading.active_count() <= base
    finally:
        for s in socks:
            s.close()
    # 恢复判定后，唯一的名额还在，正常请求照常
    monkeypatch.setattr(device, "is_lan_address", lambda ip: True)
    try:
        assert _https(srv, "GET", "/api/v1/health", _auth(token))[0] == 200
        assert len(acquired) == 1
    finally:
        _stop(srv, t)


# ---------------------------------------------------------------- 端口被占

@pytest.fixture
def fresh_status(monkeypatch):
    monkeypatch.setattr(device, "_status", {"state": "off", "error": "", "port": None})
    monkeypatch.setattr(device, "_server", None)


@needs_openssl
def test_端口被占_设备入口不起_有日志_不抛错(home, token, fresh_status, monkeypatch, capfd):
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen(1)
    p = busy.getsockname()[1]
    monkeypatch.setenv(device.HOST_ENV, "127.0.0.1")
    monkeypatch.setenv(device.PORT_ENV, str(p))
    try:
        assert device.start(force=True) is None
    finally:
        busy.close()
    err = capfd.readouterr().err
    assert f"监听 127.0.0.1:{p} 失败：端口 {p} 被占用" in err and "主服务照常运行" in err
    st = device.status()
    assert st["state"] == "failed" and st["port"] == p and "被占用" in st["error"]
    assert device._server is None


def test_设备入口_意外错误也不抛(home, fresh_status, monkeypatch, capfd):
    def boom(*a, **k):
        raise RuntimeError("意外")
    monkeypatch.setattr(device, "make_server", boom)
    monkeypatch.setenv(device.PORT_ENV, "1")
    assert device.start(force=True) is None
    assert device.status()["state"] == "failed"
    assert "设备入口没启动" in capfd.readouterr().err


@needs_openssl
def test_证书指纹读失败_记进状态_不抛(home, token, fresh_status, monkeypatch, capfd):
    monkeypatch.setenv(device.HOST_ENV, "127.0.0.1")
    monkeypatch.setenv(device.PORT_ENV, "0")

    def bad(*a, **k):
        raise OSError(5, "读不出来")
    monkeypatch.setattr(credentials, "fingerprint", bad)
    assert device.start(force=True) is None
    st = device._status
    assert st["state"] == "failed" and "读不出来" in st["error"]
    assert device._server is None
    assert "设备入口没启动" in capfd.readouterr().err


@needs_openssl
def test_证书指纹抛CertError_已建的服务器被关掉(home, token, fresh_status, monkeypatch, capfd):
    monkeypatch.setenv(device.HOST_ENV, "127.0.0.1")
    monkeypatch.setenv(device.PORT_ENV, "0")
    made = []
    real = device.make_server

    def spy(*a, **k):
        srv = real(*a, **k)
        made.append(srv)
        return srv
    monkeypatch.setattr(device, "make_server", spy)

    def bad(*a, **k):
        raise credentials.CertError("证书坏了")
    monkeypatch.setattr(credentials, "fingerprint", bad)
    assert device.start(force=True) is None
    assert len(made) == 1 and made[0].socket.fileno() == -1   # 监听套接字已关
    assert device._status["state"] == "failed" and "证书坏了" in device._status["error"]


@needs_openssl
def test_dup失败_请求套接字被关_槽位释放(home, token, monkeypatch):
    srv = device.make_server("127.0.0.1", 0)
    a, b = socket.socketpair()
    try:
        def no_fd(fd):
            raise OSError(errno.EMFILE, "Too many open files")
        monkeypatch.setattr(device.os, "dup", no_fd)
        assert srv._slots.acquire(blocking=False)
        srv.process_request_thread(a, ("127.0.0.1", 1))   # 不抛
        assert a.fileno() == -1
        assert srv._slots.acquire(blocking=False)   # 槽位已还
        srv._slots.release()
    finally:
        a.close()
        b.close()
        srv.server_close()


@needs_openssl
def test_端口被占_真的调spark_main_主服务照常启动(home, fresh_status, monkeypatch, capfd):
    """设备入口打开、端口被占：spark.main() 不抛，照样走到 run_simple。阻塞和后台启动项都换成替身。"""
    import atexit
    import signal as signal_mod

    import spark
    noop = lambda *a, **k: None   # noqa: E731
    monkeypatch.setenv("SPARK_NO_BROWSER", "1")
    from spark_server import server
    monkeypatch.setattr(server, "_start_vault_events", noop)
    monkeypatch.setattr(spark.model_catalog, "start_background_refresh", noop)
    monkeypatch.setattr(spark.remote_tasks, "start", noop)
    monkeypatch.setattr(spark.cable_sync, "configure", noop)
    monkeypatch.setattr(spark.cable_sync, "start_auto", noop)
    monkeypatch.setattr(spark.cleanup, "start_auto", noop)
    monkeypatch.setattr(spark.search_index, "start_background_refresh", noop)
    monkeypatch.setattr(spark.related_store, "refresh_async", noop)
    from core.services import covers as covers_service
    monkeypatch.setattr(covers_service, "start_background_refresh", noop)
    monkeypatch.setattr(atexit, "register", noop)
    monkeypatch.setattr(signal_mod, "signal", noop)
    ran = []
    monkeypatch.setattr(server, "run_simple", lambda host, port, *a, **k: ran.append((host, port)))
    assert spark.device_entry is device

    settings.save({"device_entry": {"enabled": True}})
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen(1)
    p = busy.getsockname()[1]
    monkeypatch.setenv(device.HOST_ENV, "127.0.0.1")
    monkeypatch.setenv(device.PORT_ENV, str(p))
    try:
        spark.main()
    finally:
        busy.close()
    assert ran == [("127.0.0.1", spark.PORT)]
    assert device._status["state"] == "failed" and device._server is None
    assert f"端口 {p} 被占用" in capfd.readouterr().err


def test_端口被占_主服务的调用点有兜底():
    from spark_server import server   # D5：启动流程从 spark.py 搬到 spark_server/server.run
    src = open(server.__file__, encoding="utf-8").read()
    i = src.index("            device_entry.start()")
    assert src[i - 20:i].strip().endswith("try:")
    assert "except (Exception, SystemExit)" in src[i:i + 200]


@needs_openssl
def test_端口被占_make_server抛BindError_不是SystemExit(home, token):
    """werkzeug 绑定失败时会 sys.exit(1)；设备入口要把它换成普通异常，不能带走整个进程。"""
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen(1)
    try:
        with pytest.raises(device.BindError) as ei:
            device.make_server("127.0.0.1", busy.getsockname()[1])
        assert ei.value.errno == errno.EADDRINUSE
    finally:
        busy.close()


# ---------------------------------------------------------------- 设置页开关

def test_设置接口_开关能存能读回_没有令牌和私钥(home, token, fresh_status):
    import spark
    c = Client(spark.application)
    h = {"Host": "127.0.0.1:8760"}
    d = c.get("/api/settings", headers=h).get_json()
    assert d["fields"]["device_entry.enabled"]["value"] is False
    assert d["device_entry_status"]["state"] == "off"
    r = c.post("/api/settings", headers={**h, "Origin": "http://127.0.0.1:8760"},
               json={"settings": {"device_entry": {"enabled": True}}})
    assert r.status_code == 200, r.get_json()
    d = r.get_json()
    assert d["settings"]["device_entry"]["enabled"] is True
    assert c.get("/api/settings", headers=h).get_json()["fields"]["device_entry.enabled"]["saved"] is True
    assert settings.load()["device_entry"]["enabled"] is True
    for raw in (r.get_data(as_text=True), c.get("/api/settings", headers=h).get_data(as_text=True)):
        assert token not in raw
        assert "PRIVATE KEY" not in raw
    assert set(d["device_entry_status"]) == {"state", "error", "port", "fingerprint"}
    # 关掉也能存
    r = c.post("/api/settings", headers={**h, "Origin": "http://127.0.0.1:8760"},
               json={"settings": {"device_entry": {"enabled": False}}})
    assert r.status_code == 200 and settings.load()["device_entry"]["enabled"] is False


def test_设置接口_没证书时不显示指纹_也不生成证书(home, fresh_status):
    st = settings.describe()["device_entry_status"]
    assert st["fingerprint"] == ""
    assert not os.path.exists(credentials.entry_dir())


@needs_openssl
def test_设置接口_有证书时显示指纹_不显示私钥(home, token, fresh_status):
    credentials.ensure_certificate()
    raw = json.dumps(settings.describe(), ensure_ascii=False)
    assert credentials.fingerprint() in raw
    key = open(credentials.key_path(), encoding="ascii").read()
    body = "".join(key.strip().splitlines()[1:-1])
    assert body[:40] not in raw and "PRIVATE KEY" not in raw
    assert token not in raw


def test_设置页_有设备入口开关和说明_不碰令牌():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    js = open(os.path.join(root, "static", "settings.js"), encoding="utf-8").read()
    html = open(os.path.join(root, "static", "settings.html"), encoding="utf-8").read()
    assert '"device_entry.enabled"' in js and 'id="deviceFields"' in html
    assert "重启 Spark" in js and "带令牌的设备能读写笔记库" in js
    for bad in ("device_token", "key.pem", "/token"):
        assert bad not in js and bad not in html
