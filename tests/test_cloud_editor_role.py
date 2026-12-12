"""内容管理员 editor（Spark Cloud v0.3 第 d 批，方案 6a.6）和迁移 0007。

- 迁移 0007：重建 accounts，role 的 CHECK 加 editor。老库（到 0006）迁过来以后数据逐行一样、索引在、外键都还在、跑两次只做一次。
- 管理后台：editor 经隧道也只有受限白名单（app.LIMITED_ENDPOINTS），别的 404；能审核广场。
- 接口：editor 跟普通用户一样能登录、能用令牌；admin 照旧不能。
数据都在 tmp_path 里，不联网、不开浏览器。
"""

import base64
import io
import json
import pathlib
import shutil
import socket
import sqlite3
import sys
import time
import types
from http.cookies import SimpleCookie

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import db  # noqa: E402
from cloud.accounts import passwords, resets, service, sessions, store, totp  # noqa: E402
from cloud.admin import cli as admin_cli  # noqa: E402
from cloud.admin import totp_cli  # noqa: E402
from cloud.api import app as api_app  # noqa: E402
from cloud.console import app as console_app  # noqa: E402
from cloud.console import guard  # noqa: E402
from cloud.db import migrate  # noqa: E402
from cloud.db.connection import connect, db_path  # noqa: E402
from cloud.public import admin_requests, catalog  # noqa: E402
from cloud.public.library import subscriptions_path  # noqa: E402

DOMAIN = "spark.example.com"
HOST = "127.0.0.1:8781"
ADMIN = "admin@example.com"
EDITOR = "editor@example.com"
USER = "user@example.com"
PW = "correct horse battery"          # 假密码，只在测试里用
FAST = passwords.Params(n=2 ** 10, r=8, p=1)
KEY = bytes(range(32))
SUB_A = "a" * 32
_UNSET = object()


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


# ---------------------------------------------------------------- 迁移 0007

def _migrations_upto(tmp_path, n):
    folder = tmp_path / f"mig{n}"
    folder.mkdir()
    for num, path in migrate.available():
        if num <= n:
            shutil.copy(path, folder / pathlib.Path(path).name)
    return str(folder)


def _old_db(tmp_path):
    """到 0006 为止的老库，带各种数据：昵称、动态码两列、会话、关注、推荐、管理请求、找回请求。"""
    data = tmp_path / "data"
    (data / "db").mkdir(parents=True)
    conn = connect(db_path(str(data)))
    assert migrate.migrate(conn, _migrations_upto(tmp_path, 6)) == 6
    rows = [
        ("a1", "a@example.com", "h1", "admin", "active", 3, 10, 11, None, "甲", "甲", "v1:xxx", 123),
        ("u1", "u@example.com", "h2", "user", "disabled", 1, 20, 21, 22, None, None, None, None),
        ("u2", "v@example.com", "h3", "user", "active", 0, 30, 31, None, "Bob", "bob", None, None),
    ]
    conn.executemany("INSERT INTO accounts (id, email, password_hash, role, status, auth_epoch, created_at,"
                     " password_changed_at, disabled_at, nickname, nickname_key, totp_secret_enc, totp_last_step)"
                     " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.execute("INSERT INTO sessions (id, token_hash, account_id, auth_epoch, device_name, created_at,"
                 " last_used_at, expires_at) VALUES ('s1', 'th', 'u2', 0, '手机', 1, 1, 9999999999)")
    conn.execute("INSERT INTO follows (account_id, sub_id, source, followed_at) VALUES ('u2', ?, 'user', 1)",
                 (SUB_A,))
    conn.execute("INSERT INTO recommendations (id, account_id, path, note, first_at, updated_at)"
                 " VALUES ('r1', 'u2', 'Spark/x.md', '好', 1, 1)")
    conn.execute("INSERT INTO nickname_changes (account_id, at, old_nickname, new_nickname) VALUES ('u2', 1, NULL, 'Bob')")
    return data, conn


def _dump(conn):
    return [tuple(r) for r in conn.execute("SELECT * FROM accounts ORDER BY id")]


def test_0007_老库迁过来_数据逐行一样_索引外键都在_能存editor(tmp_path):
    data, conn = _old_db(tmp_path)
    before = _dump(conn)
    cols_before = [r[1:3] for r in conn.execute("PRAGMA table_info(accounts)")]
    others = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("sessions", "follows", "recommendations", "nickname_changes")}
    assert migrate.migrate(conn) == migrate.latest_version()
    width = len(before[0])                 # 0019 给 accounts 加了 count_highlights 一列：原有的列逐行不变
    assert [r[:width] for r in _dump(conn)] == before
    assert [r[1:3] for r in conn.execute("PRAGMA table_info(accounts)")][:len(cols_before)] == cols_before
    assert [r[1] for r in conn.execute("PRAGMA table_info(accounts)")][len(cols_before):] == [
        "count_highlights", "closing_at", "closing_by", "purging_at", "closed_at"]
    assert {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in others} == others
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'accounts'").fetchone()[0]
    assert "'editor'" in sql and "STRICT" in sql and "accounts_new" not in sql
    idx = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'accounts_nickname_key'").fetchone()[0]
    assert "UNIQUE" in idx and "WHERE nickname_key IS NOT NULL" in idx
    assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name LIKE 'accounts_new%'").fetchone()[0] == 0
    # 外键：各表照样指向 accounts，库里没有对不上的，外键开着
    for table in ("sessions", "follows", "recommendations", "nickname_changes", "admin_requests", "password_resets"):
        targets = {r[2] for r in conn.execute(f"PRAGMA foreign_key_list({table})")}
        assert targets == {"accounts"}, table
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO sessions (id, token_hash, account_id, auth_epoch, created_at, last_used_at,"
                     " expires_at) VALUES ('s2', 'th2', 'nobody', 0, 1, 1, 2)")
    # 唯一约束都在
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE accounts SET nickname_key = 'bob' WHERE id = 'a1'")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE accounts SET email = 'v@example.com' WHERE id = 'a1'")
    conn.execute("UPDATE accounts SET role = 'editor' WHERE id = 'u2'")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE accounts SET role = 'root' WHERE id = 'u2'")
    # 跑两次只做一次
    assert migrate.migrate(conn) == migrate.latest_version()
    assert conn.execute("SELECT COUNT(*) FROM schema_migrations WHERE version = 7").fetchone()[0] == 1
    conn.close()


def test_0007_外键对不上就回滚_版本不动_外键打开(tmp_path):
    data, conn = _old_db(tmp_path)
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("INSERT INTO follows (account_id, sub_id, source, followed_at) VALUES ('ghost', ?, 'user', 1)",
                 (SUB_A,))
    conn.execute("PRAGMA foreign_keys = ON")
    before = _dump(conn)
    with pytest.raises(migrate.MigrationError):
        migrate.migrate(conn)
    assert migrate.current_version(conn) == 6
    assert _dump(conn) == before
    assert "'editor'" not in conn.execute("SELECT sql FROM sqlite_master WHERE name = 'accounts'").fetchone()[0]
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    conn.close()


def test_0007_文件第一行是关外键的标记():
    path = dict(migrate.available())[7]
    assert pathlib.Path(path).read_text(encoding="utf-8").startswith(migrate.FK_OFF_MARKER + "\n")


# ---------------------------------------------------------------- 管理后台：editor

@pytest.fixture
def root(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    conn = db.open_db(str(data))
    service.create_account(conn, ADMIN, PW, role="admin")
    service.create_account(conn, EDITOR, PW, role="editor")
    service.create_account(conn, USER, PW, role="user")
    path = pathlib.Path(subscriptions_path(str(data)))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([{"id": SUB_A, "kind": "podcast", "name": "播客甲", "url": "https://feeds.example.com/a.xml",
                                 "auto_check": True}]), encoding="utf-8")
    catalog.reconcile(conn, str(data))
    conn.close()
    return data


@pytest.fixture
def app(root):
    return console_app.create_app(str(root), public_hosts=(DOMAIN,), totp_key=KEY)


class Browser:
    def __init__(self, app, public=False):
        self.c = app.test_client(use_cookies=False)
        self.public = public
        self.host = DOMAIN if public else HOST
        self.jar = {}

    def req(self, method, path, *, data=None):
        h = {"Host": self.host}
        if self.public:
            h.update({"X-Spark-Via": "public", "X-Forwarded-For": "203.0.113.9"})
            path = "/admin" + path
        if method == "POST":
            h["Origin"] = ("https://" if self.public else "http://") + self.host
        if self.jar:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.jar.items())
        r = self.c.open(path, method=method, data=data, headers=h, base_url=f"http://{self.host}")
        for line in r.headers.getlist("Set-Cookie"):
            sc = SimpleCookie()
            sc.load(line)
            for name, m in sc.items():
                if m["max-age"] == "0" or m.value == "":
                    self.jar.pop(name, None)
                else:
                    self.jar[name] = m.value
        return r

    def get(self, path):
        return self.req("GET", path)

    def post(self, path, data):
        return self.req("POST", path, data=dict(data, csrf=guard.csrf_for(self.jar[guard.SESSION_COOKIE])))


def login(b, email, code=None):
    b.req("GET", "/login")
    data = {"csrf": b.jar[guard.LOGIN_COOKIE], "email": email, "password": PW}
    if code is not None:
        data["code"] = code
    r = b.req("POST", "/login", data=data)
    assert r.status_code == 303, (r.status_code, r.get_data(as_text=True)[:200])
    return b


def _audit(root, since=0):
    conn = db.open_db(str(root))
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM audit_log WHERE id > ? ORDER BY id", (since,))]
    finally:
        conn.close()


def _last(root):
    rows = _audit(root)
    return rows[-1]["id"] if rows else 0


def test_editor_隧道里_账号邀请码预算这些都是404(app, root):
    b = login(Browser(app), EDITOR)
    for path in ("/accounts", "/invites", "/invites/created?k=x"):
        assert b.get(path).status_code == 404, path
    conn = db.open_db(str(root))
    uid = conn.execute("SELECT id FROM accounts WHERE email = ?", (USER,)).fetchone()["id"]
    conn.close()
    since = _last(root)
    for path, form in (("/spend/budget", {"budget_usd": "1"}), ("/accounts/disable", {"account_id": uid}),
                       ("/accounts/revoke-sessions", {"account_id": uid}),
                       ("/invites/create", {"email": "x@example.com", "days": "7"}),
                       ("/subscriptions/auto-check", {"sub_id": SUB_A, "value": "off"})):
        assert b.post(path, form).status_code == 404, path
    assert _audit(root, since) == []
    # 首页没有账号、邀请码的统计：跳到订阅页；导航只有受限的几项
    r = b.get("/")
    assert r.status_code == 303 and r.headers["Location"] == "/subscriptions"
    page = b.get("/subscriptions").get_data(as_text=True)
    nav = page.split('<nav class="nav">')[1].split("</nav>")[0]
    assert "/accounts" not in nav and "/invites" not in nav and "/square" in nav
    spend = b.get("/spend").get_data(as_text=True)
    assert "budget_usd" not in spend and "每月上限" in spend


def test_editor_隧道里_白名单以外每条路由都是404(app):
    b = login(Browser(app), EDITOR)
    rules = list(app.url_map.iter_rules())
    n = 0
    for rule in rules:
        for method in ("GET", "POST"):
            if any(r.rule == rule.rule and r.endpoint in console_app.LIMITED_ENDPOINTS and method in r.methods
                   for r in rules):
                continue
            r = b.req(method, rule.rule, data={"csrf": guard.csrf_for(b.jar[guard.SESSION_COOKIE])})
            assert r.status_code == 404, (rule.rule, method, r.status_code)
            n += 1
    assert n > 15


def test_editor_能管订阅和审核广场_审计记editor(app, root):
    b = login(Browser(app), EDITOR)
    conn = db.open_db(str(root))
    me = conn.execute("SELECT id FROM accounts WHERE email = ?", (EDITOR,)).fetchone()["id"]
    conn.close()
    for path, form, action in (("/square/hide", {"path": "Spark/x.md"}, "square.hide"),
                               ("/square/unhide", {"path": "Spark/x.md"}, "square.unhide"),
                               ("/subscriptions/check", {"sub_id": SUB_A}, "admin_request.submit"),
                               ("/subscriptions/default", {"sub_id": SUB_A, "value": "on"}, "catalog.set_default")):
        since = _last(root)
        r = b.post(path, form)
        assert r.status_code == 303, path
        assert [(x["action"], x["actor"]) for x in _audit(root, since)] == [(action, me)]
    page = b.get("/square").get_data(as_text=True)
    assert b.get("/square").status_code == 200 and "<th>邮箱</th>" not in page
    # editor 提交的请求，worker 执行前核对提交人：editor 算数
    conn = db.open_db(str(root))
    try:
        assert admin_requests.requester_ok(conn, me)
        uid = conn.execute("SELECT id FROM accounts WHERE email = ?", (USER,)).fetchone()["id"]
        assert not admin_requests.requester_ok(conn, uid)
    finally:
        conn.close()


def test_admin_隧道里照旧全开(app):
    b = login(Browser(app), ADMIN)
    for path in ("/", "/accounts", "/invites", "/square"):
        assert b.get(path).status_code == 200, path
    assert "<th>邮箱</th>" in b.get("/square").get_data(as_text=True)


def _set_totp(root, email):
    out = io.StringIO()
    args = types.SimpleNamespace(admin_command="admin", action="totp-setup", email=email, key_file="-", reset=False)
    assert totp_cli.run(args, str(root), out, io.StringIO(), stdin=io.StringIO(base64.b64encode(KEY).decode())) == 0
    code = __import__("re").search(r"设置码（Base32）：([A-Z2-7]+)", out.getvalue()).group(1)
    return base64.b32decode(code + "=" * (-len(code) % 8))


@pytest.mark.parametrize("email", [ADMIN, EDITOR])
def test_公网_两种管理员都要动态码_都只有受限白名单_admin也进不了账号页(app, root, email, monkeypatch):
    monkeypatch.setattr(totp_cli.shutil, "which", lambda name: None)
    secret = _set_totp(root, email)
    while time.time() % 30 > 27:
        time.sleep(0.5)
    b = login(Browser(app, public=True), email, totp.code_at(secret, totp.step_of(time.time())))
    for path in ("/accounts", "/invites"):
        assert b.get(path).status_code == 404
    assert b.post("/spend/budget", {"budget_usd": "1"}).status_code == 404
    assert b.get("/square").status_code == 200
    since = _last(root)
    assert b.post("/square/hide", {"path": "Spark/y.md"}).status_code == 303
    rows = _audit(root, since)
    assert [x["action"] for x in rows] == ["square.hide"] and "via=public ip=203.0.113.9" in rows[0]["detail"]


def test_命令行_set_role能设editor_会话作废(root):
    conn = db.open_db(str(root))
    acc, issued = service.login(conn, USER, PW)
    conn.close()
    out, err = io.StringIO(), io.StringIO()
    rc = admin_cli.run(types.SimpleNamespace(admin_command="account", action="set-role", email=USER, role="editor"),
                       str(root), out, err)
    assert rc == 0, err.getvalue()
    conn = db.open_db(str(root))
    try:
        assert sessions.validate(conn, issued.token) is None
        assert store.get(conn, USER)["role"] == "editor"
    finally:
        conn.close()
    import argparse
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="admin_command")
    admin_cli.add_parsers(sub, lambda x: None)
    assert p.parse_args(["account", "set-role", USER, "editor"]).role == "editor"
    assert p.parse_args(["account", "add", USER, "--role", "editor"]).role == "editor"


# ---------------------------------------------------------------- 接口：editor 是普通用户

def test_editor_接口里跟普通用户一样_admin照旧不行(root):
    api = api_app.create_app(str(root), DOMAIN)
    c = api.test_client()
    for email, code in ((EDITOR, 200), (USER, 200), (ADMIN, 401)):
        r = c.post("/api/v1/auth/login", json={"email": email, "password": PW, "device_name": "测试"},
                   headers={"Host": DOMAIN})
        assert r.status_code == code, (email, r.status_code)
        if code == 200:
            tok = r.get_json()["token"]
            s = c.get("/api/v1/auth/session", headers={"Host": DOMAIN, "Authorization": f"Bearer {tok}"})
            assert s.status_code == 200 and s.get_json()["account"]["email"] == email
            assert c.get("/api/v1/catalog", headers={"Host": DOMAIN, "Authorization": f"Bearer {tok}"}).status_code == 200
    # admin 的令牌（直接发一个）在接口里也不认
    conn = db.open_db(str(root))
    try:
        admin_id = conn.execute("SELECT id FROM accounts WHERE email = ?", (ADMIN,)).fetchone()["id"]
        tok = sessions.issue(conn, admin_id, "x").token
    finally:
        conn.close()
    assert c.get("/api/v1/auth/session", headers={"Host": DOMAIN, "Authorization": f"Bearer {tok}"}).status_code == 401


def test_editor_能自助找回密码_admin不能(root):
    conn = db.open_db(str(root))
    try:
        assert resets.request(conn, EDITOR, source="198.51.100.1") is True
        assert resets.request(conn, ADMIN, source="198.51.100.2") is False
    finally:
        conn.close()
