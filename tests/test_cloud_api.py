"""cloud/api：Spark Server 的对外接口（docs/云端第1步方案.md 5.2、5.3、5.4 节、第 10 节第 5 批；docs/cloud-api.md）。

数据根目录、数据库、公共库都在 tmp_path 里。接口用 Flask 的测试客户端；只有一条测真实监听，绑 127.0.0.1 的随机端口。
密码哈希用调小的参数。测试里的假密码、令牌不打印：断言失败时只报「在不在」。
"""

import hashlib
import http.client
import json
import logging
import os
import pathlib
import sys
import threading
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import db  # noqa: E402
from cloud.__main__ import main  # noqa: E402
from cloud.accounts import invites, passwords, service, store  # noqa: E402
from cloud.api import app as api_app  # noqa: E402
from cloud.api import guard, public, server  # noqa: E402
from cloud.config import CloudConfig  # noqa: E402

DOMAIN = "spark.example.com"
EMAIL = "u@example.com"
PW = "correct horse battery"          # 假密码，只在测试里用
PW2 = "another long passphrase"
FAST = passwords.Params(n=2 ** 10, r=8, p=1)

PROTECTED = [("POST", "/api/v1/auth/logout"), ("GET", "/api/v1/auth/session"), ("POST", "/api/v1/auth/password"),
             ("GET", "/api/v1/info"), ("GET", "/api/v1/public/subscriptions"), ("GET", "/api/v1/public/tree"),
             ("GET", "/api/v1/public/file")]
OPEN = [("GET", "/api/v1/health"), ("POST", "/api/v1/auth/register"), ("POST", "/api/v1/auth/login"),
        # 发邮件那一批：忘记密码、凭验证码重设（tests/test_cloud_password_reset.py）
        ("POST", "/api/v1/auth/password/forgot"), ("POST", "/api/v1/auth/password/reset")]
# 云端第 2 步第 3 批加的接口（docs/云端第2步方案.md 3.1 节），都要登录；测试在 tests/test_cloud_api_catalog.py
STEP2_CATALOG = [("GET", "/api/v1/catalog"), ("GET", "/api/v1/follows"), ("PUT", "/api/v1/follows/<sub_id>"),
                 ("DELETE", "/api/v1/follows/<sub_id>"), ("GET", "/api/v1/latest")]
# 云端第 2 步第 4 批加的私有区接口（方案 3.5 节），都要登录；测试在 tests/test_cloud_api_private.py、test_cloud_isolation.py
STEP2_PRIVATE = [("GET", "/api/v1/private/tree"), ("GET", "/api/v1/private/file"), ("PUT", "/api/v1/private/file"),
                 ("DELETE", "/api/v1/private/file"), ("GET", "/api/v1/private/usage"),
                 # v0.4 第 3 批：回收区（tests/test_cloud_private_trash.py）
                 ("GET", "/api/v1/private/trash"), ("POST", "/api/v1/private/trash/<trash_id>/restore"),
                 ("DELETE", "/api/v1/private/trash/<trash_id>")]
# Spark Cloud v0.3 第 b 批：昵称、推荐、广场，都要登录；测试在 tests/test_cloud_nickname.py、test_cloud_recommend.py
V03B = [("PUT", "/api/v1/account/nickname"), ("POST", "/api/v1/recommend"), ("DELETE", "/api/v1/recommend"),
        ("GET", "/api/v1/recommendations"), ("GET", "/api/v1/square")]
# v0.3 第 c 批：剪藏推荐进广场（tests/test_cloud_square_clips.py）
V03C = [("POST", "/api/v1/square/clips"), ("PUT", "/api/v1/square/clips/<draft_id>/images/<name>"),
        ("POST", "/api/v1/square/clips/<draft_id>/publish")]
# v0.6 批 6a：订阅建议（tests/test_cloud_suggestions.py）
V06A = [("POST", "/api/v1/suggestions"), ("GET", "/api/v1/suggestions"),
        ("DELETE", "/api/v1/suggestions/<suggestion_id>"),
        ("GET", "/api/v1/merge-offers"), ("POST", "/api/v1/merge-offers/<offer_id>"),
        ("POST", "/api/v1/fetch/claim"), ("PUT", "/api/v1/fetch/<task_id>/result"), ("POST", "/api/v1/fetch/<task_id>/fail")]
# v0.7 批 7a：公共文章的笔记和「N 人划过」（tests/test_cloud_public_notes.py）
V07A = [("GET", "/api/v1/public-notes"), ("POST", "/api/v1/public-notes"), ("GET", "/api/v1/public-notes/mine"),
        ("PUT", "/api/v1/public-notes/<note_id>"), ("DELETE", "/api/v1/public-notes/<note_id>"),
        ("GET", "/api/v1/account/social"), ("PUT", "/api/v1/account/social"),
        ("GET", "/api/v1/account/export"),
        # v0.7 批 7c：账号注销（tests/test_cloud_closing.py）
        ("GET", "/api/v1/account"), ("POST", "/api/v1/account/closing"), ("POST", "/api/v1/account/closing/cancel"),
        # v0.8 批 8a：个人版连接（tests/test_cloud_personal_sync.py）
        ("GET", "/api/v1/follows/tree"), ("PUT", "/api/v1/public-notes/highlights")]
# 私有工作台和阅读列表（tests/test_cloud_workbench.py）
WORKBENCH = [(m, f"/api/v1/{r}") for m, r in [
    ("GET", "reading/annotations"), ("PUT", "reading/annotations"), ("GET", "reading/flags"), ("PUT", "reading/flags"),
    ("GET", "reading/jottings"), ("POST", "reading/jottings"), ("PUT", "reading/jottings"),
    ("POST", "workbench/meeting-topics"), ("GET", "workbench/meeting-topics/<preview_id>"),
    ("PUT", "workbench/settings"),
    ("GET", "workbench/reports"), ("POST", "workbench/reports"),
    ("GET", "workbench/subscription-inbox"), ("GET", "workbench/subscription-library"),
    ("GET", "workbench/subscriptions"), ("POST", "workbench/subscriptions"),
    ("DELETE", "workbench/subscriptions/<feed_id>"), ("PUT", "workbench/subscriptions/<feed_id>"),
    ("GET", "workbench/subscriptions/<feed_id>/candidates"), ("POST", "workbench/subscriptions/<feed_id>/candidates"),
    ("GET", "workbench/subscriptions/<feed_id>/items"), ("POST", "workbench/transcription-links"),
    ("POST", "workbench/transcriptions"), ("PUT", "workbench/transcriptions"),
    ("DELETE", "workbench/transcriptions/<job_id>")]]


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", FAST)


@pytest.fixture
def root(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    conn = db.open_db(str(data))
    service.create_account(conn, EMAIL, PW)
    conn.close()
    vault = data / "public" / "vault"
    (vault / "Spark" / "sub").mkdir(parents=True)
    (vault / "Spark" / "sub" / "a.md").write_text("# 标题\n正文\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("s")
    os.symlink(outside, vault / "escape_dir")
    os.symlink(outside / "secret.md", vault / "Spark" / "escape_file.md")
    os.symlink(vault / "Spark" / "sub", vault / "inside_link")
    os.symlink("../../outside", vault / "Spark" / "rel_escape")
    return data


@pytest.fixture
def app(root):
    return api_app.create_app(str(root), DOMAIN)


@pytest.fixture
def client(app):
    return Client(app)


class Client:
    def __init__(self, app):
        self.app = app
        self.c = app.test_client()
        self.responses = []

    def call(self, method, path, *, host=DOMAIN, token=None, body=None, remote="127.0.0.1", xff=None,
             query=None, headers=None, raw=None):
        h = dict(headers or {})
        if host is not None:
            h["Host"] = host
        if token is not None:
            h["Authorization"] = f"Bearer {token}"
        if xff is not None:
            h["X-Forwarded-For"] = xff
        kw = {"headers": h, "environ_base": {"REMOTE_ADDR": remote}, "query_string": query}
        if body is not None:
            kw["json"] = body
        if raw is not None:
            kw["data"] = raw
            kw["content_type"] = "application/json"
        resp = self.c.open(path, method=method, **kw)
        self.responses.append(resp)
        return resp

    def login(self, email=EMAIL, password=PW, **kw):
        return self.call("POST", "/api/v1/auth/login", body={"email": email, "password": password,
                                                              "device_name": "测试机"}, **kw)

    def token(self, **kw):
        r = self.login(**kw)
        assert r.status_code == 200
        return r.get_json()["token"]


def _err(resp):
    return resp.get_json()["error"]["code"]


def _invite(root, email):
    conn = db.open_db(str(root))
    try:
        return invites.create(conn, email).code
    finally:
        conn.close()


# ---------------------------------------------------------------- 只有 5.2 节的接口

def test_接口清单_只有方案5_2节列的():
    app = api_app.create_app("/nonexistent", DOMAIN)
    got = set()
    for rule in app.url_map.iter_rules():
        for m in rule.methods - {"HEAD"}:
            got.add((m, rule.rule))
    assert got == set(OPEN + PROTECTED + STEP2_CATALOG + STEP2_PRIVATE + V03B + V03C + V06A + V07A + WORKBENCH)


@pytest.mark.parametrize("path", ["/", "/api/v1", "/api/v1/", "/api/v1/nope", "/api/v1/health/", "/api/v1/auth",
                                  "/api/v1/auth/", "/api/v1/public", "/api/v1/public/file/x", "/static/x",
                                  "/api/v2/health", "/api/v1/auth/../health", "/api/v1/admin", "/api/v1/sync/tree",
                                  "/health", "/api/v1/HEALTH"])
def test_别的路径一律404_带不带令牌都一样(client, path):
    tok = client.token()
    for t in (None, tok):
        for m in ("GET", "POST"):
            r = client.call(m, path, token=t)
            assert r.status_code == 404, (m, path)
            assert _err(r) == "not_found"


def test_方法不对回405_不回数据(client):
    tok = client.token()
    for m, p in [("POST", "/api/v1/health"), ("GET", "/api/v1/auth/login"), ("DELETE", "/api/v1/public/tree"),
                 ("PUT", "/api/v1/public/file"), ("OPTIONS", "/api/v1/info"), ("OPTIONS", "/api/v1/auth/session")]:
        r = client.call(m, p, token=tok)
        assert r.status_code == 405, (m, p)
        assert set(r.get_json()) == {"error"}


# ---------------------------------------------------------------- 不登录只能用三个

def test_不登录_三个开放接口能用(client, root):
    body = client.call("GET", "/api/v1/health").get_json()
    assert body == {"ok": True, "api": 1}              # 只有这两个键：不放提交号，也不放别的版本字符串
    assert set(body) == {"ok", "api"} and body["ok"] is True and type(body["api"]) is int
    from cloud.api import app as app_module
    assert app_module.API_COMPAT_VERSION == 1
    assert client.login().status_code == 200
    code = _invite(root, "new@example.com")
    r = client.call("POST", "/api/v1/auth/register", body={"invite_code": code, "email": "new@example.com",
                                                          "password": PW2, "device_name": "x"})
    assert r.status_code == 201


@pytest.mark.parametrize("method, path", PROTECTED)
def test_不登录_其余接口一律401(client, method, path):
    tok = client.token()
    bad_headers = [None, "", "Bearer", "Bearer ", "Basic dXNlcjpwdw==", f"Token {tok}", f"Bearer  {tok}",
                   f"Bearer {tok} x", f"Bearer {tok[:-1]}", "Bearer " + "A" * 300, f"{tok}"]
    for value in bad_headers:
        headers = {} if value is None else {"Authorization": value}
        r = client.call(method, path, headers=headers, query={"path": "Spark/sub/a.md"})
        assert r.status_code == 401, (path, "第", bad_headers.index(value), "种")
        assert _err(r) == "unauthorized"
        assert r.headers["WWW-Authenticate"] == "Bearer"
    # HEAD 也一样
    if method == "GET":
        assert client.call("HEAD", path).status_code == 401


def test_令牌_scheme不分大小写(client):
    tok = client.token()
    r = client.call("GET", "/api/v1/auth/session", headers={"Authorization": f"bearer {tok}"})
    assert r.status_code == 200


def test_令牌_放在网址参数里一律400_连开放接口也是(client):
    tok = client.token()
    for name in ("token", "access_token"):
        for m, p in PROTECTED + OPEN:
            r = client.call(m, p, query={name: tok})
            assert r.status_code == 400, (m, p)
            assert _err(r) == "token_in_url"
        # 头里有对的令牌，网址里也带了：照样拒绝
        assert client.call("GET", "/api/v1/info", token=tok, query={name: tok}).status_code == 400


def test_退出以后令牌无效(client):
    tok = client.token()
    assert client.call("GET", "/api/v1/auth/session", token=tok).status_code == 200
    assert client.call("POST", "/api/v1/auth/logout", token=tok).get_json() == {"ok": True}
    assert client.call("GET", "/api/v1/auth/session", token=tok).status_code == 401
    assert client.call("POST", "/api/v1/auth/logout", token=tok).status_code == 401


def test_账号停用以后令牌无效(client, root):
    tok = client.token()
    conn = db.open_db(str(root))
    store.set_status(conn, EMAIL, "disabled")
    conn.close()
    assert client.call("GET", "/api/v1/info", token=tok).status_code == 401


# ---------------------------------------------------------------- Host 和 X-Forwarded-For

@pytest.mark.parametrize("host", ["evil.example.com", "spark.example.com:8780", "spark.example.com:443",
                                  "127.0.0.1", "127.0.0.1:8780", "localhost", "spark.example.com.evil.com",
                                  "xspark.example.com", "user@spark.example.com", "", "spark.example.com evil"])
def test_Host不对一律拒绝_不看路径(client, host):
    tok = client.token()
    for m, p in OPEN + PROTECTED + [("GET", "/api/v1/nope")]:
        r = client.call(m, p, host=host, token=tok, body={})
        assert r.status_code == 400, (host, p)
        assert _err(r) == "bad_host"


def test_Host_大小写和末尾的点都认(client):
    for host in ("SPARK.example.com", "spark.example.com."):
        assert client.call("GET", "/api/v1/health", host=host).status_code == 200


def test_Host_请求里没有Host头也拒绝(app):
    env = {"REQUEST_METHOD": "GET", "PATH_INFO": "/api/v1/health", "SERVER_NAME": DOMAIN, "SERVER_PORT": "80",
           "wsgi.url_scheme": "http", "REMOTE_ADDR": "127.0.0.1"}
    from werkzeug.test import run_wsgi_app
    from werkzeug.test import create_environ
    environ = create_environ(path="/api/v1/health", base_url=f"http://{DOMAIN}")
    environ.update(env)
    environ.pop("HTTP_HOST", None)
    _body, status, _headers = run_wsgi_app(app, environ)
    assert status.startswith("400")


@pytest.mark.parametrize("remote, xff, want", [
    ("127.0.0.1", "203.0.113.9", "203.0.113.9"),
    ("127.0.0.1", "1.1.1.1, 203.0.113.9", "203.0.113.9"),        # 最右一项是 Caddy 加的
    ("127.0.0.1", "203.0.113.9 ", "203.0.113.9"),
    ("::1", "2001:db8::1", "2001:db8::1"),
    ("::ffff:127.0.0.1", "203.0.113.9", "203.0.113.9"),
    ("127.0.0.5", "203.0.113.9", "203.0.113.9"),
    ("127.0.0.1", "garbage", "127.0.0.1"),
    ("127.0.0.1", "", "127.0.0.1"),
    ("127.0.0.1", None, "127.0.0.1"),
    ("203.0.113.5", "127.0.0.1", "203.0.113.5"),                  # 不是回环来的：不认
    ("203.0.113.5", "198.51.100.1", "203.0.113.5"),
    ("10.0.0.2", "198.51.100.1", "10.0.0.2"),
    ("::ffff:203.0.113.5", "198.51.100.1", "203.0.113.5"),
    ("", "198.51.100.1", "unknown"),
])
def test_来源IP_只在回环来的时候认XFF(remote, xff, want):
    assert guard.client_ip(remote, xff) == want


def test_来源IP_IPv6按64位网段限速():
    assert guard.rate_source("2001:db8:1:2:aaaa::1") == guard.rate_source("2001:db8:1:2:bbbb::9")
    assert guard.rate_source("2001:db8:1:3::1") != guard.rate_source("2001:db8:1:2::1")
    assert guard.rate_source("203.0.113.9") == "203.0.113.9"


def test_来源IP_外面来的伪造XFF换不掉限速的来源(root):
    app = api_app.create_app(str(root), DOMAIN, source_limiter=guard.SourceLimiter(max_attempts=3))
    c = Client(app)
    for i in range(3):
        assert c.login(password="wrong password!", remote="203.0.113.5", xff=f"198.51.100.{i}").status_code == 401
    r = c.login(password="wrong password!", remote="203.0.113.5", xff="198.51.100.77")
    assert r.status_code == 429
    # 经 Caddy（回环）来的不同客户端各算各的
    for i in range(4):
        assert c.login(password="wrong password!", remote="127.0.0.1", xff=f"198.51.100.{i}",
                       email=f"x{i}@example.com").status_code == 401


def test_来源IP_访问日志记的是认下的来源(client, caplog):
    caplog.set_level(logging.INFO, logger="cloud.api")
    client.call("GET", "/api/v1/health", remote="127.0.0.1", xff="203.0.113.9")
    client.call("GET", "/api/v1/health", remote="198.51.100.3", xff="203.0.113.9")
    lines = [r.getMessage() for r in caplog.records if r.name == "cloud.api"]
    assert "GET /api/v1/health 200 203.0.113.9" in lines
    assert "GET /api/v1/health 200 198.51.100.3" in lines


# ---------------------------------------------------------------- 登录：不泄露账号在不在

def test_登录_邮箱不存在和密码不对_同一个状态码同一句话(client, root):
    conn = db.open_db(str(root))
    service.create_account(conn, "off@example.com", PW)
    store.set_status(conn, "off@example.com", "disabled")
    conn.close()
    a = client.login(email="nobody@example.com", password=PW)
    b = client.login(email=EMAIL, password="wrong password!")
    c = client.login(email="off@example.com", password=PW)
    d = client.login(email="not-an-email", password=PW)
    assert a.status_code == b.status_code == c.status_code == d.status_code == 401
    assert a.get_data() == b.get_data() == c.get_data() == d.get_data()
    assert a.get_json()["error"] == {"code": "login_failed", "message": "邮箱或密码不对"}


def test_登录_邮箱不存在也算一次哈希(client, monkeypatch):
    calls = []
    real = passwords.dummy_verify
    monkeypatch.setattr(passwords, "dummy_verify", lambda p: calls.append(1) or real(p))
    client.login(email="nobody@example.com")
    assert calls == [1]


def test_登录_返回令牌和账号_不含密码哈希(client):
    r = client.login()
    body = r.get_json()
    assert set(body) == {"token", "expires_at", "account"}
    assert set(body["account"]) == {"id", "email", "role", "nickname"} and body["account"]["nickname"] is None
    assert "scrypt" not in r.get_data(as_text=True)


@pytest.mark.parametrize("raw", ["", "null", "[]", '"x"', "{bad json", '{"email": 1, "password": "x"}',
                                 '{"email": "u@example.com"}', '{"email": "u@example.com", "password": ["x"]}',
                                 '{"email": "u@example.com", "password": "x", "device_name": 3}'])
def test_登录_请求体不对回400(client, raw):
    r = client.call("POST", "/api/v1/auth/login", raw=raw)
    assert r.status_code == 400 and _err(r) == "bad_request"


def test_请求体超过64KB回413(client):
    big = json.dumps({"email": EMAIL, "password": "x" * (70 * 1024)})
    r = client.call("POST", "/api/v1/auth/login", raw=big)
    assert r.status_code == 413 and _err(r) == "payload_too_large"


# ---------------------------------------------------------------- 限速

def test_限速_同一来源加邮箱_错5次以后429(client):
    for _ in range(5):
        assert client.login(password="wrong password!", xff="203.0.113.7").status_code == 401
    r = client.login(password="wrong password!", xff="203.0.113.7")
    assert r.status_code == 429 and _err(r) == "rate_limited"
    assert int(r.headers["Retry-After"]) >= 1
    # 对的密码也进不去（窗口里）
    assert client.login(xff="203.0.113.7").status_code == 429
    # 别的来源不受影响：不按邮箱锁账号
    assert client.login(xff="203.0.113.8").status_code == 200


def test_限速_同一来源15分钟里登录加注册总数有上限_换邮箱也不行(client, root):
    assert guard.SOURCE_MAX_ATTEMPTS == 30
    for i in range(guard.SOURCE_MAX_ATTEMPTS):
        assert client.login(email=f"n{i}@example.com", xff="203.0.113.20").status_code == 401
    r = client.login(email="n-last@example.com", xff="203.0.113.20")
    assert r.status_code == 429 and _err(r) == "rate_limited"
    assert 1 <= int(r.headers["Retry-After"]) <= guard.SOURCE_WINDOW_SECONDS + 1
    code = _invite(root, "reg@example.com")
    r = client.call("POST", "/api/v1/auth/register", xff="203.0.113.20",
                    body={"invite_code": code, "email": "reg@example.com", "password": PW2})
    assert r.status_code == 429
    # 别的来源照常
    assert client.login(xff="203.0.113.21").status_code == 200


def test_限速_按来源的窗口过了就放行():
    now = [1000.0]
    lim = guard.SourceLimiter(max_attempts=2, window=60, clock=lambda: now[0])
    assert lim.hit("a") is None and lim.hit("a") is None
    assert lim.hit("a") is not None
    now[0] += 61
    assert lim.hit("a") is None


def test_限速_按来源记的数量有上限():
    lim = guard.SourceLimiter(max_attempts=1, window=60, max_tracked=3, clock=lambda: 0.0)
    for s in "abcd":
        assert lim.hit(s) is None
    assert len(lim._hits) == 3


def test_限速_并发请求不会一起溜过去():
    lim = guard.SourceLimiter(max_attempts=5)
    results = []
    threads = [threading.Thread(target=lambda: results.append(lim.hit("x"))) for _ in range(50)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(None) == 5


# ---------------------------------------------------------------- 同时算哈希的上限

def test_同时算哈希_最多2个_排队的最多再2个_多的马上503(client, monkeypatch):
    real_scrypt = passwords.hashlib.scrypt
    release = threading.Event()
    lock = threading.Lock()
    state = {"active": 0, "peak": 0, "entered": 0}

    def slow_scrypt(*a, **kw):
        with lock:
            state["active"] += 1
            state["entered"] += 1
            state["peak"] = max(state["peak"], state["active"])
        release.wait(20)
        with lock:
            state["active"] -= 1
        return real_scrypt(*a, **kw)

    monkeypatch.setattr(passwords.hashlib, "scrypt", slow_scrypt)
    statuses = []

    def one(i):
        r = Client(client.app).login(password="wrong password!", xff=f"203.0.113.{40 + i}")
        statuses.append(r.status_code)

    threads = [threading.Thread(target=one, args=(i,)) for i in range(7)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not (state["entered"] >= 2 and statuses.count(503) >= 3):
        time.sleep(0.01)
    time.sleep(0.2)
    assert state["active"] == 2                     # scrypt 同时只算 2 个
    assert statuses.count(503) == 3                 # 闸门 4 个：2 个在算、2 个在等，其余马上 503
    release.set()
    for t in threads:
        t.join(20)
    assert state["peak"] == 2
    assert sorted(statuses) == [401] * 4 + [503] * 3
    assert guard.MAX_AUTH_IN_FLIGHT == 4


def test_同时算哈希_闸门对注册和改密码也生效(root):
    gate = guard.AuthGate(limit=1)
    app = api_app.create_app(str(root), DOMAIN, auth_gate=gate)
    c = Client(app)
    tok = c.token()
    assert gate.try_enter()                        # 占住唯一的位置
    try:
        r = c.call("POST", "/api/v1/auth/password", token=tok, body={"old_password": PW, "new_password": PW2})
        assert r.status_code == 503 and _err(r) == "busy"
        r = c.call("POST", "/api/v1/auth/register", body={"invite_code": "x", "email": "a@example.com",
                                                          "password": PW2})
        assert r.status_code == 503
        assert c.login().status_code == 503
    finally:
        gate.leave()
    assert c.login().status_code == 200


def test_启动时先算好假哈希(root, monkeypatch):
    calls = []
    monkeypatch.setattr(passwords, "warm_up", lambda: calls.append("warm"))

    class FakeServer:
        server_port = 8780

        def serve_forever(self):
            calls.append("serve")
            raise KeyboardInterrupt

        def server_close(self):
            calls.append("close")

    monkeypatch.setattr(server, "build_server", lambda cfg: calls.append("build") or FakeServer())
    assert main(["api", "--data-root", str(root), "--domain", DOMAIN], env={}) == 0
    assert calls == ["warm", "build", "serve", "close"]


# ---------------------------------------------------------------- 注册、会话、改密码

def test_注册_邀请码只能用一次_邮箱要对得上(client, root):
    code = _invite(root, "new@example.com")
    bad = client.call("POST", "/api/v1/auth/register", body={"invite_code": code, "email": "other@example.com",
                                                            "password": PW2})
    assert bad.status_code == 400 and bad.get_json()["error"] == {"code": "invite_invalid", "message": "邀请码无效"}
    r = client.call("POST", "/api/v1/auth/register", body={"invite_code": code, "email": "New@example.com",
                                                          "password": PW2, "device_name": "手机"})
    assert r.status_code == 201
    body = r.get_json()
    assert body["account"]["email"] == "new@example.com" and body["account"]["role"] == "user"
    s = client.call("GET", "/api/v1/auth/session", token=body["token"]).get_json()
    assert s["account"]["email"] == "new@example.com" and s["device_name"] == "手机"
    again = client.call("POST", "/api/v1/auth/register", body={"invite_code": code, "email": "new@example.com",
                                                              "password": PW2})
    assert again.status_code == 400 and _err(again) == "invite_invalid"
    assert again.get_data() == bad.get_data()


def test_注册_密码太短和邮箱不对(client, root):
    code = _invite(root, "new@example.com")
    r = client.call("POST", "/api/v1/auth/register", body={"invite_code": code, "email": "new@example.com",
                                                          "password": "short"})
    assert r.status_code == 400 and _err(r) == "weak_password"
    assert "short" not in r.get_data(as_text=True)
    r = client.call("POST", "/api/v1/auth/register", body={"invite_code": code, "email": "bad email",
                                                          "password": PW2})
    assert r.status_code == 400 and _err(r) == "bad_email"


def test_会话和info(client):
    tok = client.token()
    s = client.call("GET", "/api/v1/auth/session", token=tok).get_json()
    assert s["account"]["email"] == EMAIL and s["account"]["role"] == "user"
    assert s["device_name"] == "测试机" and s["expires_at"] > time.time()
    info = client.call("GET", "/api/v1/info", token=tok).get_json()
    assert info == {"server": "Spark Server", "version": api_app.SERVER_VERSION, "format_version": 1}


def test_改密码_其余会话作废_当前设备拿到新令牌(client):
    tok = client.token()
    other = client.token()
    r = client.call("POST", "/api/v1/auth/password", token=tok, body={"old_password": PW, "new_password": PW2})
    assert r.status_code == 200
    body = r.get_json()
    assert set(body) == {"token", "expires_at", "sessions_revoked"}
    assert body["sessions_revoked"] == 2 and body["token"] not in (tok, other)
    assert client.call("GET", "/api/v1/auth/session", token=tok).status_code == 401
    assert client.call("GET", "/api/v1/auth/session", token=other).status_code == 401
    s = client.call("GET", "/api/v1/auth/session", token=body["token"])
    assert s.status_code == 200 and s.get_json()["device_name"] == "测试机"
    assert client.login(password=PW).status_code == 401
    assert client.login(password=PW2).status_code == 200


def test_改密码_旧密码不对回403_令牌照旧能用(client):
    tok = client.token()
    r = client.call("POST", "/api/v1/auth/password", token=tok,
                    body={"old_password": "wrong password!", "new_password": PW2})
    assert r.status_code == 403 and r.get_json()["error"] == {"code": "wrong_password", "message": "旧密码不对"}
    assert client.call("GET", "/api/v1/auth/session", token=tok).status_code == 200
    r = client.call("POST", "/api/v1/auth/password", token=tok, body={"old_password": PW, "new_password": "short"})
    assert r.status_code == 400 and _err(r) == "weak_password"


def test_改密码_错太多次429(client):
    tok = client.token()
    for _ in range(5):
        client.call("POST", "/api/v1/auth/password", token=tok,
                    body={"old_password": "wrong password!", "new_password": PW2})
    r = client.call("POST", "/api/v1/auth/password", token=tok, body={"old_password": PW, "new_password": PW2})
    assert r.status_code == 429


# ---------------------------------------------------------------- 公共内容

def _blob(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def test_公共_文件清单_只列能下载的(client, root):
    vault = root / "public" / "vault"
    (vault / "Spark" / ".hidden").mkdir()
    (vault / "Spark" / ".hidden" / "x.md").write_text("h")
    (vault / "Spark" / ".manifest.json").write_text("{}")
    (vault / "Spark" / "sub" / "job.tmp").write_text("t")
    (vault / ".obsidian").mkdir()
    (vault / ".obsidian" / "app.json").write_text("{}")
    tok = client.token()
    body = client.call("GET", "/api/v1/public/tree", token=tok).get_json()
    data = (vault / "Spark" / "sub" / "a.md").read_bytes()
    assert body["files"] == [{"path": "Spark/sub/a.md", "sha": _blob(data), "size": len(data)}]
    assert body["count"] == 1
    for f in body["files"]:
        assert client.call("GET", "/api/v1/public/file", token=tok, query={"path": f["path"]}).status_code == 200


def test_公共_文件清单_改了文件指纹跟着变(client, root):
    f = root / "public" / "vault" / "Spark" / "sub" / "a.md"
    tok = client.token()
    first = client.call("GET", "/api/v1/public/tree", token=tok).get_json()["files"][0]["sha"]
    f.write_text("新内容，长度也不一样", encoding="utf-8")
    second = client.call("GET", "/api/v1/public/tree", token=tok).get_json()["files"][0]["sha"]
    assert first != second and second == _blob(f.read_bytes())


def test_公共_库还没建回503(tmp_path):
    data = tmp_path / "d"
    data.mkdir()
    db.open_db(str(data)).close()
    conn = db.open_db(str(data))
    service.create_account(conn, EMAIL, PW)
    conn.close()
    c = Client(api_app.create_app(str(data), DOMAIN))
    tok = c.token()
    r = c.call("GET", "/api/v1/public/tree", token=tok)
    assert r.status_code == 503 and _err(r) == "public_unavailable"
    assert str(tmp_path) not in r.get_data(as_text=True)


def test_公共_下载文件(client, root):
    tok = client.token()
    r = client.call("GET", "/api/v1/public/file", token=tok, query={"path": "Spark/sub/a.md"})
    assert r.status_code == 200
    assert r.get_data() == (root / "public" / "vault" / "Spark" / "sub" / "a.md").read_bytes()
    assert r.headers["Content-Type"].startswith("text/markdown")
    assert r.headers["Cache-Control"] == "no-store"
    r = client.call("GET", "/api/v1/public/file", token=tok, query={"path": "inside_link/a.md"})
    assert r.status_code == 200


@pytest.mark.parametrize("rel", ["Spark", "Spark/sub/new.md", "inside_link", "Spark/sub/job.tmp"])
def test_公共_不是文件或不存在回404(client, root, rel):
    (root / "public" / "vault" / "Spark" / "sub" / "job.tmp").write_text("t")
    r = client.call("GET", "/api/v1/public/file", token=client.token(), query={"path": rel})
    assert r.status_code == 404 and _err(r) == "not_found"


def test_公共_path参数要恰好一个(client):
    tok = client.token()
    assert client.call("GET", "/api/v1/public/file", token=tok).status_code == 400
    r = client.call("GET", "/api/v1/public/file?path=Spark/sub/a.md&path=Spark/sub/a.md", token=tok)
    assert r.status_code == 400


# 下面三组用例照抄 tests/test_api_v1.py 的沙箱用例（方案第 10 节：把沙箱现有的用例对着这个接口再跑一遍）。
# 网址参数只能传文字，所以去掉了 None、123、b"..." 三个非文字用例；空字符串照样测。

@pytest.mark.parametrize("rel", [
    "",
    "/etc/passwd", "//etc/passwd", "/", "~/x", "~", "C:/Windows", "c:x", "C:\\x",
    "..", "../x", "Spark/../../x", "Spark/..", "a/./b", ".", "./a", "a/.",
    "a//b", "a/", "Spark/sub/",
    "Spark\\..\\..\\x", "a\\b",
    "a\x00b", "a\nb", "a\tb", "a\x7fb",
    "x" * 1025,
])
def test_公共_沙箱_写法不对一律拒绝(client, rel):
    r = client.call("GET", "/api/v1/public/file", token=client.token(), query={"path": rel})
    assert r.status_code == 400 and _err(r) == "bad_path"


@pytest.mark.parametrize("rel", [".obsidian", ".obsidian/plugins/x/main.js", ".git/hooks/pre-commit", ".trash/a.md",
                                 "Spark/.hidden.md", "Spark/sub/.DS_Store", "..hidden", "...", ".a/b", "a/.b/c"])
def test_公共_沙箱_点开头的段一律拒绝(client, root, rel):
    vault = root / "public" / "vault"
    (vault / ".obsidian").mkdir()
    (vault / ".obsidian" / "app.json").write_text("{}")
    (vault / "Spark" / ".hidden.md").write_text("h")
    r = client.call("GET", "/api/v1/public/file", token=client.token(), query={"path": rel})
    assert r.status_code == 400 and _err(r) == "bad_path"


@pytest.mark.parametrize("rel", ["escape_dir", "escape_dir/secret.md", "Spark/escape_file.md",
                                 "Spark/rel_escape", "Spark/rel_escape/secret.md", "escape_dir/new.md"])
def test_公共_沙箱_符号链接逃逸被拒(client, rel):
    r = client.call("GET", "/api/v1/public/file", token=client.token(), query={"path": rel})
    assert r.status_code == 400 and _err(r) == "bad_path"
    assert b"s" != r.get_data()


def test_公共_沙箱_兄弟目录前缀相同也算越界(client, root):
    sib = root / "public" / "vault2"
    sib.mkdir()
    (sib / "x").write_text("s")
    os.symlink(sib, root / "public" / "vault" / "s")
    r = client.call("GET", "/api/v1/public/file", token=client.token(), query={"path": "s/x"})
    assert r.status_code == 400


def test_公共_订阅列表_只回白名单字段_不带主机路径(client, root):
    items = [{"id": "a1", "kind": "podcast", "name": "节目", "category": "科技", "url": "https://example.com/feed",
              "output_dir": str(root / "public" / "vault" / "Spark"), "folder": str(root / "x"),
              "source_type": "rss", "ignored_ids": ["e1"], "auto_check": True, "created_at": "2026-12-01T10:00:00",
              "skip_shorts": False, "last_checked_at": None, "plan": {"k": "v"}}, "not a dict"]
    (root / "public" / "subscriptions.json").write_text(json.dumps(items), encoding="utf-8")
    r = client.call("GET", "/api/v1/public/subscriptions", token=client.token())
    body = r.get_json()
    assert body["count"] == 1
    assert set(body["subscriptions"][0]) == {"id", "kind", "name", "category", "url", "source_type", "auto_check",
                                             "skip_shorts", "created_at", "last_checked_at"}
    assert str(root) not in r.get_data(as_text=True)


def test_公共_订阅列表_没有文件是空的_写坏了回503(client, root):
    tok = client.token()
    assert client.call("GET", "/api/v1/public/subscriptions", token=tok).get_json() == {"subscriptions": [],
                                                                                         "count": 0}
    (root / "public" / "subscriptions.json").write_text("{坏", encoding="utf-8")
    r = client.call("GET", "/api/v1/public/subscriptions", token=tok)
    assert r.status_code == 503 and str(root) not in r.get_data(as_text=True)


# ---------------------------------------------------------------- 返回和日志里没有路径、密码、令牌

def test_返回和日志里没有绝对路径密码令牌(client, root, tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    code = _invite(root, "new@example.com")
    tok = client.token()
    reg = client.call("POST", "/api/v1/auth/register", body={"invite_code": code, "email": "new@example.com",
                                                            "password": PW2})
    tok2 = reg.get_json()["token"]
    changed = client.call("POST", "/api/v1/auth/password", token=tok2, body={"old_password": PW2,
                                                                           "new_password": PW2 + "!"})
    tok3 = changed.get_json()["token"]
    client.login(password="wrong password!")
    client.login(email="nobody@example.com")
    client.call("GET", "/api/v1/public/file", token=tok, query={"path": "../x"})
    client.call("GET", "/api/v1/public/file", token=tok, query={"path": "Spark/escape_file.md"})
    client.call("GET", "/api/v1/public/file", token=tok, query={"path": "Spark/none.md"})
    client.call("GET", "/api/v1/public/file", query={"path": "Spark/sub/a.md", "token": tok})
    client.call("GET", "/api/v1/public/tree", token=tok)
    client.call("GET", "/api/v1/nope", token=tok)
    client.call("POST", "/api/v1/auth/login", raw="{bad")
    # 内部出错：异常原文里带路径和令牌，返回和日志里都不能有
    monkeypatch.setattr(public, "list_files", lambda *a: (_ for _ in ()).throw(RuntimeError(f"{tmp_path} {tok}")))
    boom = client.call("GET", "/api/v1/public/tree", token=tok)
    assert boom.status_code == 500 and boom.get_json()["error"] == {"code": "internal_error", "message": "服务端出错"}

    import sqlite3
    monkeypatch.setattr(public, "list_files", lambda *a: (_ for _ in ()).throw(
        sqlite3.OperationalError(f"database is locked {tmp_path}")))
    busy = client.call("GET", "/api/v1/public/tree", token=tok)
    assert busy.status_code == 503

    secrets_ = {"pw": PW, "pw2": PW2, "code": code, "tok": tok, "tok2": tok2, "tok3": tok3}
    paths = {str(tmp_path), os.path.realpath(tmp_path), str(ROOT)}
    issued_in = {id(reg): {"tok2"}, id(changed): {"tok3"}}
    for resp in client.responses:
        text = resp.get_data(as_text=True) + " " + " ".join(f"{k}: {v}" for k, v in resp.headers.items())
        allowed = issued_in.get(id(resp), set())
        if resp.status_code == 200 and resp.request.path == "/api/v1/auth/login":
            allowed = {"tok"}                      # 只有一次登录成功，发的就是 tok
        for name, value in secrets_.items():
            if name not in allowed:
                assert value not in text, (resp.request.path, name)
        for p in paths:
            assert p not in text, resp.request.path
    logs = "\n".join(r.getMessage() + (r.exc_text or "") for r in caplog.records)
    for name, value in secrets_.items():
        assert value not in logs, name
    for p in paths:
        assert p not in logs
    assert "?" not in "\n".join(r.getMessage() for r in caplog.records if r.name == "cloud.api")


def test_安全响应头_每种返回都有(client):
    tok = client.token()
    for r in (client.call("GET", "/api/v1/health"), client.call("GET", "/api/v1/info"),
              client.call("GET", "/api/v1/nope"), client.call("GET", "/api/v1/info", host="x.example.com"),
              client.call("GET", "/api/v1/public/file", token=tok, query={"path": "Spark/sub/a.md"})):
        assert r.headers["X-Content-Type-Options"] == "nosniff"
        assert r.headers["Referrer-Policy"] == "no-referrer"
        assert r.headers["Cache-Control"] == "no-store"
        assert "default-src 'none'" in r.headers["Content-Security-Policy"]
        assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]


# ---------------------------------------------------------------- 真实监听

def test_真实监听_只绑127_0_0_1_日志不带网址参数(root, caplog):
    caplog.set_level(logging.DEBUG)
    cfg = CloudConfig(data_root=str(root), domain=DOMAIN, port=0)
    srv = server.build_server(cfg)
    assert srv.server_address[0] == "127.0.0.1" and server.HOST == "127.0.0.1"
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        def get(path, headers):
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            hdrs = dict(resp.getheaders())
            conn.close()
            return resp.status, data, hdrs

        status, data, hdrs = get("/api/v1/health", {"Host": DOMAIN})
        assert status == 200 and json.loads(data) == {"ok": True, "api": 1}
        assert hdrs["Server"] == "Spark"
        status, _, _ = get("/api/v1/health", {"Host": f"127.0.0.1:{srv.server_port}"})
        assert status == 400
        status, _, _ = get("/api/v1/info?token=secret-in-url-123", {"Host": DOMAIN})
        assert status == 400
        # 写坏的请求行：服务器层只记一句，不带请求行
        import socket
        s = socket.create_connection(("127.0.0.1", srv.server_port), timeout=10)
        s.sendall(b"GARBAGE /?token=secret-in-url-456 \x01\r\n\r\n")
        s.recv(1024)
        s.close()
    finally:
        srv.shutdown()
        srv.server_close()
    logs = "\n".join(r.getMessage() for r in caplog.records)
    assert "secret-in-url" not in logs
    assert str(root) not in logs


# ---------------------------------------------------------------- 审查后补的

@pytest.mark.parametrize("path", ["//api/v1/health", "/api/v1//info", "//api/v1/public/tree",
                                  "/api/v1/auth//session"])
def test_双斜杠不跳转_回404(client, path):
    tok = client.token()
    r = client.call("GET", path, token=tok)
    assert r.status_code == 404 and _err(r) == "not_found"
    assert "Location" not in r.headers


def test_访问日志_路径里的换行伪造不出假行(client, caplog):
    caplog.set_level(logging.INFO, logger="cloud.api")
    client.call("GET", "/api/v1/x%0AGET /api/v1/info 200 1.2.3.4")
    lines = [r.getMessage() for r in caplog.records if r.name == "cloud.api"]
    assert lines and all("\n" not in x for x in lines)
    assert any("\\x0a" in x for x in lines)


def test_公共_库内符号链接指向点开头或临时文件_不列也不给下载(client, root):
    vault = root / "public" / "vault"
    (vault / ".git").mkdir()
    (vault / ".git" / "config").write_text("secret")
    (vault / "Spark" / "sub" / "job.tmp").write_text("t")
    os.symlink(vault / ".git" / "config", vault / "Spark" / "x.md")
    os.symlink(vault / "Spark" / "sub" / "job.tmp", vault / "Spark" / "y.md")
    tok = client.token()
    paths = [f["path"] for f in client.call("GET", "/api/v1/public/tree", token=tok).get_json()["files"]]
    assert paths == ["Spark/sub/a.md"]
    for rel in ("Spark/x.md", "Spark/y.md"):
        r = client.call("GET", "/api/v1/public/file", token=tok, query={"path": rel})
        assert r.status_code == 404


def test_公共_FIFO不卡住_回404也不列(client, root):
    os.mkfifo(root / "public" / "vault" / "Spark" / "pipe.md")
    tok = client.token()
    r = client.call("GET", "/api/v1/public/file", token=tok, query={"path": "Spark/pipe.md"})
    assert r.status_code == 404
    files = client.call("GET", "/api/v1/public/tree", token=tok).get_json()["files"]
    assert [f["path"] for f in files] == ["Spark/sub/a.md"]


# ---------------------------------------------------------------- 管理员不走 /api/v1（review 修复 1）

ADMIN_EMAIL = "admin@example.com"


def _add_admin(root):
    conn = db.open_db(str(root))
    service.create_account(conn, ADMIN_EMAIL, PW, role="admin")
    conn.close()


def _session_rows(root):
    conn = db.open_db(str(root))
    try:
        return conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    finally:
        conn.close()


def test_管理员密码对_api登录也跟密码错一样(client, root, monkeypatch):
    _add_admin(root)
    before = _session_rows(root)
    calls = []
    real = passwords.verify_password
    monkeypatch.setattr(passwords, "verify_password", lambda p, h: calls.append(1) or real(p, h))
    wrong = client.login(email=ADMIN_EMAIL, password="wrong password here")
    right = client.login(email=ADMIN_EMAIL, password=PW)
    nobody = client.login(email="nobody@example.com", password=PW)
    assert len(calls) == 3                                   # 三次都真的算了哈希（不存在的邮箱走 dummy_verify）
    for r in (wrong, right, nobody):
        assert r.status_code == 401 and _err(r) == "login_failed"
    assert right.get_data() == wrong.get_data() == nobody.get_data()          # 逐字节相同
    assert right.headers["Content-Type"] == wrong.headers["Content-Type"]
    assert _session_rows(root) == before                     # 没有生成任何会话


def test_管理员登录照样计入限速(client, root):
    _add_admin(root)
    for _ in range(5):
        r = client.login(email=ADMIN_EMAIL, password=PW)     # 密码是对的，但每次都算一次失败
        assert r.status_code == 401
    r = client.login(email=ADMIN_EMAIL, password=PW)
    assert r.status_code == 429 and _err(r) == "rate_limited"


def test_管理员的旧api令牌无效(client, root):
    _add_admin(root)
    conn = db.open_db(str(root))
    row = conn.execute("SELECT id FROM accounts WHERE email = ?", (ADMIN_EMAIL,)).fetchone()
    from cloud.accounts import sessions
    issued = sessions.issue(conn, row["id"], "旧手机")           # 模拟：以前以普通账号发的令牌，角色后来被直接改成 admin
    conn.close()
    assert client.call("GET", "/api/v1/auth/session", token=issued.token).status_code == 401
    assert client.call("GET", "/api/v1/info", token=issued.token).status_code == 401
    # 同一个令牌在账号还是 user 时是有效的（证明上面失败的原因是角色）
    conn = db.open_db(str(root))
    issued = sessions.issue(conn, row["id"], "新手机")
    conn.execute("UPDATE accounts SET role = 'user' WHERE id = ?", (row["id"],))
    conn.commit()
    conn.close()
    assert client.call("GET", "/api/v1/auth/session", token=issued.token).status_code == 200


def test_管理员改密码被拒(root):
    _add_admin(root)
    conn = db.open_db(str(root))
    aid = conn.execute("SELECT id FROM accounts WHERE email = ?", (ADMIN_EMAIL,)).fetchone()["id"]
    with pytest.raises(service.LoginFailed):
        service.change_password(conn, aid, PW, PW2)
    old = conn.execute("SELECT password_hash FROM accounts WHERE id = ?", (aid,)).fetchone()[0]
    assert passwords.verify_password(PW, old)               # 密码没变
    conn.close()


def test_普通用户不受影响(client):
    tok = client.token()
    r = client.call("POST", "/api/v1/auth/password", token=tok, body={"old_password": PW, "new_password": PW2})
    assert r.status_code == 200
    assert client.login(password=PW2).status_code == 200


def test_管理员照常登录管理后台(root):
    _add_admin(root)
    from cloud.console import app as console_app
    from cloud.console import guard as console_guard
    c = console_app.create_app(str(root)).test_client(use_cookies=False)
    host = "127.0.0.1:8781"
    r = c.get("/login", headers={"Host": host})
    nonce = [x.split(";")[0].split("=", 1)[1] for x in r.headers.getlist("Set-Cookie")
             if x.startswith(console_guard.LOGIN_COOKIE + "=")][0]
    r = c.post("/login", data={"csrf": nonce, "email": ADMIN_EMAIL, "password": PW},
               headers={"Host": host, "Origin": f"http://{host}", "Cookie": f"{console_guard.LOGIN_COOKIE}={nonce}"})
    assert r.status_code == 303
    assert any(x.startswith(console_guard.SESSION_COOKIE + "=") for x in r.headers.getlist("Set-Cookie"))


# ---------------------------------------------------------------- 下载的 Content-Type（review 修复 3）

@pytest.mark.parametrize("name", ["x.html", "x.htm", "x.svg", "x.js", "x.xml", "x.json", "x.txt",
                                  "x.HTML", "x.SVG", "x.svgz", "noext", "x.md.html", "x.png.svg"])
def test_公共_下载_非md非图片一律octet_stream加attachment(client, root, name):
    (root / "public" / "vault" / "Spark" / name).write_bytes(b"<script>alert(1)</script>")
    r = client.call("GET", "/api/v1/public/file", token=client.token(), query={"path": f"Spark/{name}"})
    assert r.status_code == 200
    assert r.headers["Content-Type"] == "application/octet-stream"
    assert r.headers["Content-Disposition"] == "attachment"
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.get_data() == b"<script>alert(1)</script>"


@pytest.mark.parametrize("name", ["x.pdf", "X.PDF", "论文.Pdf"])
def test_公共_下载_pdf发application_pdf加attachment(client, root, name):
    (root / "public" / "vault" / "Spark").mkdir(parents=True, exist_ok=True)
    (root / "public" / "vault" / "Spark" / name).write_bytes(b"%PDF-1.4 <script>alert(1)</script>")
    r = client.call("GET", "/api/v1/public/file", token=client.token(), query={"path": f"Spark/{name}"})
    assert r.status_code == 200
    assert r.headers["Content-Type"] == "application/pdf"
    assert r.headers["Content-Disposition"] == "attachment"
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert "Content-Security-Policy" in r.headers


@pytest.mark.parametrize("name,ctype", [("a.png", "image/png"), ("a.JPG", "image/jpeg"), ("a.jpeg", "image/jpeg"),
                                        ("a.gif", "image/gif"), ("a.webp", "image/webp")])
def test_公共_下载_几种图片照原类型发(client, root, name, ctype):
    (root / "public" / "vault" / "Spark" / name).write_bytes(b"\x89PNG-ish")
    r = client.call("GET", "/api/v1/public/file", token=client.token(), query={"path": f"Spark/{name}"})
    assert r.status_code == 200 and r.headers["Content-Type"] == ctype
    assert "Content-Disposition" not in r.headers


def test_公共_下载_md类型不变且不带attachment(client):
    r = client.call("GET", "/api/v1/public/file", token=client.token(), query={"path": "Spark/sub/a.md"})
    assert r.headers["Content-Type"].startswith("text/markdown") and "Content-Disposition" not in r.headers
