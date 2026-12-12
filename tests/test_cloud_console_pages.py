"""cloud/console 的页面：邀请码、账号、公共订阅、任务（docs/云端第2步方案.md 4.3、4.4、4.5 节，7.2 节第 7 批）。

数据根目录、数据库都在 tmp_path 里。页面用 Flask 的测试客户端，Cookie 自己管。不起进程、不开浏览器。
联网的入口（socket.getaddrinfo、socket.socket.connect、socket.create_connection）一律换成抛错：
管理后台进程不该联网，订阅的新增、拿掉、检查只写 admin_requests，由 worker 执行。
测试里的假密码、邀请码、令牌不打印：断言失败时只报「在不在」。
"""

import json
import os
import pathlib
import re
import socket
import sys
from http.cookies import SimpleCookie

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import db  # noqa: E402
from cloud.accounts import invites, passwords, service, sessions, store  # noqa: E402
from cloud.console import app as console_app  # noqa: E402
from cloud.console import guard  # noqa: E402
from cloud.console import invites as invite_pages  # noqa: E402
from cloud.private import vaults  # noqa: E402
from cloud.public import admin_requests, catalog  # noqa: E402
from cloud.public.library import subscriptions_path  # noqa: E402
from cloud.worker import jobs as worker_jobs  # noqa: E402   测试里造任务记录用；后台本身不导入 cloud/worker

HOST = "127.0.0.1:8781"
ADMIN = "admin@example.com"
ADMIN2 = "admin2@example.com"
USER = "user@example.com"
OFF = "off@example.com"
OFFUSER = "dormant@example.com"
PW = "correct horse battery"          # 假密码，只在测试里用
FAST = passwords.Params(n=2 ** 10, r=8, p=1)
SECRET_FILE = "秘密名字XYZ.md"
XSS = "<script>alert(1)</script>"
SUB_A = "a" * 32
SUB_B = "b" * 32
SUB_GONE = "c" * 32
_UNSET = object()

# 第 7 批的路由：(endpoint, 方法)。少一条、多一条都失败（第 6 批的 test_路由表_每条都归了类 管全表）。
PAGES = {("invites_list", "GET"), ("invites_create", "POST"), ("invites_created", "GET"), ("invites_revoke", "POST"),
         ("accounts_list", "GET"), ("accounts_disable", "POST"), ("accounts_enable", "POST"),
         ("accounts_revoke_sessions", "POST"),
         ("subscriptions_list", "GET"), ("subscriptions_add", "POST"), ("subscriptions_remove", "POST"),
         ("subscriptions_check", "POST"), ("subscriptions_auto_check", "POST"), ("subscriptions_default", "POST"),
         ("jobs_list", "GET"),
         ("spend_page", "GET"), ("spend_budget", "POST"),   # 第 8 批（tests/test_cloud_spend.py）
         ("square_list", "GET"), ("square_hide", "POST"), ("square_unhide", "POST"),   # v0.3 第 b 批（tests/test_cloud_recommend.py）
         ("recommend_hide", "POST"), ("recommend_unhide", "POST"),
         ("subscriptions_description", "POST"),
         ("suggestions_list", "GET"), ("suggestions_approve", "POST"),   # v0.6 批 6a（tests/test_cloud_suggestions.py）
         ("suggestions_reject", "POST"), ("suggestions_reprobe", "POST"),   # v0.3 第 d 批
         ("fetch_show", "GET"), ("fetch_grant", "POST"), ("fetch_revoke", "POST"),
         ("closing_show", "GET"), ("closing_request", "POST"), ("closing_cancel", "POST")}   # v0.6 批 6d（tests/test_cloud_fetch.py）（tests/test_cloud_console_public.py）
BASE = {("index", "GET"), ("logout", "POST"), ("login_form", "GET"), ("login_submit", "POST"), ("stylesheet", "GET")}


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", FAST)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """联网一律抛错，并记下有没有人试过。"""
    tried = []

    def deny(*a, **k):
        tried.append(1)
        raise OSError("测试里不许联网")

    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    return tried


def _write_subs(root, items):
    path = pathlib.Path(subscriptions_path(str(root)))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")


def _conn(root):
    return db.open_db(str(root))


def _id(root, email):
    conn = _conn(root)
    try:
        return conn.execute("SELECT id FROM accounts WHERE email = ?", (email,)).fetchone()["id"]
    finally:
        conn.close()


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
    service.create_account(conn, OFFUSER, PW, role="user")
    store.set_status(conn, OFFUSER, "disabled")
    # 公共订阅：两条在用，一条拿掉的。subscriptions.json 里带 output_dir、folder（主机路径），页面上不能出现
    _write_subs(data, [
        {"id": SUB_A, "kind": "podcast", "name": "播客甲" + XSS, "url": "https://feeds.example.com/a.xml",
         "output_dir": str(data / "public" / "vault" / "Spark"), "folder": "播客/播客甲", "auto_check": True},
        {"id": SUB_GONE, "kind": "track", "name": "旧的", "url": "https://example.com/gone",
         "output_dir": str(data / "public" / "vault" / "Spark"), "folder": "信息/旧的", "auto_check": True},
        {"id": SUB_B, "kind": "track", "name": "资讯乙", "url": "https://example.com/b",
         "output_dir": str(data / "public" / "vault" / "Spark"), "folder": "信息/资讯乙", "auto_check": False},
    ])
    catalog.reconcile(conn, str(data))
    _write_subs(data, [
        {"id": SUB_A, "kind": "podcast", "name": "播客甲" + XSS, "url": "https://feeds.example.com/a.xml",
         "output_dir": str(data / "public" / "vault" / "Spark"), "folder": "播客/播客甲", "auto_check": True},
        {"id": SUB_B, "kind": "track", "name": "资讯乙", "url": "https://example.com/b",
         "output_dir": str(data / "public" / "vault" / "Spark"), "folder": "信息/资讯乙", "auto_check": False},
    ])
    catalog.reconcile(conn, str(data))
    user_id = conn.execute("SELECT id FROM accounts WHERE email = ?", (USER,)).fetchone()["id"]
    conn.execute("INSERT INTO follows (account_id, sub_id, source, followed_at) VALUES (?, ?, 'user', 1)",
                 (user_id, SUB_A))
    conn.execute("INSERT INTO follows (account_id, sub_id, source, followed_at) VALUES (?, ?, 'user', 1)",
                 (user_id, SUB_GONE))
    # 一条失败的任务：原因里带主机路径和 <script>
    jid = worker_jobs.start(conn, sub_id=SUB_A, sub_name="播客甲", kind="podcast", trigger="schedule")
    worker_jobs.finish(conn, jid, status="failed", counts={"found": 3, "pending_fetch": 2},
                       error=f"写不进 {data}/public/vault/Spark/x.md {XSS}")
    jid = worker_jobs.start(conn, sub_id=SUB_B, sub_name="资讯乙", kind="track", trigger="admin")
    worker_jobs.finish(conn, jid, status="ok", counts={"found": 1, "processed": 1})
    admin_requests.beat(conn, "heartbeat", "123")
    conn.close()
    # 用户的私有库：一个名字特别的文件
    (data / "users").mkdir(mode=0o700)
    pv = vaults.locate(str(data), user_id)
    vaults.ensure(pv)
    (pathlib.Path(pv.spark_dir) / "笔记" / SECRET_FILE).write_text("私有内容" * 10, encoding="utf-8")
    return data


@pytest.fixture
def app(root):
    return console_app.create_app(str(root))


class Browser:
    """测试用的浏览器：自己管 Cookie，POST 默认带同源的 Origin。"""

    def __init__(self, app, host=HOST):
        self.c = app.test_client(use_cookies=False)
        self.host = host
        self.jar = {}

    def req(self, method, path, *, data=None, origin=_UNSET, cookies=None, headers=None):
        h = {"Host": self.host}
        if origin is _UNSET:
            origin = None if method in ("GET", "HEAD") else f"http://{self.host}"
        if origin is not None:
            h["Origin"] = origin
        jar = self.jar if cookies is None else cookies
        if jar:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
        h.update(headers or {})
        r = self.c.open(path, method=method, data=data, headers=h, base_url=f"http://{self.host}")
        if cookies is None:
            for line in r.headers.getlist("Set-Cookie"):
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


def login(b, email=ADMIN, pw=PW):
    b.get("/login")
    nonce = b.jar.get(guard.LOGIN_COOKIE)
    assert nonce
    r = b.post("/login", data={"csrf": nonce, "email": email, "password": pw})
    assert r.status_code == 303
    return b


def _text(r) -> str:
    return r.get_data(as_text=True)


def _redirected_to_login(r) -> bool:
    return r.status_code == 303 and r.headers.get("Location", "").endswith("/login")


def _admin(app):
    return login(Browser(app))


def _audit(root, since=0):
    conn = _conn(root)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM audit_log WHERE id > ? ORDER BY id", (since,))]
    finally:
        conn.close()


def _last_audit_id(root):
    conn = _conn(root)
    try:
        return conn.execute("SELECT COALESCE(MAX(id), 0) FROM audit_log").fetchone()[0]
    finally:
        conn.close()


def _snapshot(root):
    """管理动作会改的全部东西。"""
    conn = _conn(root)
    try:
        return {
            "audit": conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0],
            "invites": [tuple(r) for r in conn.execute("SELECT id, revoked_at FROM invites ORDER BY id")],
            "requests": [tuple(r) for r in conn.execute("SELECT id, action, payload FROM admin_requests ORDER BY id")],
            "catalog": [tuple(r) for r in conn.execute("SELECT sub_id, is_default, status FROM public_catalog"
                                                       " ORDER BY sub_id")],
            "accounts": [tuple(r) for r in conn.execute("SELECT id, status, auth_epoch FROM accounts ORDER BY id")],
            "sessions": [tuple(r) for r in conn.execute("SELECT id, revoked_at FROM sessions ORDER BY id")],
            "settings": [tuple(r) for r in conn.execute("SELECT key, value FROM server_settings ORDER BY key")],
        }
    finally:
        conn.close()


def _new_invite(root, email="pending@example.com"):
    conn = _conn(root)
    try:
        return invites.create(conn, email)
    finally:
        conn.close()


def _valid_forms(root):
    """每条 POST 一份「内容本身合法」的表单（不含 csrf）。"""
    inv = _new_invite(root)
    return {
        "invites_create": {"email": "new@example.com", "days": "7"},
        "invites_revoke": {"invite_id": inv.invite_id},
        "accounts_disable": {"account_id": _id(root, USER)},
        "accounts_enable": {"account_id": _id(root, OFFUSER)},
        "accounts_revoke_sessions": {"account_id": _id(root, USER)},
        "subscriptions_add": {"url": "https://feeds.example.com/new.xml", "kind": "podcast", "name": "新播客"},
        "subscriptions_remove": {"sub_id": SUB_A},
        "subscriptions_check": {"sub_id": SUB_A},
        "subscriptions_auto_check": {"sub_id": SUB_A, "value": "off"},
        "subscriptions_default": {"sub_id": SUB_A, "value": "on"},
        "subscriptions_description": {"sub_id": SUB_A, "description": "简介"},
        "spend_budget": {"budget_usd": "750"},
        "square_hide": {"path": "Spark/播客/播客甲/x.md"},
        "square_unhide": {"path": "Spark/播客/播客甲/x.md"},
        "recommend_hide": {"rec_id": "a" * 32},
        "recommend_unhide": {"rec_id": "a" * 32},
        "suggestions_approve": {"id": "a" * 32},
        "suggestions_reject": {"id": "a" * 32, "note": "不合适"},
        "suggestions_reprobe": {"id": "a" * 32},
        "fetch_grant": {"email": "nobody@example.com"},
        "fetch_revoke": {"id": "a" * 32},
        "closing_request": {"email": "nobody@example.com", "confirm": "yes"},
        "closing_cancel": {"id": "a" * 32},
        "logout": {},
    }


def _rule_of(app, endpoint):
    return next(r.rule for r in app.url_map.iter_rules() if r.endpoint == endpoint)


def _routes(app):
    out = set()
    for rule in app.url_map.iter_rules():
        for m in rule.methods - {"HEAD", "OPTIONS"}:
            out.add((rule.endpoint, m))
    return out


# ---------------------------------------------------------------- 路由表、防越权

def test_路由表_第7批的页面都在_没有路径参数(app):
    assert _routes(app) == PAGES | BASE
    for rule in app.url_map.iter_rules():
        assert "<" not in rule.rule, rule.rule        # id 一律放在表单里，路由表枚举能直接请求
    assert not {e for e, _ in PAGES} & set(console_app.PUBLIC_ENDPOINTS)


def _identities(app, root):
    """不该进后台的四种身份：(名字, Cookie 罐)。"""
    out = [("没登录", {})]
    conn = _conn(root)
    b = login(Browser(app), ADMIN2)
    conn.execute("UPDATE accounts SET role = 'user' WHERE email = ?", (ADMIN2,))      # 只改角色，不动 epoch
    conn.commit()
    out.append(("降级的管理员", dict(b.jar)))
    admin_id = conn.execute("SELECT id FROM accounts WHERE email = ?", (ADMIN,)).fetchone()["id"]
    issued = sessions.issue(conn, admin_id, "测试", kind="api")        # 管理员不能从接口登录了，直接发一个 api 会话
    out.append(("接口令牌当Cookie", {guard.SESSION_COOKIE: issued.token}))
    store.set_status(conn, OFF, "active")
    b2 = login(Browser(app), OFF)
    jar = dict(b2.jar)
    store.set_status(conn, OFF, "disabled")
    out.append(("停用的管理员", jar))
    conn.close()
    return out


def test_防越权_每个页面_四种身份都被挡住_没有数据_库没变(app, root):
    forms = _valid_forms(root)
    idents = _identities(app, root)
    before = _snapshot(root)
    leaks = ["播客甲", "资讯乙", ADMIN, USER, "pending@example.com", SECRET_FILE, "写不进", str(root)]
    for endpoint, method in sorted(PAGES | {("index", "GET"), ("logout", "POST")}):
        path = _rule_of(app, endpoint)
        for name, jar in idents:
            data = None
            if method == "POST":
                tok = jar.get(guard.SESSION_COOKIE)
                data = dict(forms[endpoint], csrf=guard.csrf_for(tok) if tok else "x")   # CSRF 对得上，只看身份
            r = Browser(app).req(method, path, cookies=jar, data=data)
            if method == "GET":
                assert _redirected_to_login(r), (endpoint, name, r.status_code)
            else:
                assert r.status_code == 403, (endpoint, name, r.status_code)
            body = _text(r)
            for s in leaks:
                assert s not in body, (endpoint, name)
    assert _snapshot(root) == before


@pytest.mark.parametrize("case", ["没带CSRF", "别的会话的CSRF", "Origin不同源", "没带Origin", "跨站SecFetchSite"])
def test_每个POST_防CSRF_被拒_库没变(app, root, case):
    forms = _valid_forms(root)
    b = _admin(app)
    other = login(Browser(app), ADMIN2)
    before = _snapshot(root)
    for endpoint, form in sorted(forms.items()):
        if endpoint == "logout":
            continue
        data = dict(form, csrf=b.csrf)
        kw = {}
        if case == "没带CSRF":
            data.pop("csrf")
        elif case == "别的会话的CSRF":
            data["csrf"] = other.csrf
        elif case == "Origin不同源":
            kw["origin"] = "http://evil.example.com"
        elif case == "没带Origin":
            kw["origin"] = None
        else:
            kw["headers"] = {"Sec-Fetch-Site": "cross-site"}
        r = b.post(_rule_of(app, endpoint), data=data, **kw)
        assert r.status_code == 403, (endpoint, case, r.status_code)
    assert _snapshot(root) == before


def test_GET不改状态_POST路由不接GET(app, root):
    b = _admin(app)
    before = _snapshot(root)
    for endpoint, method in PAGES:
        if method == "POST":
            assert b.get(_rule_of(app, endpoint)).status_code == 405, endpoint
    for path in ("/invites", "/accounts", "/subscriptions", "/jobs", "/jobs?status=failed", "/"):
        assert b.get(path).status_code == 200, path
    after = _snapshot(root)
    assert after["requests"] == before["requests"] and after["invites"] == before["invites"]
    assert after["catalog"] == before["catalog"] and after["accounts"] == before["accounts"]


def test_管理员被降级_下一次提交就被拒(app, root):
    b = _admin(app)
    csrf = b.csrf
    conn = _conn(root)
    conn.execute("UPDATE accounts SET role = 'user' WHERE email = ?", (ADMIN,))
    conn.commit()
    conn.close()
    before = _snapshot(root)
    r = b.post("/invites/create", data={"csrf": csrf, "email": "x@example.com", "days": "7"})
    assert r.status_code == 403
    assert _snapshot(root) == before


def _all_pages(b):
    return [_text(b.get(p)) for p in ("/", "/invites", "/accounts", "/subscriptions", "/jobs",
                                      "/jobs?status=failed")]


def test_页面里没有哈希_令牌_主机路径_私有文件名(app, root):
    _new_invite(root)
    b = _admin(app)
    bodies = _all_pages(b)
    conn = _conn(root)
    secrets_ = [r["password_hash"] for r in conn.execute("SELECT password_hash FROM accounts")]
    secrets_ += [r["token_hash"] for r in conn.execute("SELECT token_hash FROM sessions")]
    secrets_ += [r["code_hash"] for r in conn.execute("SELECT code_hash FROM invites")]
    conn.close()
    secrets_ += [b.jar[guard.SESSION_COOKIE], str(root), str(ROOT), "output_dir", "播客/播客甲",
                 SECRET_FILE, "秘密名字"]
    for body in bodies:
        for s in secrets_:
            assert s not in body, "页面里出现了不该出现的值"
        assert 'type="password"' not in body          # 后台不接收任何密码


def test_外来文字都被转义(app, root):
    conn = _conn(root)
    admin_id = _id(root, ADMIN)
    rid = admin_requests.submit(conn, "sub_check", {"sub_id": SUB_A}, admin_id)
    admin_requests.claim_next(conn)
    admin_requests.finish(conn, rid, ok=False, result=f"出错 {XSS}")
    invites.create(conn, f"{XSS}@example.com")
    conn.close()
    b = _admin(app)
    for body in _all_pages(b):
        assert XSS not in body and "<script" not in body
    assert "&lt;script&gt;" in _text(b.get("/subscriptions"))
    assert "&lt;script&gt;" in _text(b.get("/jobs"))
    assert "&lt;script&gt;" in _text(b.get("/invites"))


# ---------------------------------------------------------------- 邀请码

def _create(b, email="friend@example.com", days="7"):
    return b.post("/invites/create", data={"csrf": b.csrf, "email": email, "days": days})


def test_发邀请码_码只在结果页出现一次(app, root):
    b = _admin(app)
    since = _last_audit_id(root)
    r = _create(b)
    assert r.status_code == 303
    loc = r.headers["Location"]
    assert loc.startswith("/invites/created?k=")
    page1 = _text(b.get(loc))
    m = re.search(r'<p class="code">([^<]+)</p>', page1)
    assert m, "结果页没有邀请码"
    code = m.group(1)
    assert "friend@example.com" in page1
    # 码能用：对这个邮箱有效
    conn = _conn(root)
    invites.check(conn, code, "friend@example.com")
    conn.close()
    # 码不在重定向里、不在发码那次的响应里
    assert code not in loc and code not in _text(r)
    # 刷新、后退再前进：都不再出现
    for _ in range(2):
        again = b.get(loc)
        assert again.status_code == 410 and code not in _text(again) and "已经显示过" in _text(again)
    for body in _all_pages(b):
        assert code not in body
    # 审计：一条 invite.create，actor 是管理员的账号 id，里面没有原文
    rows = _audit(root, since)
    assert [(x["action"], x["actor"]) for x in rows] == [("invite.create", _id(root, ADMIN))]
    assert code not in json.dumps(rows, ensure_ascii=False)
    # 库里没有原文（含 WAL）
    conn = _conn(root)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    blob = b"".join(p.read_bytes() for p in pathlib.Path(root).rglob("*") if p.is_file())
    assert code.encode() not in blob
    assert len(app.extensions["spark_console_codes"]) == 0


def test_邀请码结果页_别的会话取不到_也不顶掉(app, root):
    b = _admin(app)
    other = login(Browser(app), ADMIN2)
    loc = _create(b).headers["Location"]
    r = other.get(loc)
    assert r.status_code == 410 and '<p class="code">' not in _text(r)
    assert '<p class="code">' in _text(b.get(loc))        # 本人还能取到那一次


def test_邀请码结果页_过期不显示():
    t = [1000.0]
    codes = invite_pages.OneTimeCodes(ttl=60, clock=lambda: t[0])
    k = codes.put("s1", {"code": "x"})
    t[0] += 61
    assert codes.take("s1", k) is None and len(codes) == 0
    k = codes.put("s1", {"code": "y"})
    assert codes.take("s2", k) is None and codes.take("s1", "nope") is None and codes.take("s1", "x" * 200) is None
    assert codes.take("s1", k) == {"code": "y"} and codes.take("s1", k) is None


@pytest.mark.parametrize("email, days", [("friend@example.com", "0"), ("friend@example.com", "31"),
                                         ("friend@example.com", "abc"), ("friend@example.com", ""),
                                         ("not-an-email", "7"), ("", "7")])
def test_发邀请码_输入不对_400_没发(app, root, email, days):
    b = _admin(app)
    before = _snapshot(root)
    r = _create(b, email, days)
    assert r.status_code == 400 and "<h1>邀请码</h1>" in _text(r)
    assert _snapshot(root) == before


def test_邀请码列表和作废(app, root):
    inv = _new_invite(root, "pending@example.com")
    b = _admin(app)
    page = _text(b.get("/invites"))
    assert "pending@example.com" in page and "没用过" in page and inv.invite_id in page
    since = _last_audit_id(root)
    r = b.post("/invites/revoke", data={"csrf": b.csrf, "invite_id": inv.invite_id})
    assert r.status_code == 303 and r.headers["Location"] == "/invites?msg=revoked"
    assert "已作废" in _text(b.get("/invites?msg=revoked"))
    rows = _audit(root, since)
    assert [(x["action"], x["actor"]) for x in rows] == [("invite.revoke", _id(root, ADMIN))]
    conn = _conn(root)
    with pytest.raises(invites.InviteInvalid):
        invites.check(conn, inv.code, "pending@example.com")
    conn.close()
    # 再作废一次、作废不存在的：409，不记审计
    for iid in (inv.invite_id, "f" * 32):
        r = b.post("/invites/revoke", data={"csrf": b.csrf, "invite_id": iid})
        assert r.status_code == 409
    assert b.post("/invites/revoke", data={"csrf": b.csrf}).status_code == 400
    assert len(_audit(root, since)) == 1


# ---------------------------------------------------------------- 账号

def test_账号页_只有邮箱状态时间和私有库的数目(app, root):
    b = _admin(app)
    page = _text(b.get("/accounts"))
    for email in (ADMIN, ADMIN2, USER, OFF):
        assert email in page
    assert "已停用" in page and "（你自己）" in page
    # 用户的私有库：骨架里只有报告/.layout 一个标记文件，加上一个笔记
    row = re.search(re.escape(USER) + r".*?</tr>", page, re.S).group(0)
    nums = re.findall(r"<td>(\d+)</td>", row)
    assert nums == ["2"], nums
    assert "B</td>" in row or "KB</td>" in row
    assert SECRET_FILE not in page and "秘密名字" not in page and "笔记" not in page
    # 私有库还没建的账号显示「—」
    admin_row = re.search(re.escape(ADMIN2) + r".*?</tr>", page, re.S).group(0)
    assert admin_row.count("<td>—</td>") == 3      # 昵称、私有库文件数、私有库大小


def test_账号页_私有库里的符号链接不跟随(app, root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    for i in range(5):
        (outside / f"o{i}.md").write_text("x", encoding="utf-8")
    pv = vaults.locate(str(root), _id(root, USER))
    os.symlink(outside, pathlib.Path(pv.spark_dir) / "笔记" / "link")
    os.symlink(outside / "o0.md", pathlib.Path(pv.spark_dir) / "笔记" / "l.md")
    page = _text(_admin(app).get("/accounts"))
    row = re.search(re.escape(USER) + r".*?</tr>", page, re.S).group(0)
    assert re.findall(r"<td>(\d+)</td>", row) == ["2"]


def test_停用_恢复_作废会话_都有审计_actor是管理员(app, root):
    conn = _conn(root)
    _acct, issued = service.login(conn, USER, PW)      # 用户的接口令牌
    conn.close()
    b = _admin(app)
    uid = _id(root, USER)
    me = _id(root, ADMIN)
    since = _last_audit_id(root)
    r = b.post("/accounts/disable", data={"csrf": b.csrf, "account_id": uid})
    assert r.status_code == 303
    conn = _conn(root)
    assert sessions.validate(conn, issued.token) is None
    assert store.get(conn, USER)["status"] == "disabled"
    conn.close()
    r = b.post("/accounts/enable", data={"csrf": b.csrf, "account_id": uid})
    assert r.status_code == 303
    conn = _conn(root)
    assert store.get(conn, USER)["status"] == "active"
    assert sessions.validate(conn, issued.token) is None      # 旧令牌不复活
    _acct, issued2 = service.login(conn, USER, PW)
    conn.close()
    r = b.post("/accounts/revoke-sessions", data={"csrf": b.csrf, "account_id": uid})
    assert r.status_code == 303
    conn = _conn(root)
    assert sessions.validate(conn, issued2.token) is None
    conn.close()
    rows = [x for x in _audit(root, since) if x["action"] != "login"]     # 中间用户自己登录了一次
    assert [(x["action"], x["actor"], x["target"]) for x in rows] == [
        ("account.disable", me, uid), ("account.enable", me, uid), ("session.revoke_all", me, uid)]
    # 私有库还在
    pv = vaults.locate(str(root), uid)
    assert (pathlib.Path(pv.spark_dir) / "笔记" / SECRET_FILE).is_file()


@pytest.mark.parametrize("path", ["/accounts/disable", "/accounts/enable", "/accounts/revoke-sessions"])
def test_不能对自己操作(app, root, path):
    b = _admin(app)
    before = _snapshot(root)
    r = b.post(path, data={"csrf": b.csrf, "account_id": _id(root, ADMIN)})
    assert r.status_code == 409
    assert _snapshot(root) == before
    assert b.get("/accounts").status_code == 200


def test_账号操作_没有这个账号_或缺id(app, root):
    b = _admin(app)
    before = _snapshot(root)
    assert b.post("/accounts/disable", data={"csrf": b.csrf, "account_id": "f" * 32}).status_code == 404
    assert b.post("/accounts/disable", data={"csrf": b.csrf}).status_code == 400
    assert _snapshot(root) == before


def test_后台没有改角色和重设密码的入口(app):
    rules = " ".join(r.rule for r in app.url_map.iter_rules())
    for word in ("role", "password", "reset"):
        assert word not in rules


# ---------------------------------------------------------------- 公共订阅

def test_订阅页_列表内容(app, root):
    page = _text(_admin(app).get("/subscriptions"))
    assert "播客甲&lt;script&gt;" in page and "资讯乙" in page
    active = page.split("<h2>已拿掉</h2>")[0]
    removed = page.split("<h2>已拿掉</h2>")[1].split("<h2>最近的管理请求</h2>")[0]
    assert "旧的" in removed and "旧的" not in active
    row_a = re.search(r"播客甲.*?</tr>", active, re.S).group(0)
    assert "<td>1</td>" in row_a                 # 关注人数
    assert "failed" in row_a and "&lt;数据根目录&gt;" in row_a   # 最近结果，路径换成占位
    assert "暂停自动检查" in row_a
    row_b = re.search(r"资讯乙.*?</tr>", active, re.S).group(0)
    assert "<td>暂停</td>" in row_b and "恢复自动检查" in row_b and "ok" in row_b
    assert "https://feeds.example.com/a.xml" not in page     # 列表不显示订阅链接（链接里可能有私密参数）


def _requests(root):
    conn = _conn(root)
    try:
        return admin_requests.recent(conn, 100)
    finally:
        conn.close()


def test_新增订阅_只写admin_requests_不联网_有审计(app, root, no_network):
    b = _admin(app)
    since = _last_audit_id(root)
    subs_before = pathlib.Path(subscriptions_path(str(root))).read_bytes()
    r = b.post("/subscriptions/add", data={"csrf": b.csrf, "url": "https://feeds.example.com/new.xml?token=s3cr3t",
                                           "kind": "podcast", "name": "新播客"})
    assert r.status_code == 303 and r.headers["Location"] == "/subscriptions?msg=queued"
    reqs = _requests(root)
    assert len(reqs) == 1
    q = reqs[0]
    assert q["action"] == "sub_add" and q["status"] == "pending" and q["requested_by"] == _id(root, ADMIN)
    assert q["payload"]["url"] == "https://feeds.example.com/new.xml?token=s3cr3t"
    assert q["payload"]["kind"] == "podcast" and q["payload"]["name"] == "新播客"
    assert no_network == []
    assert pathlib.Path(subscriptions_path(str(root))).read_bytes() == subs_before
    rows = _audit(root, since)
    assert [(x["action"], x["actor"]) for x in rows] == [("admin_request.submit", _id(root, ADMIN))]
    assert q["id"] in rows[0]["detail"] and "s3cr3t" not in rows[0]["detail"]
    page = _text(b.get("/subscriptions?msg=queued"))
    assert "已排队" in page


@pytest.mark.parametrize("url, kind", [("ftp://example.com/x", "podcast"), ("https://u:p@example.com/x", "podcast"),
                                       ("", "podcast"), ("https://example.com/x", "video"),
                                       ("https://example.com/" + "x" * 3000, "podcast"),
                                       ("javascript:alert(1)", "track")])
def test_新增订阅_写法不对_400_不排队(app, root, url, kind):
    b = _admin(app)
    before = _snapshot(root)
    r = b.post("/subscriptions/add", data={"csrf": b.csrf, "url": url, "kind": kind, "name": ""})
    assert r.status_code == 400 and "没有提交" in _text(r)
    assert _snapshot(root) == before


@pytest.mark.parametrize("path, extra, action, payload", [
    ("/subscriptions/remove", {}, "sub_remove", {"sub_id": SUB_A}),
    ("/subscriptions/check", {}, "sub_check", {"sub_id": SUB_A}),
    ("/subscriptions/auto-check", {"value": "off"}, "sub_auto_check", {"sub_id": SUB_A, "auto_check": False}),
    ("/subscriptions/auto-check", {"value": "on"}, "sub_auto_check", {"sub_id": SUB_A, "auto_check": True}),
])
def test_拿掉_检查_自动检查开关_只排队_有审计(app, root, no_network, path, extra, action, payload):
    b = _admin(app)
    since = _last_audit_id(root)
    r = b.post(path, data=dict(extra, csrf=b.csrf, sub_id=SUB_A))
    assert r.status_code == 303
    reqs = _requests(root)
    assert [(q["action"], q["payload"], q["status"], q["requested_by"]) for q in reqs] == [
        (action, payload, "pending", _id(root, ADMIN))]
    rows = _audit(root, since)
    assert [(x["action"], x["actor"], x["target"]) for x in rows] == [
        ("admin_request.submit", _id(root, ADMIN), SUB_A)]
    assert no_network == []
    conn = _conn(root)
    assert catalog.get(conn, SUB_A)["status"] == "active"       # 后台自己不改目录
    conn.close()


@pytest.mark.parametrize("path, form, code", [
    ("/subscriptions/remove", {"sub_id": SUB_GONE}, 404),
    ("/subscriptions/check", {"sub_id": "f" * 32}, 404),
    ("/subscriptions/check", {}, 400),
    ("/subscriptions/auto-check", {"sub_id": SUB_A, "value": "maybe"}, 400),
    ("/subscriptions/auto-check", {"sub_id": SUB_A}, 400),
    ("/subscriptions/default", {"sub_id": SUB_A, "value": ""}, 400),
    ("/subscriptions/default", {"sub_id": SUB_GONE, "value": "on"}, 404),
    ("/subscriptions/default", {"sub_id": "f" * 32, "value": "off"}, 404),
    ("/subscriptions/default", {"value": "on"}, 400),
])
def test_订阅操作_对象不对_拒_库没变(app, root, path, form, code):
    b = _admin(app)
    before = _snapshot(root)
    r = b.post(path, data=dict(form, csrf=b.csrf))
    assert r.status_code == code
    assert _snapshot(root) == before


def test_默认关注开关_只改数据库_立刻生效_有审计(app, root):
    b = _admin(app)
    me = _id(root, ADMIN)
    since = _last_audit_id(root)
    r = b.post("/subscriptions/default", data={"csrf": b.csrf, "sub_id": SUB_B, "value": "on"})
    assert r.status_code == 303
    conn = _conn(root)
    assert catalog.get(conn, SUB_B)["is_default"] is True
    conn.close()
    # 新注册的人马上套上；已有用户不套
    conn = _conn(root)
    inv = invites.create(conn, "late@example.com")
    conn.close()
    conn = _conn(root)
    service.register(conn, inv.code, "late@example.com", PW)
    late = conn.execute("SELECT id FROM accounts WHERE email = 'late@example.com'").fetchone()
    assert SUB_B in [r["sub_id"] for r in conn.execute("SELECT sub_id FROM follows WHERE account_id = ?",
                                                         (late["id"],))]
    assert conn.execute("SELECT COUNT(*) FROM follows WHERE account_id = ? AND sub_id = ?",
                        (_id(root, USER), SUB_B)).fetchone()[0] == 0
    conn.close()
    r = b.post("/subscriptions/default", data={"csrf": b.csrf, "sub_id": SUB_B, "value": "off"})
    assert r.status_code == 303
    rows = [x for x in _audit(root, since) if x["action"] == "catalog.set_default"]
    assert [(x["actor"], x["target"], x["detail"]) for x in rows] == [
        (me, SUB_B, "is_default=1"), (me, SUB_B, "is_default=0")]
    assert _requests(root) == []          # 默认关注不经 worker
    page = _text(b.get("/subscriptions"))
    assert "已取消默认关注" not in page   # 消息只跟着重定向来的那一次


def test_拿掉的订阅_还能取消默认(app, root):
    conn = _conn(root)
    conn.execute("UPDATE public_catalog SET is_default = 1 WHERE sub_id = ?", (SUB_GONE,))
    conn.commit()
    conn.close()
    b = _admin(app)
    assert "取消默认" in _text(b.get("/subscriptions")).split("<h2>已拿掉</h2>")[1]
    r = b.post("/subscriptions/default", data={"csrf": b.csrf, "sub_id": SUB_GONE, "value": "off"})
    assert r.status_code == 303
    conn = _conn(root)
    assert catalog.get(conn, SUB_GONE)["is_default"] is False
    conn.close()


def test_排队中的请求_订阅页标已排队_请求结果显示(app, root):
    b = _admin(app)
    b.post("/subscriptions/check", data={"csrf": b.csrf, "sub_id": SUB_B})
    page = _text(b.get("/subscriptions"))
    row_b = re.search(r"资讯乙.*?</tr>", page.split("<h2>已拿掉</h2>")[0], re.S).group(0)
    assert "已排队：立刻检查" in row_b
    conn = _conn(root)
    req = admin_requests.claim_next(conn)
    admin_requests.finish(conn, req["id"], ok=True, result=f"检查完了 {root}/public/x")
    conn.close()
    page = _text(b.get("/subscriptions"))
    assert "检查完了" in page and str(root) not in page and "完成" in page


def test_订阅列表文件坏了_页面照常(app, root):
    pathlib.Path(subscriptions_path(str(root))).write_text("{坏的", encoding="utf-8")
    page = _text(_admin(app).get("/subscriptions"))
    assert "播客甲" in page and "<td>—</td>" in page


# ---------------------------------------------------------------- 任务

def test_任务页_失败和等补取单列_心跳_按状态筛(app, root):
    b = _admin(app)
    page = _text(b.get("/jobs"))
    failed = page.split("<h2>失败的</h2>")[1].split("<h2>等补取的</h2>")[0]
    waiting = page.split("<h2>等补取的</h2>")[1].split("<h2>最近的任务</h2>")[0]
    recent = page.split("<h2>最近的任务</h2>")[1]
    assert "播客甲" in failed and "资讯乙" not in failed
    assert "播客甲" in waiting and "资讯乙" not in waiting
    assert "播客甲" in recent and "资讯乙" in recent
    assert "&lt;数据根目录&gt;" in failed and str(root) not in page
    beat = page.split("<h2>worker 心跳</h2>")[1].split("</table>")[0]
    assert "UTC" in beat
    only_ok = _text(b.get("/jobs?status=ok")).split("<h2>最近的任务</h2>")[1]
    assert "资讯乙" in only_ok and "播客甲" not in only_ok
    junk = _text(b.get("/jobs?status=' OR 1=1 --")).split("<h2>最近的任务</h2>")[1]
    assert "资讯乙" in junk and "播客甲" in junk            # 不认识的状态当「全部」


def test_首页_有各项数目和心跳(app, root):
    _new_invite(root)
    page = _text(_admin(app).get("/"))
    assert "没用过的邀请码</th><td>1</td>" in page
    assert "公共订阅（在用）</th><td>2</td>" in page
    assert "失败的任务</th><td>1</td>" in page
    assert "worker 心跳" in page


# ---------------------------------------------------------------- 审计总表

def test_每个管理动作都有一条审计_actor是管理员的账号id(app, root):
    forms = _valid_forms(root)
    b = _admin(app)
    me = _id(root, ADMIN)
    expected = {"invites_create": "invite.create", "invites_revoke": "invite.revoke",
                "accounts_disable": "account.disable", "accounts_enable": "account.enable",
                "accounts_revoke_sessions": "session.revoke_all", "subscriptions_add": "admin_request.submit",
                "subscriptions_remove": "admin_request.submit", "subscriptions_check": "admin_request.submit",
                "subscriptions_auto_check": "admin_request.submit", "subscriptions_default": "catalog.set_default",
                "subscriptions_description": "catalog.set_description", "spend_budget": "budget.set"}
    own = {"square_hide", "square_unhide", "recommend_hide", "recommend_unhide",   # 审计在 tests/test_cloud_recommend.py 里核对
           "suggestions_approve", "suggestions_reject", "suggestions_reprobe",   # 审计在 tests/test_cloud_suggestions.py 里核对
           "fetch_grant", "fetch_revoke", "closing_request", "closing_cancel"}                                                   # 审计在 tests/test_cloud_fetch.py 里核对
    assert set(expected) == {e for e, m in PAGES if m == "POST"} - own
    for endpoint, action in expected.items():
        since = _last_audit_id(root)
        r = b.post(_rule_of(app, endpoint), data=dict(forms[endpoint], csrf=b.csrf))
        assert r.status_code == 303, (endpoint, r.status_code)
        rows = _audit(root, since)
        assert [(x["action"], x["actor"]) for x in rows] == [(action, me)], endpoint


# ---------------------------------------------------------------- 审查后补的三条

@pytest.mark.parametrize("path, email", [
    ("/accounts/enable", OFF),          # 恢复停用的管理员
    ("/accounts/disable", ADMIN2),      # 停用别的管理员
])
def test_后台不能停用或恢复管理员_409_库没变_不写审计(app, root, path, email):
    b = _admin(app)
    before = _snapshot(root)
    r = b.post(path, data={"csrf": b.csrf, "account_id": _id(root, email)})
    assert r.status_code == 409 and "管理员账号只能用主机命令改" in _text(r)
    assert _snapshot(root) == before
    conn = _conn(root)
    row = store.get(conn, email)
    conn.close()
    assert row["role"] == "admin" and row["status"] == ("disabled" if email == OFF else "active")


def test_作废别的管理员的会话_可以(app, root):
    other = login(Browser(app), ADMIN2)
    assert other.get("/").status_code == 200
    b = _admin(app)
    since = _last_audit_id(root)
    r = b.post("/accounts/revoke-sessions", data={"csrf": b.csrf, "account_id": _id(root, ADMIN2)})
    assert r.status_code == 303
    assert _redirected_to_login(other.get("/"))
    rows = _audit(root, since)
    assert [(x["action"], x["actor"]) for x in rows] == [("session.revoke_all", _id(root, ADMIN))]


def test_账号页_管理员行没有停用恢复按钮(app, root):
    page = _text(_admin(app).get("/accounts"))
    for email in (ADMIN2, OFF):
        row = re.search(re.escape(email) + r".*?</tr>", page, re.S).group(0)
        assert "/accounts/disable" not in row and "/accounts/enable" not in row
        assert "/accounts/revoke-sessions" in row
    assert "/accounts/disable" in re.search(re.escape(USER) + r".*?</tr>", page, re.S).group(0)
    assert "/accounts/enable" in re.search(re.escape(OFFUSER) + r".*?</tr>", page, re.S).group(0)


def test_提交请求时审计写不进去_请求也不留(app, root, monkeypatch):
    import sqlite3
    from cloud.console import subscriptions as sub_pages

    def broken(*a, **k):
        raise sqlite3.OperationalError("审计写不进去")

    monkeypatch.setattr(sub_pages, "audit", broken)
    b = _admin(app)
    before = _snapshot(root)
    r = b.post("/subscriptions/check", data={"csrf": b.csrf, "sub_id": SUB_A})
    assert r.status_code == 503
    r = b.post("/subscriptions/add", data={"csrf": b.csrf, "url": "https://feeds.example.com/n.xml",
                                           "kind": "podcast", "name": ""})
    assert r.status_code == 503
    assert _snapshot(root) == before
    assert _requests(root) == []


def test_submit_in_transaction_要在事务里调(root):
    conn = _conn(root)
    try:
        with pytest.raises(RuntimeError):
            admin_requests.submit(conn, "sub_check", {"sub_id": SUB_A}, _id(root, ADMIN), in_transaction=True)
        assert admin_requests.recent(conn) == []
    finally:
        conn.close()


def test_HEAD不取走邀请码_GET仍能看到一次(app, root):
    b = _admin(app)
    loc = _create(b).headers["Location"]
    h = b.req("HEAD", loc)
    assert h.status_code == 200 and h.get_data() == b""
    assert len(app.extensions["spark_console_codes"]) == 1
    page1 = _text(b.get(loc))
    assert '<p class="code">' in page1
    assert '<p class="code">' not in _text(b.get(loc))
