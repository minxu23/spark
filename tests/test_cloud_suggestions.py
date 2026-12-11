"""Spark Cloud v0.6 批 6a：订阅建议（docs/云端规格/v0.6-内容流转.md 第三节）。

核对：链接规整和个人令牌检查；提交的限制（令牌、账号密码、重复、已是公共订阅、每人 10 条）；用户只能看和撤回自己的，
列表里没有链接；worker 探测（假的 seam，不联网，内网地址不联网）；后台批准要探测通过、批准时排一条 sub_add 并写审计、
拒绝要写意见。数据根目录都在 tmp_path，不联网，不碰 ~/.spark。
"""

from __future__ import annotations

import pytest

from cloud import db
from cloud.accounts import passwords, service, suggestions
from cloud.api import app as api_app
from cloud.console import app as console_app
from cloud.public import admin_requests, linkrules
from cloud.worker import requests as admin_work
from cloud.worker import urlguard
from tests.test_cloud_api_catalog import Client, DOMAIN, PW
from tests.test_cloud_console_pages import Browser, login
from tests.test_cloud_processing import add_sub, make_worker
from tests.test_cloud_worker_requests import Resolver

ADMIN = "admin@example.com"
A, B = "a@example.com", "b@example.com"
FEED = "https://feeds.example.com/show.xml"
PUBLIC_FEED = "https://feeds.example.com/already.xml"


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 10, r=8, p=1))


@pytest.fixture
def root(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    conn = db.open_db(str(data))
    service.create_account(conn, ADMIN, PW, role="admin")
    for email in (A, B):
        service.create_account(conn, email, PW)
    conn.close()
    add_sub(data, PUBLIC_FEED, "已有的播客", "podcast")
    return data


def _conn(root):
    return db.open_db(str(root))


def _id(root, email):
    conn = _conn(root)
    try:
        return conn.execute("SELECT id FROM accounts WHERE email = ?", (email,)).fetchone()["id"]
    finally:
        conn.close()


def _api(root):
    app = api_app.create_app(str(root), DOMAIN)
    c = Client(app)
    return c, {"A": c.token(A), "B": c.token(B)}


def _body(**kw):
    return {"kind": "podcast", "url": FEED, "title": "某播客", "reason": "我常听", **kw}


# ---------------------------------------------------------------- 链接规则

def test_规整_不同写法同一个源_不同的源不同():
    same = ["https://Feeds.Example.com:443/show.xml#top", "HTTPS://feeds.example.com/show.xml",
            "https://feeds.example.com/show.xml/"]
    assert len({linkrules.normalize_link(u) for u in same}) == 1
    assert linkrules.normalize_link("https://x.com/f?b=2&a=1") == linkrules.normalize_link("https://x.com/f?a=1&b=2")
    assert linkrules.link_identity("https://x.com/a") != linkrules.link_identity("https://x.com/b")
    assert linkrules.link_identity("http://x.com/a") != linkrules.link_identity("https://x.com/a")
    assert linkrules.normalize_link("http://x.com:8080/a") != linkrules.normalize_link("http://x.com/a")
    for bad in ("ftp://x.com/a", "x.com/a", "", "https:///a"):
        with pytest.raises(ValueError):
            linkrules.normalize_link(bad)


@pytest.mark.parametrize("url", [
    "https://u:p@x.com/a", "https://u@x.com/a", "https://x.com/a?token=1", "https://x.com/a?Auth=1",
    "https://x.com/a?api_key=1", "https://x.com/a?sig=1", "https://x.com/a?PASSWORD=1", "https://x.com/a?secret=z"])
def test_令牌检查_带令牌和账号密码的拦住(url):
    assert linkrules.token_problem(url)


@pytest.mark.parametrize("url", ["https://x.com/a", "https://x.com/a?id=2&page=3", "https://x.com/feed/abc123/rss"])
def test_令牌检查_普通链接放行_路径里的令牌查不出来(url):
    assert linkrules.token_problem(url) is None


# ---------------------------------------------------------------- 账号模块

def test_提交_重复_上限_撤回后可再提(root):
    conn, a = _conn(root), _id(root, A)
    made = suggestions.create(conn, a, kind="podcast", url=FEED, title="某播客")
    assert made["status"] == "pending"
    with pytest.raises(suggestions.Duplicate):
        suggestions.create(conn, a, kind="podcast", url=FEED + "/", title="换了写法")
    suggestions.withdraw(conn, a, made["id"])
    suggestions.create(conn, a, kind="podcast", url=FEED, title="再提")
    for n in range(suggestions.MAX_OPEN_PER_ACCOUNT - 1):
        suggestions.create(conn, a, kind="track", url=f"https://s.example.com/{n}", title=f"源{n}")
    with pytest.raises(suggestions.TooMany):
        suggestions.create(conn, a, kind="track", url="https://s.example.com/extra", title="多的")
    conn.close()


@pytest.mark.parametrize("kw", [
    {"kind": "meetings"}, {"kind": None}, {"title": ""}, {"title": "x" * 101}, {"url": "https://x.com/a?token=1"},
    {"url": "https://u:p@x.com/a"}, {"url": "ftp://x.com/a"}, {"url": "https://例子.com/a"}, {"reason": "x" * 501},
    {"from_feed_id": ""}])
def test_提交_不合法的内容被拒_库里没有(root, kw):
    conn = _conn(root)
    args = {"kind": "podcast", "url": FEED, "title": "某播客"} | kw
    with pytest.raises(suggestions.Invalid):
        suggestions.create(conn, _id(root, A), **args)
    assert conn.execute("SELECT COUNT(*) FROM subscription_suggestions").fetchone()[0] == 0
    conn.close()


def test_批准要探测通过_拒绝要写意见_处理过的不能再处理(root):
    conn, a, admin = _conn(root), _id(root, A), _id(root, ADMIN)
    sid = suggestions.create(conn, a, kind="podcast", url=FEED, title="某播客")["id"]
    with pytest.raises(suggestions.NotDecidable):
        with db.transaction(conn):
            suggestions.approve(conn, sid, admin, "req")          # 还没探
    suggestions.set_probe(conn, sid, False, "没有读到任何条目")
    with pytest.raises(suggestions.NotDecidable):
        with db.transaction(conn):
            suggestions.approve(conn, sid, admin, "req")          # 探失败
    with pytest.raises(suggestions.Invalid):
        with db.transaction(conn):
            suggestions.reject(conn, sid, admin, "  ")            # 没写意见
    with db.transaction(conn):
        suggestions.reject(conn, sid, admin, "来源不稳定")
    with pytest.raises(suggestions.NotDecidable):
        with db.transaction(conn):
            suggestions.reject(conn, sid, admin, "再拒一次")
    with pytest.raises(suggestions.NotDecidable):
        suggestions.withdraw(conn, a, sid)
    conn.close()


# ---------------------------------------------------------------- 接口

def test_接口_提交和列表_列表没有链接_别人看不到也撤不了(root):
    c, tok = _api(root)
    r = c.call("POST", "/api/v1/suggestions", token=tok["A"], body=_body())
    assert r.status_code == 201
    sid = r.get_json()["id"]
    mine = c.json("GET", "/api/v1/suggestions", tok["A"])["items"]
    assert [(i["id"], i["status"], i["title"]) for i in mine] == [(sid, "pending", "某播客")]
    assert "url" not in mine[0] and FEED not in c.responses[-1].get_data(as_text=True)
    assert c.json("GET", "/api/v1/suggestions", tok["B"])["items"] == []
    assert c.call("DELETE", f"/api/v1/suggestions/{sid}", token=tok["B"]).status_code == 404
    assert c.call("DELETE", f"/api/v1/suggestions/{sid}", token=tok["A"]).status_code == 200
    assert c.json("GET", "/api/v1/suggestions", tok["A"])["items"][0]["status"] == "withdrawn"
    assert c.call("DELETE", f"/api/v1/suggestions/{sid}", token=tok["A"]).status_code == 409
    assert c.call("DELETE", "/api/v1/suggestions/" + "z" * 65, token=tok["A"]).status_code == 404


def test_接口_错误码(root):
    c, tok = _api(root)
    assert c.call("POST", "/api/v1/suggestions", body=_body()).status_code == 401
    r = c.call("POST", "/api/v1/suggestions", token=tok["A"], body=_body(url="https://x.com/a?token=abc"))
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "bad_link"
    assert c.call("POST", "/api/v1/suggestions", token=tok["A"], body=_body(extra=1)).status_code == 400
    assert c.call("POST", "/api/v1/suggestions", token=tok["A"], body=[1]).status_code == 400
    r = c.call("POST", "/api/v1/suggestions", token=tok["A"], body=_body(url="HTTPS://Feeds.Example.com:443/already.xml#x"))
    assert r.status_code == 409 and r.get_json()["error"]["code"] == "already_public" and r.get_json()["error"]["sub_id"]
    assert c.call("POST", "/api/v1/suggestions", token=tok["A"], body=_body()).status_code == 201
    r = c.call("POST", "/api/v1/suggestions", token=tok["A"], body=_body())
    assert r.status_code == 409 and r.get_json()["error"]["code"] == "duplicate"
    assert c.call("POST", "/api/v1/suggestions", token=tok["B"], body=_body()).status_code == 201   # 别人可以提同一个源


# ---------------------------------------------------------------- worker 探测

def _make(root, url=FEED, who=A):
    conn = _conn(root)
    try:
        return suggestions.create(conn, _id(root, who), kind="podcast", url=url, title="某播客")["id"]
    finally:
        conn.close()


def _row(root, sid):
    conn = _conn(root)
    try:
        return suggestions.get(conn, sid)
    finally:
        conn.close()


def test_worker探测_读到条目通过_读不到或出错不通过(root, monkeypatch):
    monkeypatch.setattr(urlguard, "resolve", Resolver())
    ok, empty, boom = _make(root, FEED), _make(root, "https://e.example.com/x"), _make(root, "https://b.example.com/x")
    seen = []

    class FakeSeam:
        @staticmethod
        def discover(url):
            seen.append(url)
            if "e.example" in url:
                return {"name": "", "source_type": "rss", "count": 0}
            if "b.example" in url:
                raise RuntimeError("对方回了 500")
            return {"name": "某播客", "source_type": "rss", "count": 12}

    monkeypatch.setattr(admin_work, "_seam", lambda: FakeSeam)
    w = make_worker(root)
    conn = _conn(root)
    assert admin_work.run_probes(w, conn) == 3
    assert admin_work.run_probes(w, conn) == 0                        # 探过的不再探
    conn.close()
    assert (_row(root, ok)["probe_status"], _row(root, empty)["probe_status"], _row(root, boom)["probe_status"]) == \
        ("ok", "failed", "failed")
    assert "12" in _row(root, ok)["probe_detail"] and "RuntimeError" in _row(root, boom)["probe_detail"]


def test_worker探测_内网地址不联网_已是公共订阅不通过(root, monkeypatch):
    resolver = Resolver()
    resolver.answers["intranet.example.com"] = ["10.0.0.5"]
    monkeypatch.setattr(urlguard, "resolve", resolver)
    called = []
    monkeypatch.setattr(admin_work, "_seam", lambda: type("S", (), {"discover": staticmethod(lambda u: called.append(u))}))
    inner = _make(root, "https://intranet.example.com/feed")
    # 提交后才被管理员加进公共订阅（提交时的判重查不到）：探测要兜住
    dup = _make(root, "https://later.example.com/feed")
    add_sub(root, "https://later.example.com/feed", "后来加的", "podcast")
    conn = _conn(root)
    admin_work.run_probes(make_worker(root), conn)
    conn.close()
    assert called == []
    assert _row(root, inner)["probe_status"] == "failed" and "链接被拒" in _row(root, inner)["probe_detail"]
    assert _row(root, dup)["probe_status"] == "failed" and "已经是公共订阅" in _row(root, dup)["probe_detail"]


# ---------------------------------------------------------------- 管理后台

def _admin(root):
    return login(Browser(console_app.create_app(str(root))), ADMIN)


def _audit(root):
    conn = _conn(root)
    try:
        return [(r["action"], r["target"], r["detail"]) for r in conn.execute(
            "SELECT * FROM audit_log WHERE action LIKE 'suggestion.%' ORDER BY id")]
    finally:
        conn.close()


def test_后台_没探通过批准不了_通过后批准排一条sub_add并写审计_不写链接(root):
    sid = _make(root)
    b = _admin(root)
    page = b.get("/suggestions").get_data(as_text=True)
    assert "某播客" in page and FEED in page and "等 worker 探测" in page and "disabled" in page
    r = b.post("/suggestions/approve", data={"csrf": b.csrf, "id": sid})
    assert r.status_code == 409 and _row(root, sid)["status"] == "pending" and _audit(root) == []
    conn = _conn(root)
    suggestions.set_probe(conn, sid, True, "某播客，rss，读到 12 条")
    conn.close()
    r = b.post("/suggestions/approve", data={"csrf": b.csrf, "id": sid})
    assert r.status_code == 303
    row = _row(root, sid)
    assert row["status"] == "approved" and row["request_id"] and row["decided_by"] == _id(root, ADMIN)
    conn = _conn(root)
    req = admin_requests.get(conn, row["request_id"])
    conn.close()
    assert req["action"] == "sub_add" and req["status"] == "pending"
    assert [(a, t) for a, t, _ in _audit(root)] == [("suggestion.approve", sid)]
    assert all(FEED not in d for _, _, d in _audit(root))
    assert b.post("/suggestions/approve", data={"csrf": b.csrf, "id": sid}).status_code == 409   # 不能批准两次


def test_后台_拒绝必须写意见_写了就记审计_用户列表里看得到意见(root):
    sid = _make(root)
    b = _admin(root)
    assert b.post("/suggestions/reject", data={"csrf": b.csrf, "id": sid, "note": ""}).status_code == 400
    assert _row(root, sid)["status"] == "pending"
    assert b.post("/suggestions/reject", data={"csrf": b.csrf, "id": sid, "note": "来源不稳定"}).status_code == 303
    assert [(a, t) for a, t, _ in _audit(root)] == [("suggestion.reject", sid)]
    c, tok = _api(root)
    item = c.json("GET", "/api/v1/suggestions", tok["A"])["items"][0]
    assert item["status"] == "rejected" and item["decision_note"] == "来源不稳定"


def test_后台_再探一次_把探测状态改回等待(root):
    sid = _make(root)
    conn = _conn(root)
    suggestions.set_probe(conn, sid, False, "没有读到任何条目")
    conn.close()
    b = _admin(root)
    assert b.post("/suggestions/reprobe", data={"csrf": b.csrf, "id": sid}).status_code == 303
    assert _row(root, sid)["probe_status"] == "pending"
    assert b.post("/suggestions/reprobe", data={"csrf": b.csrf, "id": "nope"}).status_code == 404


def test_后台_外来文字被转义(root):
    conn = _conn(root)
    suggestions.create(conn, _id(root, A), kind="podcast", url=FEED, title="<script>alert(1)</script>",
                       reason="<img src=x onerror=alert(1)>")
    conn.close()
    page = _admin(root).get("/suggestions").get_data(as_text=True)
    assert "<script>alert(1)</script>" not in page and "<img src=x" not in page
