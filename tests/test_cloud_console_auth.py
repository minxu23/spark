"""cloud/console：管理后台的进程、登录、防护（docs/云端第2步方案.md 4.2、4.3 节，7.2 节第 6 批）。

数据根目录、数据库都在 tmp_path 里。页面用 Flask 的测试客户端，Cookie 自己管（看得到每个属性）。
只有一条测真实监听，绑 127.0.0.1 的随机端口（不用 8781）。密码哈希用调小的参数。
测试里的假密码、令牌不打印：断言失败时只报「在不在」。
"""

import hashlib
import http.client
import logging
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import threading
from http.cookies import SimpleCookie

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import config, db  # noqa: E402
from cloud.__main__ import build_parser, main  # noqa: E402
from cloud.accounts import invites, passwords, ratelimit, service, sessions, store  # noqa: E402
from cloud.api.guard import SourceLimiter  # noqa: E402
from cloud.config import CloudConfig, ConsoleConfig  # noqa: E402
from cloud.console import app as console_app  # noqa: E402
from cloud.console import auth, guard, server  # noqa: E402

HOST = "127.0.0.1:8781"
ADMIN = "admin@example.com"
ADMIN2 = "admin2@example.com"
USER = "user@example.com"
OFF = "off@example.com"
PW = "correct horse battery"          # 假密码，只在测试里用
FAST = passwords.Params(n=2 ** 10, r=8, p=1)
_UNSET = object()

# 路由表：(endpoint, 方法)。新加的路由不在这里，test_路由表_每条都归了类 就失败。
PUBLIC = {("login_form", "GET"), ("login_submit", "POST"), ("stylesheet", "GET")}
PROTECTED = {("index", "GET"), ("logout", "POST"),
             # 第 7 批的页面（tests/test_cloud_console_pages.py 另有带数据的逐条检查）
             ("invites_list", "GET"), ("invites_create", "POST"), ("invites_created", "GET"),
             ("invites_revoke", "POST"),
             ("accounts_list", "GET"), ("accounts_disable", "POST"), ("accounts_enable", "POST"),
             ("accounts_revoke_sessions", "POST"),
             ("subscriptions_list", "GET"), ("subscriptions_add", "POST"), ("subscriptions_remove", "POST"),
             ("subscriptions_check", "POST"), ("subscriptions_auto_check", "POST"),
             ("subscriptions_default", "POST"), ("subscriptions_description", "POST"),   # v0.3 第 d 批
             ("jobs_list", "GET"),
             # 第 8 批的费用页（tests/test_cloud_spend.py 另有带数据的检查）
             ("spend_page", "GET"), ("spend_budget", "POST"),
             # Spark Cloud v0.3 第 b 批：广场、推荐（tests/test_cloud_recommend.py 另有带数据的检查）
             ("square_list", "GET"), ("square_hide", "POST"), ("square_unhide", "POST"),
             ("recommend_hide", "POST"), ("recommend_unhide", "POST"),
             # v0.6 批 6a：订阅建议（只有隧道里的 admin；tests/test_cloud_suggestions.py）
             ("suggestions_list", "GET"), ("suggestions_approve", "POST"),
             ("suggestions_reject", "POST"), ("suggestions_reprobe", "POST"),
             # v0.6 批 6d：补取（只有隧道里的 admin；tests/test_cloud_fetch.py）
             ("fetch_show", "GET"), ("fetch_grant", "POST"), ("fetch_revoke", "POST"),
             ("closing_show", "GET"), ("closing_request", "POST"), ("closing_cancel", "POST")}


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", FAST)


@pytest.fixture
def root(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    conn = db.open_db(str(data))
    service.create_account(conn, ADMIN, PW, role="admin")
    service.create_account(conn, ADMIN2, PW, role="admin")
    service.create_account(conn, USER, PW, role="user")
    service.create_account(conn, OFF, PW, role="admin")
    store.set_status(conn, OFF, "disabled")
    conn.close()
    return data


def _conn(root):
    return db.open_db(str(root))


@pytest.fixture
def app(root):
    return console_app.create_app(str(root))


class Browser:
    """测试用的浏览器：自己管 Cookie，POST 默认带同源的 Origin。"""

    def __init__(self, app, host=HOST, scheme="http"):
        self.c = app.test_client(use_cookies=False)
        self.host = host
        self.scheme = scheme
        self.jar = {}
        self.set_cookies = []         # 每次响应的 Set-Cookie 原文

    def req(self, method, path, *, data=None, host=None, origin=_UNSET, cookies=None, headers=None):
        h = {"Host": host or self.host}
        if origin is _UNSET:
            origin = None if method in ("GET", "HEAD") else f"{self.scheme}://{h['Host']}"
        if origin is not None:
            h["Origin"] = origin
        jar = self.jar if cookies is None else cookies
        if jar:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
        h.update(headers or {})
        r = self.c.open(path, method=method, data=data, headers=h, base_url=f"{self.scheme}://{self.host}")
        raw = r.headers.getlist("Set-Cookie")
        self.set_cookies.append(raw)
        if cookies is None:
            for line in raw:
                sc = SimpleCookie()
                sc.load(line)
                for name, m in sc.items():
                    if m["max-age"] == "0" or (m["expires"] and "1970" in m["expires"]) or m.value == "":
                        self.jar.pop(name, None)
                    else:
                        self.jar[name] = m.value
        return r

    def get(self, path, **kw):
        return self.req("GET", path, **kw)

    def post(self, path, **kw):
        return self.req("POST", path, **kw)


def login(b, email=ADMIN, pw=PW):
    b.get("/login")
    nonce = b.jar.get(guard.LOGIN_COOKIE)
    assert nonce
    return b.post("/login", data={"csrf": nonce, "email": email, "password": pw})


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "页面里没有 CSRF 令牌"
    return m.group(1)


def _text(r) -> str:
    return r.get_data(as_text=True)


def _redirected_to_login(r) -> bool:
    return r.status_code == 303 and r.headers.get("Location", "").endswith("/login")


def _live_sessions(root, kind=None):
    conn = _conn(root)
    try:
        sql = "SELECT * FROM sessions WHERE revoked_at IS NULL"
        args = ()
        if kind:
            sql += " AND kind = ?"
            args = (kind,)
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


# ---------------------------------------------------------------- 登录、首页、退出

def test_登录_首页_退出(app, root):
    b = Browser(app)
    r = b.get("/")
    assert _redirected_to_login(r)
    r = b.get("/login")
    assert r.status_code == 200 and "管理员登录" in _text(r)
    r = login(b)
    assert r.status_code == 303 and r.headers["Location"].endswith("/")
    assert guard.SESSION_COOKIE in b.jar and guard.LOGIN_COOKIE not in b.jar
    r = b.get("/")
    assert r.status_code == 200 and ADMIN in _text(r) and "首页" in _text(r)
    assert len(_live_sessions(root, "console")) == 1
    r = b.post("/logout", data={"csrf": csrf_of(_text(r))})
    assert _redirected_to_login(r)
    assert guard.SESSION_COOKIE not in b.jar
    assert _live_sessions(root, "console") == []
    conn = _conn(root)
    actions = [row["action"] for row in conn.execute("SELECT action FROM audit_log ORDER BY id")]
    conn.close()
    assert "console.login" in actions and "console.logout" in actions


def test_已登录再开登录页_跳回首页(app):
    b = Browser(app)
    login(b)
    r = b.get("/login")
    assert r.status_code == 303 and r.headers["Location"].endswith("/")


def test_已登录再登录_旧会话作废(app, root):
    b = Browser(app)
    login(b)
    old = b.jar[guard.SESSION_COOKIE]
    nonce = guard.new_login_nonce()
    r = b.post("/login", data={"csrf": nonce, "email": ADMIN, "password": PW},
               cookies={guard.SESSION_COOKIE: old, guard.LOGIN_COOKIE: nonce})
    assert r.status_code == 303
    rows = _live_sessions(root, "console")
    assert len(rows) == 1 and rows[0]["token_hash"] != hashlib.sha256(old.encode()).hexdigest()


def test_样式表_不登录也能取(app):
    r = Browser(app).get("/static/console.css")
    assert r.status_code == 200 and r.mimetype == "text/css" and b"script-src" in r.data


@pytest.mark.parametrize("email, pw", [
    (USER, PW),                       # 普通用户，密码对
    (OFF, PW),                        # 停用的管理员，密码对
    (ADMIN, "wrong password here"),   # 管理员，密码不对
    ("nobody@example.com", PW),       # 邮箱不存在
    ("not-an-email", PW),             # 邮箱写法不对
])
def test_登录失败_都是同一句话_不发会话(app, root, email, pw):
    b = Browser(app)
    r = login(b, email, pw)
    assert r.status_code == 401
    assert auth.LOGIN_FAILED_MESSAGE in _text(r)
    assert guard.SESSION_COOKIE not in b.jar
    assert _live_sessions(root, "console") == []


def test_普通用户的密码对_也不能登录后台(root):
    conn = _conn(root)
    with pytest.raises(auth.LoginFailed):
        auth.login(conn, USER, PW, source="127.0.0.1")
    conn.close()


def test_登录页回显的邮箱被转义(app):
    b = Browser(app)
    r = login(b, "<script>alert(1)</script>@example.com", "whatever password")
    body = _text(r)
    assert r.status_code == 401
    assert "<script>alert(1)</script>" not in body and "&lt;script&gt;" in body


# ---------------------------------------------------------------- 防越权：路由表枚举

def _routes(app):
    out = set()
    for rule in app.url_map.iter_rules():
        for m in rule.methods - {"HEAD", "OPTIONS"}:
            out.add((rule.endpoint, m))
    return out


def _rule_of(app, endpoint):
    return next(r.rule for r in app.url_map.iter_rules() if r.endpoint == endpoint)


def test_路由表_每条都归了类(app):
    assert _routes(app) == PUBLIC | PROTECTED
    assert {e for e, _ in PUBLIC} == set(console_app.PUBLIC_ENDPOINTS)


def _identities(app, root):
    """四种不该进后台的身份：(名字, Cookie 罐)。"""
    out = [("没登录", {})]
    conn = _conn(root)
    # 角色被降成 user 的原管理员会话：只改 role，不动 auth_epoch，专门测「每次请求查角色」
    b = Browser(app)
    login(b, ADMIN2)
    conn.execute("UPDATE accounts SET role = 'user' WHERE email = ?", (ADMIN2,))
    conn.commit()
    out.append(("降级的管理员", dict(b.jar)))
    # 拿接口令牌（kind=api）当 Cookie
    admin_id = conn.execute("SELECT id FROM accounts WHERE email = ?", (ADMIN,)).fetchone()["id"]
    issued = sessions.issue(conn, admin_id, "测试", kind="api")        # 管理员不能从接口登录了，直接发一个 api 会话
    out.append(("接口令牌当Cookie", {guard.SESSION_COOKIE: issued.token}))
    # 停用的管理员：先登录，再停用
    store.set_status(conn, OFF, "active")
    b2 = Browser(app)
    login(b2, OFF)
    jar = dict(b2.jar)
    store.set_status(conn, OFF, "disabled")
    out.append(("停用的管理员", jar))
    # 停用以后又恢复：会话已经作废，不能复活
    conn.close()
    return out


def test_防越权_每条受保护的路由_四种身份都被挡住(app, root):
    idents = _identities(app, root)
    assert len(idents) == 4
    for endpoint, method in sorted(PROTECTED):
        path = _rule_of(app, endpoint)
        for name, jar in idents:
            b = Browser(app)
            data = None
            if method == "POST":
                tok = jar.get(guard.SESSION_COOKIE)
                data = {"csrf": guard.csrf_for(tok) if tok else "x"}   # CSRF 对得上，只看身份
            r = b.req(method, path, cookies=jar, data=data)
            body = _text(r)
            if method == "GET":
                assert _redirected_to_login(r), (endpoint, name, r.status_code)
            else:
                assert r.status_code == 403, (endpoint, name, r.status_code)
            for secret in (ADMIN, ADMIN2, OFF, "首页"):
                assert secret not in body, (endpoint, name)
    # 接口令牌当 Cookie 的那次 POST /logout 没把接口会话作废
    assert len(_live_sessions(root, "api")) == 1


def test_不认识的路径_没登录也只是跳登录页(app):
    b = Browser(app)
    assert _redirected_to_login(b.get("/nope"))
    assert b.post("/nope", data={}).status_code == 403
    login(b)
    assert b.get("/nope").status_code == 404


def test_console会话_不能当接口令牌用(app, root):
    from cloud.api import app as api_app
    b = Browser(app)
    login(b)
    tok = b.jar[guard.SESSION_COOKIE]
    api = api_app.create_app(str(root), "spark.example.com").test_client()
    r = api.get("/api/v1/auth/session", headers={"Host": "spark.example.com", "Authorization": f"Bearer {tok}"})
    assert r.status_code == 401


def test_降级以后下一次请求就失效(app, root):
    b = Browser(app)
    login(b)
    assert b.get("/").status_code == 200
    conn = _conn(root)
    store.set_role(conn, ADMIN, "user")
    conn.close()
    assert _redirected_to_login(b.get("/"))
    assert guard.SESSION_COOKIE not in b.jar        # 无效的 Cookie 被清掉


def test_只改角色不动epoch_下一次请求也失效(app, root):
    b = Browser(app)
    login(b)
    conn = _conn(root)
    conn.execute("UPDATE accounts SET role = 'user' WHERE email = ?", (ADMIN,))
    conn.commit()
    conn.close()
    assert _redirected_to_login(b.get("/"))


def test_停用以后下一次请求就失效(app, root):
    b = Browser(app)
    login(b)
    conn = _conn(root)
    store.set_status(conn, ADMIN, "disabled")
    store.set_status(conn, ADMIN, "active")       # 恢复了也不复活旧会话
    conn.close()
    assert _redirected_to_login(b.get("/"))


# ---------------------------------------------------------------- CSRF、Origin

def _logged_in(app):
    b = Browser(app)
    login(b)
    r = b.get("/")
    return b, csrf_of(_text(r))


def test_退出_不带CSRF_被拒_会话还在(app, root):
    b, _csrf = _logged_in(app)
    r = b.post("/logout", data={})
    assert r.status_code == 403
    assert len(_live_sessions(root, "console")) == 1
    assert b.get("/").status_code == 200


def test_退出_带别的会话的CSRF_被拒(app, root):
    b, _ = _logged_in(app)
    other, other_csrf = _logged_in(app)
    r = b.post("/logout", data={"csrf": other_csrf})
    assert r.status_code == 403
    assert len(_live_sessions(root, "console")) == 2


@pytest.mark.parametrize("origin", [
    "http://evil.example.com", "null", "http://127.0.0.1:3000", "https://127.0.0.1:8781",
    "http://localhost:8781", None,
])
def test_退出_Origin不同源或没带_被拒(app, root, origin):
    b, csrf = _logged_in(app)
    r = b.post("/logout", data={"csrf": csrf}, origin=origin)
    assert r.status_code == 403
    assert len(_live_sessions(root, "console")) == 1


def test_退出_SecFetchSite跨站_被拒(app, root):
    b, csrf = _logged_in(app)
    r = b.post("/logout", data={"csrf": csrf}, headers={"Sec-Fetch-Site": "same-site"})
    assert r.status_code == 403
    assert len(_live_sessions(root, "console")) == 1
    r = b.post("/logout", data={"csrf": csrf}, headers={"Sec-Fetch-Site": "same-origin"})
    assert _redirected_to_login(r)


@pytest.mark.parametrize("case", ["没带随机值", "随机值对不上", "Origin不同源", "没带Origin"])
def test_登录_防CSRF_被拒_不发会话(app, root, case):
    b = Browser(app)
    b.get("/login")
    nonce = b.jar[guard.LOGIN_COOKIE]
    data = {"csrf": nonce, "email": ADMIN, "password": PW}
    kw = {}
    if case == "没带随机值":
        data.pop("csrf")
    elif case == "随机值对不上":
        data["csrf"] = "x" * 43
    elif case == "Origin不同源":
        kw["origin"] = "http://evil.example.com"
    else:
        kw["origin"] = None
    r = b.post("/login", data=data, **kw)
    assert r.status_code == 403
    assert guard.SESSION_COOKIE not in b.jar
    assert _live_sessions(root, "console") == []


def test_GET不改状态_logout只认POST(app, root):
    b, _ = _logged_in(app)
    r = b.get("/logout")
    assert r.status_code == 405
    assert len(_live_sessions(root, "console")) == 1


# ---------------------------------------------------------------- Host（DNS 重绑定）

@pytest.mark.parametrize("host", [
    "evil.example.com", "evil.example.com:8781", "127.0.0.1.evil.example.com", "10.0.0.5:8781",
    "0.0.0.0:8781", "127.0.0.2:8781", "localhost.:8781", "user@127.0.0.1:8781", "127.0.0.1:0",
    "127.0.0.1:", "spark.example.com",
])
def test_Host不是回环写法_被拒(app, host):
    b = Browser(app)
    for r in (b.get("/login", host=host), b.get("/static/console.css", host=host),
              b.post("/login", host=host, data={})):
        assert r.status_code == 400
        assert "管理员登录" not in _text(r)


@pytest.mark.parametrize("host", ["127.0.0.1:8781", "localhost:8781", "[::1]:8781", "127.0.0.1:18781",
                                  "LOCALHOST:8781", "127.0.0.1"])
def test_Host是回环写法_放行_本地端口可以换(app, host):
    b = Browser(app, host=host)
    assert b.get("/login").status_code == 200
    assert login(b).status_code == 303
    assert b.get("/").status_code == 200


def test_guard_host_ok_没有Host():
    assert not guard.host_ok(None) and not guard.host_ok("")
    assert not guard.host_ok("127.0.0.1:99999") and not guard.host_ok("127.0.0.1:123456")   # 测试客户端造不出来
    assert not guard.host_ok("127.0.0.1:8781\n") and not guard.host_ok(" 127.0.0.1:8781")
    assert not guard.origin_ok(None, HOST, False)


# ---------------------------------------------------------------- Cookie 和库里只存哈希

def _cookie_line(b, name):
    for raw in reversed(b.set_cookies):
        for line in raw:
            if line.startswith(name + "="):
                return line
    return None


def _attrs(line):
    parts = [p.strip() for p in line.split(";")]
    return {p.split("=", 1)[0].lower(): (p.split("=", 1)[1] if "=" in p else True) for p in parts[1:]}


def test_Cookie属性_http上不带Secure(app):
    b = Browser(app)
    login(b)
    a = _attrs(_cookie_line(b, guard.SESSION_COOKIE))
    assert a.get("httponly") is True and a.get("samesite") == "Strict" and a.get("path") == "/"
    assert "secure" not in a
    assert "max-age" not in a and "expires" not in a          # 浏览器关掉就没了；到期由服务端管
    n = _attrs([ln for raw in b.set_cookies for ln in raw if ln.startswith(guard.LOGIN_COOKIE + "=")][0])
    assert n.get("httponly") is True and n.get("samesite") == "Strict" and n.get("path") == "/login"


def test_Cookie属性_https上带Secure(app):
    b = Browser(app, scheme="https")
    login(b)
    a = _attrs(_cookie_line(b, guard.SESSION_COOKIE))
    assert a.get("secure") is True and a.get("httponly") is True and a.get("samesite") == "Strict"


def test_退出时清Cookie(app):
    b, csrf = _logged_in(app)
    b.post("/logout", data={"csrf": csrf})
    a = _attrs(_cookie_line(b, guard.SESSION_COOKIE))
    assert a.get("max-age") == "0" and a.get("httponly") is True and a.get("path") == "/"


def test_库里只有令牌的哈希(app, root):
    b = Browser(app)
    login(b)
    tok = b.jar[guard.SESSION_COOKIE]
    rows = _live_sessions(root, "console")
    assert len(rows) == 1
    assert rows[0]["token_hash"] == hashlib.sha256(tok.encode()).hexdigest()
    conn = _conn(root)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    blob = b"".join(p.read_bytes() for p in pathlib.Path(root).rglob("*") if p.is_file())
    assert tok.encode() not in blob


def test_页面里没有哈希_令牌原文_主机路径(app, root):
    conn = _conn(root)
    invites.create(conn, "invitee@example.com")
    conn.close()
    b = Browser(app)
    bodies = [_text(b.get("/login")), _text(login(b, ADMIN, "wrong password here"))]
    login(b)
    tok = b.jar[guard.SESSION_COOKIE]
    bodies += [_text(b.get("/")), _text(b.get("/nope")), _text(b.get("/static/console.css"))]
    conn = _conn(root)
    secrets_ = [r["password_hash"] for r in conn.execute("SELECT password_hash FROM accounts")]
    secrets_ += [r["token_hash"] for r in conn.execute("SELECT token_hash FROM sessions")]
    secrets_ += [r["code_hash"] for r in conn.execute("SELECT code_hash FROM invites")]
    conn.close()
    secrets_ += [tok, str(root), str(ROOT)]
    for body in bodies:
        for s in secrets_:
            assert s not in body, "页面里出现了不该出现的值"


# ---------------------------------------------------------------- 会话时长

class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self, value=None):
        return self.t if value is None else int(value)


@pytest.fixture
def clock(monkeypatch):
    c = Clock(1_900_000_000)
    for mod in (sessions, auth, ratelimit, store):
        monkeypatch.setattr(mod, "_now", c)
    return c


def test_会话_30分钟不用失效(app, clock):
    b = Browser(app)
    login(b)
    clock.t += sessions.CONSOLE_IDLE_SECONDS - 5
    assert b.get("/").status_code == 200              # 用了一次：顺延
    clock.t += sessions.CONSOLE_IDLE_SECONDS - 5
    assert b.get("/").status_code == 200
    clock.t += sessions.CONSOLE_IDLE_SECONDS
    assert _redirected_to_login(b.get("/"))


def test_会话_一直在用也最长12小时(app, clock):
    b = Browser(app)
    login(b)
    start = clock.t
    while clock.t + 20 * 60 < start + sessions.CONSOLE_MAX_SECONDS:
        clock.t += 20 * 60
        assert b.get("/").status_code == 200
    clock.t = start + sessions.CONSOLE_MAX_SECONDS
    assert _redirected_to_login(b.get("/"))


# ---------------------------------------------------------------- 限速

def test_限速_同一邮箱错5次_第6次密码对也被挡(app, root):
    b = Browser(app)
    for _ in range(ratelimit.MAX_FAILURES):
        assert login(b, ADMIN, "wrong password here").status_code == 401
    r = login(b, ADMIN, PW)
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1
    assert guard.SESSION_COOKIE not in b.jar
    # 跟接口的登录分开记：接口那边照常能登录
    conn = _conn(root)
    service.login(conn, USER, PW)                         # 管理员不走接口登录；普通用户照常
    conn.close()


def test_限速_进程里的总数上限_换邮箱也挡(root):
    app = console_app.create_app(str(root), limiter=SourceLimiter(max_attempts=3, window=900))
    b = Browser(app)
    for i in range(3):
        assert login(b, f"x{i}@example.com", PW).status_code == 401
    r = login(b, ADMIN, PW)
    assert r.status_code == 429
    assert guard.SESSION_COOKIE not in b.jar


def test_默认的总数上限(app):
    lim = app.extensions["spark_console_limiter"]
    assert lim.max_attempts == console_app.LOGIN_MAX_ATTEMPTS and lim.window == 15 * 60


def test_请求体太大_413(app):
    b = Browser(app)
    b.get("/login")
    r = b.post("/login", data={"csrf": b.jar[guard.LOGIN_COOKIE], "email": ADMIN,
                               "password": "x" * (console_app.MAX_BODY_BYTES + 10)})
    assert r.status_code == 413


# ---------------------------------------------------------------- 响应头

def test_响应头(app):
    b = Browser(app)
    login_page = b.get("/login")
    assert b'<meta name="referrer" content="same-origin">' in login_page.data
    login(b)
    for r in (b.get("/"), login_page, b.get("/login"), b.get("/nope"), b.get("/static/console.css"),
              b.get("/", host="evil.example.com")):
        csp = r.headers["Content-Security-Policy"]
        assert "script-src 'none'" in csp and "style-src 'self'" in csp and "frame-ancestors 'none'" in csp
        assert "default-src 'none'" in csp and "form-action 'self'" in csp
        assert r.headers["Cache-Control"] == "no-store"
        assert r.headers["X-Content-Type-Options"] == "nosniff"
        assert r.headers["Referrer-Policy"] == "same-origin"
        assert r.headers["X-Frame-Options"] == "DENY"


def test_日志不带网址参数和密码(app, caplog):
    caplog.set_level(logging.DEBUG)
    b = Browser(app)
    b.get("/login?token=secret-in-url-123")
    login(b, ADMIN, "wrong password here")
    logs = "\n".join(r.getMessage() for r in caplog.records)
    assert "secret-in-url" not in logs and "wrong password here" not in logs and "GET /login 200" in logs


# ---------------------------------------------------------------- 配置和进程

def test_配置_console_port(tmp_path):
    cfg = config.load(None, {config.ENV_DATA_ROOT: str(tmp_path)})
    assert config.load_console(cfg, None, {}).port == 8781 == config.DEFAULT_CONSOLE_PORT
    assert config.load_console(cfg, None, {config.ENV_CONSOLE_PORT: "9001"}).port == 9001
    (tmp_path / "cloud.json").write_text('{"console_port": 9002}', encoding="utf-8")
    cfg = config.load(None, {config.ENV_DATA_ROOT: str(tmp_path)})
    assert config.load_console(cfg, None, {}).port == 9002
    args = build_parser().parse_args(["console", "--data-root", str(tmp_path), "--console-port", "9003"])
    assert config.load_console(cfg, args, {config.ENV_CONSOLE_PORT: "9001"}).port == 9003
    with pytest.raises(config.ConfigError):
        config.load_console(cfg, None, {config.ENV_CONSOLE_PORT: "70000"})


def test_没有改监听地址的选项():
    parser = build_parser()
    sub = next(a for a in parser._actions if a.dest == "command")
    console = sub.choices["console"]
    flags = {s for a in console._actions for s in a.option_strings}
    assert "--console-port" in flags
    assert not flags & {"--host", "--bind", "--listen", "--address", "--console-host"}
    assert server.HOST == "127.0.0.1"


def test_console子命令_交给server_run(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(server, "run", lambda cfg, ccfg: seen.update(root=cfg.data_root, port=ccfg.port) or 0)
    assert main(["console", "--data-root", str(tmp_path), "--console-port", "0"], env={}) == 2   # 端口 0 不合法
    assert main(["console", "--data-root", str(tmp_path)], env={}) == 0
    assert seen == {"root": str(tmp_path), "port": 8781}


def test_真实监听_只绑127_0_0_1(root, caplog):
    caplog.set_level(logging.DEBUG)
    cfg = CloudConfig(data_root=str(root))
    srv = server.build_server(cfg, ConsoleConfig(port=0))
    assert srv.server_address[0] == "127.0.0.1"
    assert srv.server_port != 8781
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        def get(path, host):
            c = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
            c.request("GET", path, headers={"Host": host})
            resp = c.getresponse()
            resp.read()
            hdrs = dict(resp.getheaders())
            c.close()
            return resp.status, hdrs

        status, hdrs = get("/login", f"127.0.0.1:{srv.server_port}")
        assert status == 200 and hdrs["Server"] == "Spark"
        assert "HttpOnly" in hdrs.get("Set-Cookie", "")
        for bad in ("evil.example.com", "127.0.0.1:99999", f"evil.example.com:{srv.server_port}"):
            status, _ = get("/login", bad)
            assert status == 400, bad
        status, _ = get("/?token=secret-in-url-789", f"localhost:{srv.server_port}")
        assert status == 303
    finally:
        srv.shutdown()
        srv.server_close()
    logs = "\n".join(r.getMessage() for r in caplog.records)
    assert "secret-in-url" not in logs


# ---------------------------------------------------------------- 打包：模板和样式表进包

def _bash():
    for p in ("/opt/homebrew/bin/bash", "/usr/local/bin/bash", "/bin/bash"):
        if pathlib.Path(p).exists():
            return p
    return shutil.which("bash") or "bash"


def test_打包脚本带上了模板和样式表(tmp_path):
    """make-release.sh 用 git archive 打 cloud/。在临时仓库里放进 cloud/console/ 的真实文件，提交，打包，看包里有没有。"""
    if not shutil.which("git"):
        pytest.skip("没有 git")
    repo = tmp_path / "repo"
    (repo / "bin").mkdir(parents=True)
    (repo / "bin" / "spark-cloud").write_text("#!/bin/sh\n", encoding="utf-8")
    (repo / "core").mkdir()
    (repo / "core" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "apps" / "summit").mkdir(parents=True)
    (repo / "apps" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "apps" / "summit" / "pipeline.py").write_text("", encoding="utf-8")
    (repo / "apps" / "insight").mkdir()
    for name in ("__init__", "llm", "output_paths", "pipeline", "vault"):
        (repo / "apps" / "insight" / f"{name}.py").write_text("", encoding="utf-8")
    (repo / "requirements.txt").write_text("flask\n", encoding="utf-8")
    (repo / "cloud" / "deploy").mkdir(parents=True)
    shutil.copy2(ROOT / "cloud" / "deploy" / "make-release.sh", repo / "cloud" / "deploy" / "make-release.sh")
    shutil.copytree(ROOT / "cloud" / "console", repo / "cloud" / "console",
                    ignore=shutil.ignore_patterns("__pycache__"))
    expected = sorted(str(p.relative_to(repo)) for p in (repo / "cloud" / "console").rglob("*")
                      if p.is_file() and p.suffix != ".py")
    assert "cloud/console/static/console.css" in expected
    assert {"cloud/console/templates/base.html", "cloud/console/templates/login.html",
            "cloud/console/templates/index.html", "cloud/console/templates/error.html"} <= set(expected)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
           "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]
    for cmd in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "x"]):
        r = subprocess.run(git + cmd, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
    out = tmp_path / "out"
    out.mkdir()
    r = subprocess.run([_bash(), str(repo / "cloud" / "deploy" / "make-release.sh"), "HEAD", str(out)],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    pkg = next(out.glob("spark-*.tar.gz"))
    with tarfile.open(pkg) as tf:
        names = tf.getnames()
    prefix = pkg.name[:-len(".tar.gz")] + "/"
    rel = {n[len(prefix):] for n in names if n.startswith(prefix)}
    for must in expected + ["cloud/console/app.py", "cloud/console/guard.py", "cloud/console/auth.py",
                            "cloud/console/server.py"]:
        assert must in rel, must
