"""管理后台的公网入口（Spark Cloud v0.3 第 d 批，方案 6a）：两步验证、只放行订阅这一块、防重放、会话分开。

数据根目录、数据库都在 tmp_path 里。不起进程、不联网、不开浏览器。Caddy 的那一半在 tests/test_cloud_deploy_console_public.py。
公网请求的写法跟 Caddy 转过来的一样：带 X-Spark-Via: public、X-Forwarded-For: <来源>、Host: <域名>，路径带 /admin 前缀。
"""

import base64
import io
import os
import pathlib
import re
import socket
import sqlite3
import stat
import sys
import threading
import time
import types
from http.cookies import SimpleCookie

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import db  # noqa: E402
from cloud.accounts import passwords, service, sessions, totp  # noqa: E402
from cloud.admin import cli as admin_cli  # noqa: E402
from cloud.admin import totp_cli  # noqa: E402
from cloud.console import app as console_app  # noqa: E402
from cloud.console import auth, guard, server  # noqa: E402
from cloud.public import catalog  # noqa: E402
from cloud.public.library import subscriptions_path  # noqa: E402

DOMAIN = "spark.example.com"
ALIAS = "old.example.com"
TUNNEL_HOST = "127.0.0.1:8781"
IP = "203.0.113.7"
ADMIN = "admin@example.com"
NOTOTP = "admin2@example.com"
USER = "user@example.com"
PW = "correct horse battery"          # 假密码，只在测试里用
FAST = passwords.Params(n=2 ** 10, r=8, p=1)
KEY = bytes(range(32))                # 假钥匙，只在测试里用
SUB_A = "a" * 32
_UNSET = object()

ALLOWED = {"index", "login_form", "login_submit", "logout", "stylesheet", "subscriptions_list", "subscriptions_add",
           "subscriptions_remove", "subscriptions_check", "subscriptions_default", "subscriptions_description",
           "square_list", "square_hide", "square_unhide", "recommend_hide", "recommend_unhide",
           "jobs_list", "spend_page"}


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", FAST)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def deny(*a, **k):
        raise OSError("测试里不许联网")
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)


def _conn(root):
    return db.open_db(str(root))


def _q(root, sql, args=()):
    conn = _conn(root)
    try:
        return [dict(r) for r in conn.execute(sql, args)]
    finally:
        conn.close()


def _id(root, email):
    return _q(root, "SELECT id FROM accounts WHERE email = ?", (email,))[0]["id"]


def _audit(root, since=0):
    return _q(root, "SELECT * FROM audit_log WHERE id > ? ORDER BY id", (since,))


def _last_audit(root):
    rows = _q(root, "SELECT COALESCE(MAX(id), 0) AS m FROM audit_log")
    return rows[0]["m"]


def _setup_totp(root, email=ADMIN, key=KEY) -> bytes:
    """经命令行设动态码，从输出里取设置码（Base32），返回密钥。"""
    out, err = io.StringIO(), io.StringIO()
    args = types.SimpleNamespace(admin_command="admin", action="totp-setup", email=email, key_file="-", reset=False)
    rc = totp_cli.run(args, str(root), out, err, stdin=io.StringIO(base64.b64encode(key).decode() + "\n"))
    assert rc == 0, err.getvalue()
    code = re.search(r"设置码（Base32）：([A-Z2-7]+)", out.getvalue()).group(1)
    return base64.b32decode(code + "=" * (-len(code) % 8))


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(totp_cli.shutil, "which", lambda name: None)       # 不找真的 qrencode
    data = tmp_path / "data"
    data.mkdir()
    conn = db.open_db(str(data))
    service.create_account(conn, ADMIN, PW, role="admin")
    service.create_account(conn, NOTOTP, PW, role="admin")
    service.create_account(conn, USER, PW, role="user")
    path = pathlib.Path(subscriptions_path(str(data)))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[{"id": "%s", "kind": "podcast", "name": "播客甲", "url": "https://feeds.example.com/a.xml",'
                    ' "auto_check": true}]' % SUB_A, encoding="utf-8")
    catalog.reconcile(conn, str(data))
    conn.close()
    return data


@pytest.fixture
def secret(root):
    return _setup_totp(root)


@pytest.fixture
def app(root):
    a = console_app.create_app(str(root), public_hosts=(DOMAIN, ALIAS), totp_key=KEY)
    a.testing = True
    return a


class Browser:
    """测试用浏览器。public=True 时像 Caddy 转过来的请求：带 X-Spark-Via、X-Forwarded-For，路径加 /admin。
    Cookie 自己管（按名字记，Path 另有测试核对）。"""

    def __init__(self, app, public=True, ip=IP, host=None):
        self.c = app.test_client(use_cookies=False)
        self.public = public
        self.ip = ip
        self.host = host or (DOMAIN if public else TUNNEL_HOST)
        self.jar = {}
        self.set_cookies = []

    @property
    def scheme(self):
        return "https" if self.public else "http"

    def req(self, method, path, *, data=None, origin=_UNSET, headers=None, prefix=True):
        h = {"Host": self.host}
        if self.public:
            h["X-Spark-Via"] = "public"
            h["X-Forwarded-For"] = self.ip
            if prefix:
                path = "/admin" + path
        if origin is _UNSET:
            origin = None if method in ("GET", "HEAD") else f"{self.scheme}://{self.host}"
        if origin is not None:
            h["Origin"] = origin
        if self.jar:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.jar.items())
        h.update(headers or {})
        r = self.c.open(path, method=method, data=data, headers=h, base_url=f"http://{self.host}")
        for line in r.headers.getlist("Set-Cookie"):
            self.set_cookies.append(line)
            sc = SimpleCookie()
            sc.load(line)
            for name, m in sc.items():
                if m["max-age"] == "0" or m.value == "":
                    self.jar.pop(name, None)
                else:
                    self.jar[name] = m.value
        return r

    def get(self, path, **kw):
        return self.req("GET", path, **kw)

    def post(self, path, **kw):
        return self.req("POST", path, **kw)

    @property
    def csrf(self):
        return guard.csrf_for(self.jar[guard.SESSION_COOKIE])


def _code(secret, offset=0):
    return totp.code_at(secret, totp.step_of(time.time()) + offset)


def login(b, email=ADMIN, pw=PW, code=None, *, expect=303):
    b.get("/login")
    nonce = b.jar.get(guard.LOGIN_COOKIE)
    assert nonce
    data = {"csrf": nonce, "email": email, "password": pw}
    if code is not None:
        data["code"] = code
    r = b.post("/login", data=data)
    assert r.status_code == expect, (r.status_code, r.get_data(as_text=True)[:300])
    return r


def _text(r):
    return r.get_data(as_text=True)


def _fresh_step(secret):
    """离下一个时间片还有至少 3 秒（免得测试正好跨过 30 秒的边界）。"""
    while time.time() % totp.STEP_SECONDS > totp.STEP_SECONDS - 3:
        time.sleep(0.5)


# ---------------------------------------------------------------- TOTP 本身

@pytest.mark.parametrize("t, expected", [
    (59, "94287082"), (1111111109, "07081804"), (1111111111, "14050471"),
    (1234567890, "89005924"), (2000000000, "69279037"), (20000000000, "65353130"),
])
def test_rfc6238_附录b_sha1向量(t, expected):
    secret = b"12345678901234567890"
    assert totp.code_at(secret, totp.step_of(t), digits=8) == expected
    assert totp.code_at(secret, totp.step_of(t)) == expected[-6:]


def test_核对窗口_前后各一个时间片_不认更远的():
    s = b"x" * 20
    t = 1_000_000_000
    cur = totp.step_of(t)
    for off in (-1, 0, 1):
        assert totp.match_step(s, totp.code_at(s, cur + off), now=t) == cur + off
    for off in (-2, 2):
        assert totp.match_step(s, totp.code_at(s, cur + off), now=t) is None


@pytest.mark.parametrize("bad", ["", "12345", "1234567", "12 345", "١٢٣٤٥٦", "１２３４５６", "12345a", None, 123456])
def test_动态码只认6个ASCII数字(bad):
    assert not totp.code_shape_ok(bad)
    assert totp.match_step(b"x" * 20, bad, now=0) is None


def test_加密_换账号或换钥匙就解不开():
    enc = totp.encrypt_secret(KEY, "acct-a", b"s" * 20)
    assert enc.startswith("v1:") and base64.b64encode(b"s" * 20).decode() not in enc
    assert totp.decrypt_secret(KEY, "acct-a", enc) == b"s" * 20
    with pytest.raises(totp.TotpSecretError):
        totp.decrypt_secret(KEY, "acct-b", enc)
    with pytest.raises(totp.TotpSecretError):
        totp.decrypt_secret(bytes(32), "acct-a", enc)
    assert totp.encrypt_secret(KEY, "acct-a", b"s" * 20) != enc          # 每次的 nonce 不一样


@pytest.mark.parametrize("text", ["", "abc", base64.b64encode(b"x" * 31).decode(), "a\nb"])
def test_钥匙文件写法不对就拒绝(text):
    with pytest.raises(totp.TotpKeyError):
        totp.parse_key(text)


def test_管理后台读钥匙_用systemd的凭据目录(tmp_path):
    assert totp.console_key_path({}) == "/etc/spark/console-totp.key"
    assert totp.console_key_path({"CREDENTIALS_DIRECTORY": str(tmp_path)}) == str(tmp_path / "console-totp.key")
    (tmp_path / "console-totp.key").write_text(base64.b64encode(KEY).decode() + "\n")
    assert server.load_totp_key(str(tmp_path / "console-totp.key")) == KEY
    assert server.load_totp_key(str(tmp_path / "nope")) is None


# ---------------------------------------------------------------- 登录

def test_公网登录_要动态码_Cookie带Secure和Path_会话是公网的_审计带IP(app, root, secret):
    _fresh_step(secret)
    b = Browser(app)
    since = _last_audit(root)
    r = login(b, code=_code(secret))
    assert r.headers["Location"] == "/admin/"
    line = next(x for x in b.set_cookies if x.startswith(guard.SESSION_COOKIE + "="))
    attrs = [a.strip().lower() for a in line.split(";")]
    assert "secure" in attrs and "httponly" in attrs and "path=/admin" in attrs and "samesite=strict" in attrs
    login_line = next(x for x in b.set_cookies if x.startswith(guard.LOGIN_COOKIE + "=") and "Max-Age=3600" in x)
    assert "Path=/admin/login" in login_line and "Secure" in login_line
    s = _q(root, "SELECT device_name, kind, expires_at, created_at FROM sessions WHERE revoked_at IS NULL"
                 " AND account_id = ?", (_id(root, ADMIN),))
    assert [(x["device_name"], x["kind"]) for x in s] == [(auth.PUBLIC_DEVICE_NAME, "console")]
    rows = _audit(root, since)
    assert [x["action"] for x in rows] == ["console.login"]
    assert f"via=public ip={IP}" in rows[0]["detail"]
    assert b.get("/subscriptions").status_code == 200
    assert b.get("/").headers["Location"] == "/admin/subscriptions"


def test_公网会话_最长12小时(app, root, secret):
    _fresh_step(secret)
    b = Browser(app)
    login(b, code=_code(secret))
    tok = b.jar[guard.SESSION_COOKIE]
    conn = _conn(root)
    try:
        created = conn.execute("SELECT created_at FROM sessions WHERE device_name = ?",
                               (auth.PUBLIC_DEVICE_NAME,)).fetchone()[0]
        t = created
        while t + 20 * 60 < created + 12 * 3600:              # 一直在用：每 20 分钟一次，顺延不超过 12 小时
            t += 20 * 60
            assert auth.current_admin(conn, tok, now=t, public=True) is not None, t - created
        assert auth.current_admin(conn, tok, now=created + 12 * 3600 + 1, public=True) is None
    finally:
        conn.close()


@pytest.mark.parametrize("case", ["no_code", "wrong_code", "wrong_pw", "unknown", "user"])
def test_公网登录失败_同一句话_审计写IP邮箱和哪一步_不写动态码(app, root, secret, case):
    _fresh_step(secret)
    b = Browser(app)
    good = _code(secret)
    wrong = f"{(int(good) + 1) % 1000000:06d}"
    email, pw, code, step = {
        "no_code": (ADMIN, PW, None, "totp"), "wrong_code": (ADMIN, PW, wrong, "totp"),
        "wrong_pw": (ADMIN, "wrong password!!", good, "password"), "unknown": ("nobody@example.com", PW, good, "password"),
        "user": (USER, PW, good, "password")}[case]
    since = _last_audit(root)
    r = login(b, email, pw, code, expect=401)
    assert auth.PUBLIC_FAILED_MESSAGE in _text(r)
    assert guard.SESSION_COOKIE not in b.jar
    rows = _audit(root, since)
    assert [x["action"] for x in rows] == ["console.login_failed"]
    d = rows[0]["detail"]
    assert f"ip={IP}" in d and f"email={email}" in d and f"step={step}" in d and "via=public" in d
    assert good not in d and wrong not in d and PW not in d


def test_没设动态码的管理员_公网拒绝_跟密码错一句话_隧道照常(app, root):
    b = Browser(app)
    since = _last_audit(root)
    r1 = login(b, NOTOTP, PW, "123456", expect=401)
    assert "step=no_totp" in _audit(root, since)[0]["detail"]
    r2 = login(Browser(app), NOTOTP, "wrong password!!", "123456", expect=401)
    # 密码对、没设动态码，跟密码错，回的页面逐字一样（不当核对密码的口子）
    strip = lambda r: re.sub(r'name="csrf" value="[^"]*"', "", _text(r))     # 登录页的随机值每个浏览器不同
    assert strip(r1) == strip(r2)
    assert auth.PUBLIC_FAILED_MESSAGE in _text(r1) and "还没设两步验证的，先在主机上设" in _text(r1)
    login(Browser(app, public=False), NOTOTP, PW)          # 隧道登录不变


def test_限速_动态码错也算_5次以后锁住_对的也进不去_每次都写审计(app, root, secret):
    _fresh_step(secret)
    good = _code(secret)
    wrong = f"{(int(good) + 1) % 1000000:06d}"
    since = _last_audit(root)
    for _ in range(3):
        login(Browser(app), ADMIN, PW, wrong, expect=401)
    for _ in range(2):
        login(Browser(app), ADMIN, "wrong password!!", good, expect=401)
    r = login(Browser(app), ADMIN, PW, good, expect=429)
    assert int(r.headers["Retry-After"]) > 0
    steps = [re.search(r"step=(\w+)", x["detail"]).group(1) for x in _audit(root, since)]
    assert steps == ["totp"] * 3 + ["password"] * 2 + ["rate_limited"]
    # 别的来源不受这个来源的锁影响；隧道（127.0.0.1）也不受影响
    login(Browser(app, ip="198.51.100.9"), ADMIN, PW, good)
    login(Browser(app, public=False), ADMIN, PW)


def test_限速_锁到窗口过去为止(app, root, secret, monkeypatch):
    _fresh_step(secret)
    t0 = int(time.time())
    clock = {"t": t0}
    monkeypatch.setattr(auth, "_now", lambda v=None: clock["t"] if v is None else int(v))
    for _ in range(5):
        login(Browser(app), ADMIN, PW, "000000" if _code(secret) != "000000" else "111111", expect=401)
    clock["t"] = t0 + 15 * 60 - 1
    login(Browser(app), ADMIN, PW, "000000", expect=429)
    clock["t"] = t0 + 15 * 60 + 1
    code = totp.code_at(secret, totp.step_of(clock["t"]))
    login(Browser(app), ADMIN, PW, code)


def test_进程里的总数上限_公网另记_不占隧道的名额(root, secret):
    a = console_app.create_app(str(root), public_hosts=(DOMAIN,), totp_key=KEY,
                               limiter=console_app.SourceLimiter(max_attempts=2, window=900))
    for _ in range(2):
        login(Browser(a, ip=f"198.51.100.{_ + 1}"), ADMIN, PW, "000000" if _code(secret) != "000000" else "1",
              expect=401)
    since = _last_audit(root)
    for _ in range(3):
        login(Browser(a, ip="198.51.100.50"), ADMIN, PW, _code(secret), expect=429)
    login(Browser(a, ip="198.51.100.51"), ADMIN, PW, _code(secret), expect=429)
    # 被总数上限挡下的：每个来源每个窗口只写一条审计
    rows = _audit(root, since)
    assert [re.search(r"ip=(\S+)", x["detail"]).group(1) for x in rows] == ["198.51.100.50", "198.51.100.51"]
    assert all("step=throttled" in x["detail"] for x in rows)
    login(Browser(a, public=False), ADMIN, PW)


def test_管理后台没有发信设置的页面():
    a = console_app.create_app("/nonexistent")
    assert not [r.rule for r in a.url_map.iter_rules() if "mail" in r.rule or "mail" in r.endpoint]


def test_没有钥匙_公网登录一律失败_隧道照常(root, secret):
    a = console_app.create_app(str(root), public_hosts=(DOMAIN,), totp_key=None)
    since = _last_audit(root)
    login(Browser(a), ADMIN, PW, _code(secret), expect=401)
    assert "step=totp_key" in _audit(root, since)[0]["detail"]
    login(Browser(a, public=False), ADMIN, PW)


# ---------------------------------------------------------------- 防重放

def test_同一个动态码只能用一次_更早的时间片也拒绝(app, root, secret):
    _fresh_step(secret)
    code = _code(secret)
    b = Browser(app)
    login(b, code=code)
    b.post("/logout", data={"csrf": b.csrf})
    since = _last_audit(root)
    r = login(Browser(app), code=code, expect=401)
    assert auth.PUBLIC_FAILED_MESSAGE in _text(r)
    assert "step=totp_replay" in _audit(root, since)[0]["detail"]
    # 上一个时间片的码（在窗口里，算法上对得上）也拒绝
    login(Browser(app), code=_code(secret, -1), expect=401)
    assert _q(root, "SELECT totp_last_step FROM accounts WHERE email = ?", (ADMIN,))[0]["totp_last_step"] \
        == totp.step_of(time.time())
    # 下一个时间片的码可以（窗口 +1）
    login(Browser(app), code=_code(secret, 1))


def test_两个并发登录用同一个码_只有一个成功(root, secret):
    _fresh_step(secret)
    code = _code(secret)
    barrier = threading.Barrier(2)
    results = []

    def go(n):
        conn = _conn(root)
        try:
            barrier.wait()
            auth.login_public(conn, ADMIN, PW, code, KEY, source=f"198.51.100.{n}", source_ip=f"198.51.100.{n}")
            results.append("ok")
        except auth.LoginFailed as e:
            results.append(e.step)
        finally:
            conn.close()

    threads = [threading.Thread(target=go, args=(n,)) for n in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(results) == ["ok", "totp_replay"]
    assert len(_q(root, "SELECT id FROM sessions WHERE device_name = ?", (auth.PUBLIC_DEVICE_NAME,))) == 1


# ---------------------------------------------------------------- 会话分开

def test_隧道发的会话_在公网上无效_反过来也一样(app, root, secret):
    _fresh_step(secret)
    tunnel = Browser(app, public=False)
    login(tunnel, ADMIN, PW)
    pub = Browser(app)
    pub.jar[guard.SESSION_COOKIE] = tunnel.jar[guard.SESSION_COOKIE]
    r = pub.get("/subscriptions")
    assert r.status_code == 303 and r.headers["Location"] == "/admin/login"
    r = pub.post("/subscriptions/check", data={"csrf": guard.csrf_for(tunnel.jar[guard.SESSION_COOKIE]), "sub_id": SUB_A})
    assert r.status_code == 403
    public = Browser(app)
    login(public, code=_code(secret))
    back = Browser(app, public=False)
    back.jar[guard.SESSION_COOKIE] = public.jar[guard.SESSION_COOKIE]
    assert back.get("/accounts").status_code == 303
    assert tunnel.get("/accounts").status_code == 200


# ---------------------------------------------------------------- 白名单

def test_白名单就是这几条(app):
    assert console_app.PUBLIC_MODE_ENDPOINTS == ALLOWED
    endpoints = {r.endpoint for r in app.url_map.iter_rules()}
    assert ALLOWED <= endpoints
    for name in ("accounts_list", "invites_list", "spend_budget", "subscriptions_auto_check", "accounts_disable",
                 "invites_create"):
        assert name in endpoints and name not in ALLOWED


@pytest.mark.parametrize("logged_in", [False, True])
def test_白名单以外_每条路由GET和POST都是404_登没登录一样_库没变(app, root, secret, logged_in):
    _fresh_step(secret)
    b = Browser(app)
    if logged_in:
        login(b, code=_code(secret))
    csrf = b.csrf if logged_in else "x"
    conn = _conn(root)
    before = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0], \
        conn.execute("SELECT COUNT(*) FROM admin_requests").fetchone()[0]
    conn.close()
    checked = 0
    rules = list(app.url_map.iter_rules())
    for rule in rules:
        for method in ("GET", "POST"):
            if any(r.rule == rule.rule and r.endpoint in ALLOWED and method in r.methods for r in rules):
                continue
            r = b.req(method, rule.rule, data={"csrf": csrf, "sub_id": SUB_A, "budget_usd": "1",
                                               "account_id": "x", "value": "off"})
            assert r.status_code == 404, (rule.rule, method, r.status_code)
            checked += 1
    assert checked > 25
    conn = _conn(root)
    after = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0], \
        conn.execute("SELECT COUNT(*) FROM admin_requests").fetchone()[0]
    conn.close()
    assert after == before


@pytest.mark.parametrize("path", ["/", "/accounts", "/login", "/static/console.css", "/admin", "/adminx/login",
                                  "/admin//accounts", "/admin/nope", "/admin/static/x.css", "/admin/../accounts"])
def test_公网_前缀不对或不认识的路径_404(app, path):
    r = Browser(app).get(path, prefix=False)
    assert r.status_code == 404, (path, r.status_code)


def test_样式表_登录页_公网能打开(app):
    b = Browser(app)
    assert b.get("/static/console.css").status_code == 200
    r = b.get("/login")
    assert r.status_code == 200 and 'name="code"' in _text(r)
    assert 'name="code"' not in _text(Browser(app, public=False).get("/login"))


def test_费用页_公网只读一个数和上限_改上限404(app, root, secret):
    _fresh_step(secret)
    b = Browser(app)
    login(b, code=_code(secret))
    page = _text(b.get("/spend"))
    assert "每月上限" in page and "budget_usd" not in page and "/spend/budget" not in page
    assert "最近的预算事件" not in page
    since = _last_audit(root)
    r = b.post("/spend/budget", data={"csrf": b.csrf, "budget_usd": "1"})
    assert r.status_code == 404
    assert _audit(root, since) == []
    assert _q(root, "SELECT COUNT(*) AS n FROM server_settings")[0]["n"] == 0


def test_公网页面里的链接_表单_跳转都带admin前缀_导航只有三项(app, root, secret):
    _fresh_step(secret)
    b = Browser(app)
    r = b.get("/subscriptions")
    assert r.headers["Location"] == "/admin/login"
    login(b, code=_code(secret))
    for path in ("/subscriptions", "/jobs", "/spend", "/login", "/nope"):
        page = _text(b.get(path))
        refs = re.findall(r'(?:href|action|src)="([^"]*)"', page)
        assert refs, path
        assert all(x.startswith("/admin/") for x in refs), (path, [x for x in refs if not x.startswith("/admin/")])
    nav = _text(b.get("/subscriptions")).split('<nav class="nav">')[1].split("</nav>")[0]
    assert re.findall(r'href="([^"]+)"', nav) == ["/admin/subscriptions", "/admin/square", "/admin/jobs", "/admin/spend"]
    page = _text(b.get("/subscriptions"))
    assert "/subscriptions/auto-check" not in page
    for path, form in (("/subscriptions/check", {"sub_id": SUB_A}), ("/subscriptions/default", {"sub_id": SUB_A, "value": "on"}),
                       ("/subscriptions/description", {"sub_id": SUB_A, "description": "x"})):
        r = b.post(path, data=dict(form, csrf=b.csrf))
        assert r.status_code == 303 and r.headers["Location"].startswith("/admin/subscriptions"), path
    r = b.post("/logout", data={"csrf": b.csrf})
    assert r.headers["Location"] == "/admin/login"


def test_公网的每个改动都写审计_带来源IP(app, root, secret):
    _fresh_step(secret)
    b = Browser(app)
    login(b, code=_code(secret))
    me = _id(root, ADMIN)
    cases = [
        ("/subscriptions/add", {"url": "https://feeds.example.com/new.xml", "kind": "papers", "name": "论文"},
         "admin_request.submit"),
        ("/subscriptions/check", {"sub_id": SUB_A}, "admin_request.submit"),
        ("/subscriptions/default", {"sub_id": SUB_A, "value": "on"}, "catalog.set_default"),
        ("/subscriptions/description", {"sub_id": SUB_A, "description": "一段简介"}, "catalog.set_description"),
        ("/subscriptions/remove", {"sub_id": SUB_A}, "admin_request.submit"),
        ("/logout", {}, "console.logout"),
    ]
    for path, form, action in cases:
        since = _last_audit(root)
        r = b.post(path, data=dict(form, csrf=b.csrf))
        assert r.status_code == 303, (path, r.status_code)
        rows = _audit(root, since)
        assert [(x["action"], x["actor"]) for x in rows] == [(action, me)], path
        assert rows[0]["detail"].endswith(f" via=public ip={IP}"), rows[0]["detail"]
    assert _q(root, "SELECT description FROM public_catalog WHERE sub_id = ?", (SUB_A,))[0]["description"] == "一段简介"


# ---------------------------------------------------------------- 伪造的头、Host、Origin

@pytest.mark.parametrize("value", ["public", "tunnel", "", "0", "none"])
def test_带了X_Spark_Via_不管什么值都是公网模式(app, root, value):
    c = app.test_client(use_cookies=False)
    for path in ("/accounts", "/admin/accounts"):
        r = c.get(path, headers={"Host": DOMAIN, "X-Spark-Via": value})
        assert r.status_code == 404, (value, path)
    r = c.get("/admin/login", headers={"Host": DOMAIN, "X-Spark-Via": value})
    assert r.status_code == 200 and 'name="code"' in _text(r)
    # 隧道的写法加上这个头：一样当公网（只能收紧，不能放宽）
    r = c.get("/accounts", headers={"Host": TUNNEL_HOST, "X-Spark-Via": value})
    assert r.status_code == 404


def test_公网模式_Host要是站点域名_没配就一律400(root):
    a = console_app.create_app(str(root), public_hosts=(DOMAIN, ALIAS), totp_key=KEY)
    for host, code in ((DOMAIN, 200), (ALIAS, 200), ("evil.example.net", 400), (TUNNEL_HOST, 400), ("", 400)):
        r = a.test_client().get("/admin/login", headers={"Host": host, "X-Spark-Via": "public"})
        assert r.status_code == code, host
    empty = console_app.create_app(str(root), totp_key=KEY)
    assert empty.test_client().get("/admin/login", headers={"Host": DOMAIN, "X-Spark-Via": "public"}).status_code == 400
    # 没带头：照旧只认本机地址，域名 400（Caddy 漏了这个头也到不了全权模式）
    assert a.test_client().get("/login", headers={"Host": DOMAIN}).status_code == 400


@pytest.mark.parametrize("origin", [f"http://{DOMAIN}", "https://evil.example.net", f"http://{TUNNEL_HOST}", None])
def test_公网模式_Origin要是https加本域名(app, root, secret, origin):
    _fresh_step(secret)
    b = Browser(app)
    login(b, code=_code(secret))
    r = b.post("/subscriptions/check", data={"csrf": b.csrf, "sub_id": SUB_A}, origin=origin)
    assert r.status_code == 403


# ---------------------------------------------------------------- 密钥不外露

def test_密钥不进页面_审计_日志_账号列表(app, root, caplog):
    caplog.set_level("DEBUG")
    out = io.StringIO()
    args = types.SimpleNamespace(admin_command="admin", action="totp-setup", email=ADMIN, key_file="-", reset=False)
    assert totp_cli.run(args, str(root), out, io.StringIO(), stdin=io.StringIO(base64.b64encode(KEY).decode())) == 0
    code = re.search(r"设置码（Base32）：([A-Z2-7]+)", out.getvalue()).group(1)
    stored = _q(root, "SELECT totp_secret_enc FROM accounts WHERE email = ?", (ADMIN,))[0]["totp_secret_enc"]
    assert stored.startswith("v1:") and code not in stored
    secret = base64.b32decode(code + "=" * (-len(code) % 8))
    _fresh_step(secret)
    secrets_ = (code, stored, stored[3:20], secret.hex())
    pub = Browser(app)
    login(pub, code=_code(secret))
    tun = Browser(app, public=False)
    login(tun)
    pages = [pub.get(p) for p in ("/subscriptions", "/jobs", "/spend")] + \
        [tun.get(p) for p in ("/", "/accounts", "/subscriptions", "/jobs", "/spend", "/square", "/invites")]
    for r in pages:
        assert r.status_code == 200
        assert not any(s in _text(r) for s in secrets_)
    for row in _q(root, "SELECT detail, target, actor FROM audit_log"):
        assert not any(s in str(row) for s in secrets_)
    assert not any(s in caplog.text for s in secrets_)
    acc = io.StringIO()
    assert admin_cli.run(types.SimpleNamespace(admin_command="account", action="list"), str(root), acc,
                         io.StringIO()) == 0
    assert not any(s in acc.getvalue() for s in secrets_)


def test_接口的账号对象里没有动态码的字段(root, secret):
    from cloud.accounts import store
    conn = _conn(root)
    try:
        got = store.get(conn, ADMIN)
    finally:
        conn.close()
    assert not any("totp" in k for k in got)


# ---------------------------------------------------------------- 命令行 totp-setup / totp-clear

def _cli(root, action, email=ADMIN, *, key=KEY, reset=False, yes=False, key_file="-"):
    out, err = io.StringIO(), io.StringIO()
    args = types.SimpleNamespace(admin_command="admin", action=action, email=email, key_file=key_file,
                                 reset=reset, yes=yes)
    rc = totp_cli.run(args, str(root), out, err,
                      stdin=io.StringIO(base64.b64encode(key).decode() + "\n" if key is not None else ""))
    return rc, out.getvalue(), err.getvalue()


def test_命令行_设过的不加reset拒绝_reset换新密钥并作废管理后台会话(app, root, secret):
    rc, out, err = _cli(root, "totp-setup")
    assert rc == 1 and "--reset" in err and "设置码" not in out
    _fresh_step(secret)
    b = Browser(app)
    login(b, code=_code(secret))
    api = None
    conn = _conn(root)
    try:
        api = sessions.issue(conn, _id(root, ADMIN), "手机")
    finally:
        conn.close()
    since = _last_audit(root)
    rc, out, err = _cli(root, "totp-setup", reset=True)
    assert rc == 0 and "设置码" in out and "otpauth://totp/" in out
    assert b.get("/subscriptions").status_code == 303                       # 公网会话作废了
    conn = _conn(root)
    try:
        assert sessions.validate(conn, api.token) is not None             # 接口令牌不动
    finally:
        conn.close()
    rows = _audit(root, since)
    assert [x["action"] for x in rows] == ["console.totp_setup"] and "reset=1" in rows[0]["detail"]
    # 旧密钥的码不再对
    login(Browser(app), code=_code(secret, 1), expect=401)


def test_命令行_clear要yes_清掉以后公网拒绝(app, root, secret):
    rc, _, err = _cli(root, "totp-clear")
    assert rc == 1 and "--yes" in err
    assert _q(root, "SELECT totp_secret_enc FROM accounts WHERE email = ?", (ADMIN,))[0]["totp_secret_enc"]
    since = _last_audit(root)
    rc, out, _ = _cli(root, "totp-clear", yes=True)
    assert rc == 0
    assert _q(root, "SELECT totp_secret_enc FROM accounts WHERE email = ?", (ADMIN,))[0]["totp_secret_enc"] is None
    assert [x["action"] for x in _audit(root, since)] == ["console.totp_clear"]
    since = _last_audit(root)
    r = login(Browser(app), code=_code(secret, 1), expect=401)
    assert auth.PUBLIC_FAILED_MESSAGE in _text(r)
    assert "step=no_totp" in _audit(root, since)[0]["detail"]


@pytest.mark.parametrize("email", [USER, "nobody@example.com"])
def test_命令行_只给在用的管理员设(root, email):
    rc, out, err = _cli(root, "totp-setup", email)
    assert rc == 1 and "设置码" not in out


def test_命令行_钥匙不对或读不到_什么都不改(root, tmp_path):
    rc, out, err = _cli(root, "totp-setup", key=b"short")
    assert rc == 1 and "钥匙文件不对" in err
    rc, out, err = _cli(root, "totp-setup", key_file=str(tmp_path / "nope.key"))
    assert rc == 1 and "不存在" in err
    locked = tmp_path / "locked.key"
    locked.write_text(base64.b64encode(KEY).decode())
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("以 root 跑：权限挡不住")
        rc, out, err = _cli(root, "totp-setup", key_file=str(locked))
        assert rc == 1 and "sudo cat /etc/spark/console-totp.key | spark-admin admin totp-setup" in err
    finally:
        locked.chmod(stat.S_IRUSR | stat.S_IWUSR)
    assert _q(root, "SELECT totp_secret_enc FROM accounts WHERE email = ?", (ADMIN,))[0]["totp_secret_enc"] is None


def test_命令行_有qrencode时链接经标准输入交给它_不在参数里(root, tmp_path, monkeypatch):
    fake = tmp_path / "bin" / "qrencode"
    fake.parent.mkdir()
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{tmp_path}/argv"\ncat > "{tmp_path}/stdin"\necho QRCODE\n')
    fake.chmod(0o755)
    monkeypatch.setattr(totp_cli.shutil, "which", lambda name: str(fake) if name == "qrencode" else None)
    rc, out, err = _cli(root, "totp-setup")
    assert rc == 0, err
    assert "QRCODE" in out
    uri = re.search(r"链接：(\S+)", out).group(1)
    assert (tmp_path / "stdin").read_text() == uri
    argv = (tmp_path / "argv").read_text()
    assert "otpauth" not in argv and "secret" not in argv


def test_命令行_没有qrencode_只显示设置码(root):
    rc, out, err = _cli(root, "totp-setup")
    assert rc == 0 and "没有 qrencode" in out and "设置码（Base32）：" in out


def test_命令行_参数挂上了(root):
    import argparse
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="admin_command")
    admin_cli.add_parsers(sub, lambda x: None)
    a = p.parse_args(["admin", "totp-setup", ADMIN, "--key-file", "-", "--reset"])
    assert (a.action, a.email, a.key_file, a.reset) == ("totp-setup", ADMIN, "-", True)
    a = p.parse_args(["admin", "totp-clear", ADMIN, "--yes"])
    assert (a.action, a.yes) == ("totp-clear", True)
    assert p.parse_args(["admin", "totp-unlock", ADMIN]).action == "totp-unlock"


# ---------------------------------------------------------------- 审查 12-07 补的：账号锁、按 IP 的上限、改成 user 清动态码

def _wrong(secret):
    return f"{(int(_code(secret)) + 500000) % 1000000:06d}"


def test_账号的动态码错满10次_公网锁住_对的也不行_解锁以后能登(app, root, secret):
    _fresh_step(secret)
    for i in range(auth.TOTP_FAIL_CAP):           # 换着 IP，避开按来源的 5 次和按 IP 的 10 次
        login(Browser(app, ip=f"198.51.100.{i + 1}"), ADMIN, PW, _wrong(secret), expect=401)
    since = _last_audit(root)
    r = login(Browser(app, ip="198.51.100.200"), ADMIN, PW, _code(secret), expect=401)
    assert auth.PUBLIC_FAILED_MESSAGE in _text(r)
    assert "step=totp_locked" in _audit(root, since)[0]["detail"]
    assert guard.SESSION_COOKIE not in Browser(app).jar
    # 隧道不受影响
    login(Browser(app, public=False), ADMIN, PW)
    # 主机上解锁（写审计）以后能登
    rc, out, err = _cli(root, "totp-unlock")
    assert rc == 0 and "动态码错 10 次" in out
    rows = _audit(root, since)
    assert rows[-1]["action"] == "console.totp_unlock" and "failures_before=10" in rows[-1]["detail"]
    login(Browser(app, ip="198.51.100.201"), ADMIN, PW, _code(secret))


def test_账号锁_重放也算_reset也算解锁_24小时以前的不算(app, root, secret, monkeypatch):
    conn = _conn(root)
    aid = _id(root, ADMIN)
    t = int(time.time())
    try:
        from cloud.db.connection import transaction
        from cloud.accounts.common import audit
        with transaction(conn):
            for i in range(9):
                audit(conn, "console-public", "console.login_failed", aid, "via=public ip=x email=e step=totp_replay",
                      at=t - 100)
            audit(conn, "console-public", "console.login_failed", aid, "via=public ip=x email=e step=totp",
                  at=t - 24 * 3600 - 5)                                   # 超过 24 小时：不算
            audit(conn, "console-public", "console.login_failed", aid, "via=public ip=x email=e step=password",
                  at=t - 100)                                             # 密码错：不算
        assert auth.totp_failures(conn, aid, t) == 9
        with transaction(conn):
            audit(conn, "console-public", "console.login_failed", aid, "via=public ip=x email=e step=totp", at=t - 50)
        assert auth.totp_failures(conn, aid, t) == 10
    finally:
        conn.close()
    login(Browser(app), ADMIN, PW, _code(secret), expect=401)
    rc, out, err = _cli(root, "totp-setup", reset=True)
    assert rc == 0
    conn = _conn(root)
    try:
        assert auth.totp_failures(conn, aid) == 0
    finally:
        conn.close()


def test_按IP的上限_先于总数_一个IP用不完大家的名额(root, secret):
    a = console_app.create_app(str(root), public_hosts=(DOMAIN,), totp_key=KEY,
                               ip_limiter=console_app.SourceLimiter(max_attempts=2, window=900),
                               limiter=console_app.SourceLimiter(max_attempts=3, window=900))
    _fresh_step(secret)
    bad = _wrong(secret)
    for _ in range(2):
        login(Browser(a, ip="198.51.100.1"), NOTOTP, PW, bad, expect=401)
    for _ in range(5):                                      # 这个 IP 再试：按 IP 挡住，不占总数
        login(Browser(a, ip="198.51.100.1"), NOTOTP, PW, bad, expect=429)
    # 总数还剩 1 次：别的 IP 能登
    login(Browser(a, ip="198.51.100.2"), ADMIN, PW, _code(secret))


def test_set_role改成user_清掉动态码_审计不带密钥(root, secret):
    stored = _q(root, "SELECT totp_secret_enc FROM accounts WHERE email = ?", (ADMIN,))[0]["totp_secret_enc"]
    assert stored
    since = _last_audit(root)
    out, err = io.StringIO(), io.StringIO()
    rc = admin_cli.run(types.SimpleNamespace(admin_command="account", action="set-role", email=ADMIN, role="user"),
                       str(root), out, err)
    assert rc == 0, err.getvalue()
    row = _q(root, "SELECT totp_secret_enc, totp_last_step FROM accounts WHERE email = ?", (ADMIN,))[0]
    assert row == {"totp_secret_enc": None, "totp_last_step": None}
    rows = _audit(root, since)
    assert [x["action"] for x in rows] == ["account.set_role"] and "totp_cleared=1" in rows[0]["detail"]
    assert stored not in str(rows) and stored[3:20] not in str(rows)
    # 升回管理员：没有动态码，公网登录不行，要重新 totp-setup
    rc = admin_cli.run(types.SimpleNamespace(admin_command="account", action="set-role", email=ADMIN, role="admin"),
                       str(root), io.StringIO(), io.StringIO())
    assert rc == 0
    assert _q(root, "SELECT totp_secret_enc FROM accounts WHERE email = ?", (ADMIN,))[0]["totp_secret_enc"] is None


def test_set_role改成editor_不清动态码(root, secret):
    rc = admin_cli.run(types.SimpleNamespace(admin_command="account", action="set-role", email=ADMIN, role="editor"),
                       str(root), io.StringIO(), io.StringIO())
    assert rc == 0
    assert _q(root, "SELECT totp_secret_enc FROM accounts WHERE email = ?", (ADMIN,))[0]["totp_secret_enc"]


# ---------------------------------------------------------------- v0.3 整段审查后修（12-07）

def _seed_failures(root, n, step="totp"):
    from cloud.db.connection import transaction
    from cloud.accounts.common import audit
    conn = _conn(root)
    aid = _id(root, ADMIN)
    try:
        with transaction(conn):
            for _ in range(n):
                audit(conn, "console-public", "console.login_failed", aid,
                      f"via=public ip=x email=e step={step}", at=int(time.time()) - 10)
    finally:
        conn.close()


def test_动态码失败上限_并发登录也不超过上限(root, secret, monkeypatch):
    """审查第 2 条：数失败次数和记这次失败在同一个写事务里。已错 9 次时 8 个并发的错码登录，
    只有 1 个真去核对动态码（记 step=totp），别的都是 totp_locked；总数正好到上限。"""
    _seed_failures(root, auth.TOTP_FAIL_CAP - 1)
    real = totp.match_step

    def slow(*a, **k):
        time.sleep(0.3)                    # 把核对拉长：数完次数到记下失败之间的空档变大，并发的都挤进来
        return real(*a, **k)

    monkeypatch.setattr(totp, "match_step", slow)
    n = 8
    barrier = threading.Barrier(n)
    results = []
    bad = _wrong(secret)

    def go(i):
        conn = _conn(root)
        try:
            barrier.wait()
            auth.login_public(conn, ADMIN, PW, bad, KEY, source=f"198.51.100.{i}", source_ip=f"198.51.100.{i}")
            results.append("ok")
        except auth.LoginFailed as e:
            results.append(e.step)
        finally:
            conn.close()

    threads = [threading.Thread(target=go, args=(i + 1,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert sorted(results) == ["totp"] + ["totp_locked"] * (n - 1), results
    conn = _conn(root)
    try:
        assert auth.totp_failures(conn, _id(root, ADMIN)) == auth.TOTP_FAIL_CAP
    finally:
        conn.close()
    # 每次失败只写一条审计（不因为在事务里写过、出了事务又写一遍）
    rows = _q(root, "SELECT detail FROM audit_log WHERE action = 'console.login_failed' AND detail LIKE '%198.51.100.%'")
    assert len(rows) == n


def test_动态码错_审计只写一条_带IP和step(app, root, secret):
    _fresh_step(secret)
    since = _last_audit(root)
    login(Browser(app), ADMIN, PW, _wrong(secret), expect=401)
    rows = _audit(root, since)
    assert [x["action"] for x in rows] == ["console.login_failed"]
    assert rows[0]["detail"].endswith("step=totp") and f"ip={IP}" in rows[0]["detail"]


def _new_secret(out: str) -> bytes:
    code = re.search(r"设置码（Base32）：([A-Z2-7]+)", out).group(1)
    return base64.b32decode(code + "=" * (-len(code) % 8))


def _last_step(root):
    return _q(root, "SELECT totp_last_step FROM accounts WHERE email = ?", (ADMIN,))[0]["totp_last_step"]


def test_reset以后_同一个时间片里新密钥的码能登(app, root, secret):
    """审查第 3 条：totp-setup --reset 在同一条 UPDATE 里清 totp_last_step。不清的话，重设后 30 秒内
    第一次登录会被当成重放。"""
    _fresh_step(secret)
    login(Browser(app), code=_code(secret))
    assert _last_step(root) == totp.step_of(time.time())
    rc, out, err = _cli(root, "totp-setup", reset=True)
    assert rc == 0, err
    assert _last_step(root) is None
    login(Browser(app, ip="198.51.100.9"), code=_code(_new_secret(out)))


def test_clear以后_totp_last_step也清掉(app, root, secret):
    _fresh_step(secret)
    login(Browser(app), code=_code(secret))
    assert _last_step(root) is not None
    rc, _, err = _cli(root, "totp-clear", yes=True)
    assert rc == 0, err
    assert _last_step(root) is None
    rc, out, err = _cli(root, "totp-setup")
    assert rc == 0, err
    login(Browser(app, ip="198.51.100.9"), code=_code(_new_secret(out)))


def test_公网重复登录_作废旧会话的审计带via和IP(app, root, secret):
    """审查第 7 条：已登录时再登录，旧会话作废；这条 console.logout 也带 via=public 和来源 IP。"""
    _fresh_step(secret)
    b = Browser(app)
    login(b, code=_code(secret))
    old = b.jar[guard.SESSION_COOKIE]
    since = _last_audit(root)
    nonce = guard.new_login_nonce()          # 登录页对已登录的会跳走：直接带上登录 Cookie 提交
    b.jar[guard.LOGIN_COOKIE] = nonce
    r = b.post("/login", data={"csrf": nonce, "email": ADMIN, "password": PW, "code": _code(secret, 1)})
    assert r.status_code == 303, _text(r)[:300]
    assert b.jar[guard.SESSION_COOKIE] != old
    rows = _audit(root, since)
    logout = [x for x in rows if x["action"] == "console.logout"]
    assert len(logout) == 1, rows
    assert logout[0]["detail"].endswith(f" via=public ip={IP}"), logout[0]["detail"]
