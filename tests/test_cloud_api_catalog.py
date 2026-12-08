"""云端第 2 步第 3 批：公共目录、关注、我的最新（docs/云端第2步方案.md 3.1–3.3 节、2.5 节、7.2 节第 3 批）。

核对：
- 不登录全部 401；返回里没有 folder、output_dir、任何绝对路径。
- 关注和取消都幂等；关注不存在或已拿掉的订阅回 404。
- 两个账号的关注互不影响；/follows、/catalog 的 following、/latest 只反映本人的。夹带的账号参数不起作用。
- 注册后自动有默认关注；默认订阅为空时注册照常成功。
- /latest：只含关注的；顺序对；翻页不重不漏；处理记录写坏了的订阅被跳过；每条 path 都能用 /public/file 取到。
- 「全局读取一调就抛错」的替身开着跑通。

数据根目录、数据库、公共库都在 tmp_path 里。不联网，不碰 ~/.spark 和真实笔记库。
测试里的假密码、令牌不打印。
"""

from __future__ import annotations

import json
import os
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import db  # noqa: E402
from cloud.accounts import follows, invites, passwords, service  # noqa: E402
from cloud.api import app as api_app  # noqa: E402
from cloud.api import catalog as api_catalog  # noqa: E402
from cloud.public import catalog, library  # noqa: E402
from tests.test_cloud_processing import install_guards  # noqa: E402

DOMAIN = "spark.example.com"
PW = "correct horse battery"          # 假密码，只在测试里用
EMAIL_A = "a@example.com"
EMAIL_B = "b@example.com"

ROUTES = [("GET", "/api/v1/catalog"), ("GET", "/api/v1/follows"), ("PUT", "/api/v1/follows/p1"),
          ("DELETE", "/api/v1/follows/p1"), ("GET", "/api/v1/latest")]


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 10, r=8, p=1))


# ---------------------------------------------------------------- 公共库的样例

def _row(rid, rank, title, day, **paths):
    entry = {"id": rid, "title": title}
    if day:
        entry["publish_date"] = day
    return {"rank": rank, "entry": entry, "ok": True, **paths}


def _write(path: pathlib.Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _show(spark: pathlib.Path, rel: str, rows: list[dict], *, content_type="series"):
    """建一个订阅文件夹：处理记录加每行写到的文件（文件内容含条目 id，方便核对取到的是哪一篇）。"""
    folder = spark / rel
    folder.mkdir(parents=True, exist_ok=True)
    entries = {}
    for r in rows:
        entries[r["entry"]["id"]] = r
        for k in ("relative_path", "speech_relative_path", "note_relative_path", "speech_en_relative_path"):
            if r.get(k):
                _write(folder / r[k], f"# {r['entry']['title']}\n条目 {r['entry']['id']}\n")
    man = {"entries": entries}
    if content_type:
        man["content_type"] = content_type
    _write(folder / ".manifest.json", json.dumps(man, ensure_ascii=False))
    return folder


def _sub(sid, name, kind, folder):
    return {"id": sid, "name": name, "kind": kind, "category": "公共", "url": f"https://example.com/{sid}",
            "source_type": "rss", "auto_check": True, "created_at": "2026-12-01T00:00:00Z",
            "last_checked_at": "2026-12-02T00:00:00Z", "folder": str(folder),
            "output_dir": str(folder.parent.parent)}


def _write_subs(data_root, items):
    path = library.subscriptions_path(str(data_root))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False)


def _reconcile(data_root):
    conn = db.open_db(str(data_root))
    try:
        return catalog.reconcile(conn, str(data_root))
    finally:
        conn.close()


@pytest.fixture
def world(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    conn = db.open_db(str(data))
    a = service.create_account(conn, EMAIL_A, PW)
    b = service.create_account(conn, EMAIL_B, PW)
    conn.close()
    lib = library.locate(str(data))
    library.ensure(lib)
    spark = pathlib.Path(lib.spark_dir)
    p1 = _show(spark, "播客/节目一", [
        _row("e1", 1, "第一期", "20261101", note_relative_path="notes/001_第一期.md",
             speech_relative_path="speech/001_第一期.md", relative_path="transcripts/001_第一期.md"),
        _row("e2", 2, "第二期", "20261103", speech_relative_path="speech/002_第二期.md"),
        _row("e3", 3, "没日期", "", speech_relative_path="speech/003_没日期.md"),
    ])
    p2 = _show(spark, "播客/节目二", [
        _row("f1", 1, "二台一", "20261103", speech_relative_path="speech/001_二台一.md"),
        _row("f2", 2, "二台二", "20261102", relative_path="transcripts/002_二台二.md"),
    ])
    t1 = _show(spark, "信息/订阅一", [
        _row("t1", 1, "文章一", "20261105", relative_path="20261105_文章一.md"),
    ], content_type=None)
    bad = spark / "播客/坏节目"
    bad.mkdir(parents=True)
    _write(bad / ".manifest.json", "{这不是 JSON")
    _write(bad / "speech/001_x.md", "x")
    outside = tmp_path / "outside"
    _show(outside, "外面", [_row("o1", 1, "外面的", "20261201", speech_relative_path="speech/001_o.md")])
    subs = [_sub("p1", "节目一", "podcast", p1), _sub("p2", "节目二", "podcast", p2),
            _sub("t1", "订阅一", "track", t1), _sub("bad", "坏节目", "podcast", bad),
            _sub("out", "外面", "podcast", outside / "外面")]
    _write_subs(data, subs)
    _reconcile(data)
    app = api_app.create_app(str(data), DOMAIN)
    c = Client(app)
    return {"data": data, "tmp": tmp_path, "lib": lib, "spark": spark, "a": a, "b": b, "subs": subs, "app": app,
            "c": c, "ta": c.token(EMAIL_A), "tb": c.token(EMAIL_B)}


class Client:
    def __init__(self, app):
        self.c = app.test_client()
        self.responses = []

    def call(self, method, path, *, token=None, body=None, query=None, headers=None):
        h = {"Host": DOMAIN, **(headers or {})}
        if token is not None:
            h["Authorization"] = f"Bearer {token}"
        kw = {"headers": h, "environ_base": {"REMOTE_ADDR": "127.0.0.1"}, "query_string": query}
        if body is not None:
            kw["json"] = body
        resp = self.c.open(path, method=method, **kw)
        self.responses.append(resp)
        return resp

    def token(self, email):
        r = self.call("POST", "/api/v1/auth/login", body={"email": email, "password": PW})
        assert r.status_code == 200
        return r.get_json()["token"]

    def json(self, method, path, token, **kw):
        r = self.call(method, path, token=token, **kw)
        assert r.status_code == 200, (method, path, r.status_code, r.get_data(as_text=True)[:200])
        return r.get_json()


def _err(resp):
    return resp.get_json()["error"]["code"]


def _set_default(data_root, sid, value=True):
    conn = db.open_db(str(data_root))
    try:
        assert catalog.set_default(conn, sid, value)
    finally:
        conn.close()


def _all_latest(c, token, limit):
    got, before, pages = [], None, 0
    while True:
        q = {"limit": str(limit)}
        if before is not None:
            q["before"] = before
        page = c.json("GET", "/api/v1/latest", token, query=q)
        got += page["items"]
        before = page["next_before"]
        pages += 1
        assert pages < 100
        if before is None:
            return got, pages


# ---------------------------------------------------------------- 要登录、返回里没有主机路径

@pytest.mark.parametrize("method, path", ROUTES)
def test_不登录_全部401(world, method, path):
    c = world["c"]
    for tok in (None, "x" * 43):
        r = c.call(method, path, token=tok)
        assert r.status_code == 401 and _err(r) == "unauthorized"
        assert r.headers["WWW-Authenticate"] == "Bearer"


def test_带上别人的账号参数也只认令牌(world):
    c, ta = world["c"], world["ta"]
    c.json("PUT", "/api/v1/follows/p1", world["tb"])
    for q in ({"account": world["b"]["id"]}, {"account_id": world["b"]["id"]}, {"user": EMAIL_B}):
        assert c.json("GET", "/api/v1/follows", ta, query=q)["follows"] == []
        assert c.json("GET", "/api/v1/latest", ta, query=q)["items"] == []
    r = c.json("GET", "/api/v1/follows", ta, headers={"X-Account-Id": world["b"]["id"]})
    assert r["follows"] == []
    c.json("PUT", "/api/v1/follows/p2", ta, body={"account_id": world["b"]["id"]})
    assert c.json("GET", "/api/v1/follows", world["tb"])["follows"] == ["p1"]
    assert c.json("GET", "/api/v1/follows", ta)["follows"] == ["p2"]


def _walk_strings(value, keys=None):
    if isinstance(value, dict):
        for k, v in value.items():
            if keys is not None:
                keys.add(k)
            yield k
            yield from _walk_strings(v, keys)
    elif isinstance(value, list):
        for v in value:
            yield from _walk_strings(v, keys)
    elif isinstance(value, str):
        yield value


def test_返回里没有folder_output_dir和绝对路径(world):
    c, ta = world["c"], world["ta"]
    for sid in ("p1", "p2", "t1", "bad"):
        c.json("PUT", f"/api/v1/follows/{sid}", ta)
    _write_subs(world["data"], [s for s in world["subs"] if s["id"] != "p2"])   # p2 拿掉：走「按名字推」那条路
    _reconcile(world["data"])
    c.call("PUT", "/api/v1/follows/nope", token=ta)
    c.call("GET", "/api/v1/latest", token=ta, query={"before": "!!"})
    c.call("GET", "/api/v1/latest", token=ta, query={"limit": "0"})
    for m, p in ROUTES:
        c.call(m, p, token=ta)
    c.call("GET", "/api/v1/latest", token=ta, query={"limit": "1"})
    hosts = {str(world["tmp"]), os.path.realpath(world["tmp"])}
    checked = 0
    for r in c.responses:
        if not r.is_json:
            continue
        keys: set = set()
        for s in _walk_strings(r.get_json(), keys):
            assert not s.startswith("/"), "返回里有绝对路径"
            assert not any(h in s for h in hosts), "返回里有主机路径"
        assert not keys & {"folder", "output_dir"}
        checked += 1
    assert checked >= 10


# ---------------------------------------------------------------- 公共目录、关注

def test_目录_字段_默认_关注_拿掉的(world):
    c, ta = world["c"], world["ta"]
    _set_default(world["data"], "p2")
    data = c.json("GET", "/api/v1/catalog", ta)
    ids = [s["id"] for s in data["subscriptions"]]
    assert ids == ["bad", "out", "p1", "p2", "t1"] and data["count"] == 5      # 同一次对账加的：按 id 排
    p2 = data["subscriptions"][3]
    assert p2 == {"id": "p2", "kind": "podcast", "name": "节目二", "category": "公共",
                  "url": "https://example.com/p2", "source_type": "rss", "auto_check": True,
                  "created_at": "2026-12-01T00:00:00Z", "last_checked_at": "2026-12-02T00:00:00Z",
                  "description": "", "is_default": True, "following": False, "removed": False}
    c.json("PUT", "/api/v1/follows/p1", ta)
    _write_subs(world["data"], [s for s in world["subs"] if s["id"] not in ("p1", "p2")])
    _reconcile(world["data"])
    data = c.json("GET", "/api/v1/catalog", ta)
    by = {s["id"]: s for s in data["subscriptions"]}
    assert "p2" not in by                                   # 拿掉、没关注：不显示
    assert by["p1"] == {"id": "p1", "kind": "podcast", "name": "节目一", "description": "", "is_default": False,
                        "following": True, "removed": True}
    assert "p1" not in {s["id"] for s in c.json("GET", "/api/v1/catalog", world["tb"])["subscriptions"]}


def test_关注和取消都幂等(world):
    c, ta = world["c"], world["ta"]
    for _ in range(3):
        assert c.json("PUT", "/api/v1/follows/p1", ta) == {"sub_id": "p1", "following": True}
    assert c.json("GET", "/api/v1/follows", ta) == {"follows": ["p1"], "count": 1}
    for _ in range(3):
        assert c.json("DELETE", "/api/v1/follows/p1", ta) == {"sub_id": "p1", "following": False}
    assert c.json("GET", "/api/v1/follows", ta) == {"follows": [], "count": 0}
    assert c.json("DELETE", "/api/v1/follows/never", ta) == {"sub_id": "never", "following": False}
    c.json("PUT", "/api/v1/follows/p1", ta)
    assert c.json("GET", "/api/v1/follows", ta)["follows"] == ["p1"]


def test_关注不存在或已拿掉的_404(world):
    c, ta = world["c"], world["ta"]
    for sid in ("nope", "x" * 201, "%2e%2e", "p1%2Fx"):
        r = c.call("PUT", f"/api/v1/follows/{sid}", token=ta)
        assert r.status_code == 404 and _err(r) == "not_found"
    # 表里还是 active、JSON 里已经没有（还没对账）：当作拿掉
    _write_subs(world["data"], [s for s in world["subs"] if s["id"] != "p1"])
    r = c.call("PUT", "/api/v1/follows/p1", token=ta)
    assert r.status_code == 404
    _reconcile(world["data"])
    r = c.call("PUT", "/api/v1/follows/p1", token=ta)
    assert r.status_code == 404
    # JSON 里新加、表里还没有（还没对账）：也不能关注
    _write_subs(world["data"], world["subs"] + [_sub("new", "新节目", "podcast", world["spark"] / "播客/新节目")])
    assert c.call("PUT", "/api/v1/follows/new", token=ta).status_code == 404
    assert c.json("GET", "/api/v1/follows", ta)["follows"] == []


def test_拿掉以后已关注的还能取消(world):
    c, ta = world["c"], world["ta"]
    c.json("PUT", "/api/v1/follows/p1", ta)
    _write_subs(world["data"], [s for s in world["subs"] if s["id"] != "p1"])
    _reconcile(world["data"])
    assert c.json("GET", "/api/v1/follows", ta)["follows"] == ["p1"]
    c.json("DELETE", "/api/v1/follows/p1", ta)
    assert c.json("GET", "/api/v1/follows", ta)["follows"] == []
    assert "p1" not in {s["id"] for s in c.json("GET", "/api/v1/catalog", ta)["subscriptions"]}


def test_两个账号的关注互不影响(world):
    c, ta, tb = world["c"], world["ta"], world["tb"]
    c.json("PUT", "/api/v1/follows/p1", ta)
    c.json("PUT", "/api/v1/follows/p2", tb)
    c.json("PUT", "/api/v1/follows/t1", tb)
    c.json("DELETE", "/api/v1/follows/p2", ta)              # A 取消自己没关注的，B 不受影响
    assert c.json("GET", "/api/v1/follows", ta)["follows"] == ["p1"]
    assert sorted(c.json("GET", "/api/v1/follows", tb)["follows"]) == ["p2", "t1"]
    fa = {s["id"]: s["following"] for s in c.json("GET", "/api/v1/catalog", ta)["subscriptions"]}
    fb = {s["id"]: s["following"] for s in c.json("GET", "/api/v1/catalog", tb)["subscriptions"]}
    assert [k for k, v in fa.items() if v] == ["p1"]
    assert sorted(k for k, v in fb.items() if v) == ["p2", "t1"]
    la = {x["sub_id"] for x in c.json("GET", "/api/v1/latest", ta)["items"]}
    lb = {x["sub_id"] for x in c.json("GET", "/api/v1/latest", tb)["items"]}
    assert la == {"p1"} and lb == {"p2", "t1"}
    c.json("DELETE", "/api/v1/follows/p1", tb)
    assert c.json("GET", "/api/v1/follows", ta)["follows"] == ["p1"]


# ---------------------------------------------------------------- 注册时的默认关注

def _register(world, email):
    conn = db.open_db(str(world["data"]))
    try:
        code = invites.create(conn, email).code
    finally:
        conn.close()
    r = world["c"].call("POST", "/api/v1/auth/register",
                        body={"invite_code": code, "email": email, "password": PW})
    assert r.status_code == 201
    return r.get_json()["token"]


def test_注册后自动有默认关注(world):
    _set_default(world["data"], "p2")
    _set_default(world["data"], "t1")
    tok = _register(world, "new@example.com")
    c = world["c"]
    assert sorted(c.json("GET", "/api/v1/follows", tok)["follows"]) == ["p2", "t1"]
    conn = db.open_db(str(world["data"]))
    try:
        acct = conn.execute("SELECT id FROM accounts WHERE email = ?", ("new@example.com",)).fetchone()
        assert {r["source"] for r in follows.rows(conn, acct["id"])} == {"default"}
    finally:
        conn.close()
    assert c.json("GET", "/api/v1/follows", world["ta"])["follows"] == []     # 已有账号不补


def test_没有默认订阅_注册照常成功(world):
    tok = _register(world, "new@example.com")
    assert world["c"].json("GET", "/api/v1/follows", tok)["follows"] == []


def test_没有任何公共订阅_注册照常成功(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    conn = db.open_db(str(data))
    try:
        code = invites.create(conn, "x@example.com").code
        acct, issued = service.register(conn, code, "x@example.com", PW)
        assert follows.rows(conn, acct["id"]) == []
    finally:
        conn.close()


def test_套默认关注失败_注册整个回滚(world, monkeypatch):
    _set_default(world["data"], "p2")

    def boom(*a, **k):
        raise RuntimeError("套默认关注出错")
    monkeypatch.setattr(follows, "apply_defaults", boom)
    conn = db.open_db(str(world["data"]))
    try:
        code = invites.create(conn, "new@example.com").code
        with pytest.raises(RuntimeError):
            service.register(conn, code, "new@example.com", PW)
        assert conn.execute("SELECT 1 FROM accounts WHERE email = ?", ("new@example.com",)).fetchone() is None
    finally:
        conn.close()


# ---------------------------------------------------------------- 我的最新

def _follow_all(world, token, ids=("p1", "p2", "t1", "bad", "out")):
    for sid in ids:
        world["c"].json("PUT", f"/api/v1/follows/{sid}", token)


def test_我的最新_只含关注的_顺序和字段(world):
    c, ta = world["c"], world["ta"]
    assert c.json("GET", "/api/v1/latest", ta) == {"items": [], "next_before": None}
    c.json("PUT", "/api/v1/follows/p1", ta)
    items = c.json("GET", "/api/v1/latest", ta)["items"]
    assert [x["title"] for x in items] == ["第二期", "第一期", "没日期"]
    assert items[1] == {"sub_id": "p1", "sub_name": "节目一", "kind": "episode", "title": "第一期",
                        "date": "2026-11-01", "path": "Spark/播客/节目一/notes/001_第一期.md", "scope": "public",
                        "rec_count": 0, "episode_files": {
                            "note": "Spark/播客/节目一/notes/001_第一期.md",
                            "speech": "Spark/播客/节目一/speech/001_第一期.md",
                            "transcript": "Spark/播客/节目一/transcripts/001_第一期.md",
                        }}
    assert "episode_files" not in items[0]
    assert items[2]["date"] == ""
    _follow_all(world, ta)
    data = c.json("GET", "/api/v1/latest", ta)
    got = [(x["date"], x["path"]) for x in data["items"]]
    assert got == sorted(got, reverse=True)
    assert data["next_before"] is None
    assert {x["sub_id"] for x in data["items"]} == {"p1", "p2", "t1"}       # bad 跳过；out 在库外，跳过
    assert [x["title"] for x in data["items"]][:3] == ["文章一", "二台一", "第二期"]   # 同一天按 path 从大到小
    art = data["items"][0]
    assert art["kind"] == "article" and art["path"] == "Spark/信息/订阅一/20261105_文章一.md"


def test_我的最新_每条path都能用public_file取到(world):
    c, ta = world["c"], world["ta"]
    _follow_all(world, ta)
    items = c.json("GET", "/api/v1/latest", ta)["items"]
    assert len(items) == 6
    for x in items:
        for path in {x["path"], *x.get("episode_files", {}).values()}:
            r = c.call("GET", "/api/v1/public/file", token=ta, query={"path": path})
            assert r.status_code == 200, path
            assert x["title"] in r.get_data(as_text=True)


def test_我的最新_播客只返回仍在的稿件(world):
    c, ta = world["c"], world["ta"]
    c.json("PUT", "/api/v1/follows/p1", ta)

    def episode():
        return next(x for x in c.json("GET", "/api/v1/latest", ta)["items"] if x["title"] == "第一期")

    assert set(episode()["episode_files"]) == {"note", "speech", "transcript"}
    folder = world["spark"] / "播客" / "节目一"
    (folder / "speech" / "001_第一期.md").unlink()
    assert set(episode()["episode_files"]) == {"note", "transcript"}
    (folder / "transcripts" / "001_第一期.md").unlink()
    assert "episode_files" not in episode()


def test_我的最新_翻页不重不漏(world):
    spark = world["spark"]
    rows = [_row(f"m{i:02d}", i, f"多{i:02d}", f"202611{(i % 4) + 10:02d}" if i % 5 else "",
                 speech_relative_path=f"speech/{i:03d}_多.md") for i in range(1, 31)]
    _show(spark, "播客/节目一", rows)                       # 覆盖处理记录：30 条，日期有重复，有没日期的
    c, ta = world["c"], world["ta"]
    _follow_all(world, ta)
    full = c.json("GET", "/api/v1/latest", ta, query={"limit": "200"})
    assert full["next_before"] is None
    keys = [(x["date"], x["path"]) for x in full["items"]]
    assert len(keys) == len(set(keys)) == 30 + 3
    assert keys == sorted(keys, reverse=True)
    for limit in (1, 2, 3, 7, 32, 33, 34):
        got, pages = _all_latest(c, ta, limit)
        assert got == full["items"], limit
        assert pages == max(1, -(-len(keys) // limit))


def test_我的最新_翻页中途有新内容_旧的不重不漏(world):
    c, ta = world["c"], world["ta"]
    _follow_all(world, ta)
    first = c.json("GET", "/api/v1/latest", ta, query={"limit": "2"})
    before = [(x["date"], x["path"]) for x in first["items"]]
    _show(world["spark"], "播客/节目二", [
        _row("f1", 1, "二台一", "20261103", speech_relative_path="speech/001_二台一.md"),
        _row("f2", 2, "二台二", "20261102", relative_path="transcripts/002_二台二.md"),
        _row("f3", 3, "最新一期", "20261230", speech_relative_path="speech/003_最新一期.md"),
    ])
    rest, _ = [], None
    q = {"limit": "2", "before": first["next_before"]}
    while True:
        page = c.json("GET", "/api/v1/latest", ta, query=q)
        rest += [(x["date"], x["path"]) for x in page["items"]]
        if page["next_before"] is None:
            break
        q["before"] = page["next_before"]
    old = before + rest
    assert len(old) == len(set(old)) == 6
    assert all("最新一期" not in p for _, p in old)        # 比游标新的不插进后面的页
    top = c.json("GET", "/api/v1/latest", ta, query={"limit": "1"})["items"][0]
    assert top["title"] == "最新一期"                       # 缓存跟着处理记录变了


def test_我的最新_处理记录坏了的被跳过_修好以后出现(world):
    c, ta = world["c"], world["ta"]
    _follow_all(world, ta, ("bad", "p2"))
    items = c.json("GET", "/api/v1/latest", ta)["items"]
    assert {x["sub_id"] for x in items} == {"p2"}
    _show(world["spark"], "播客/坏节目", [_row("x1", 1, "修好了", "20261120", speech_relative_path="speech/001_x.md")])
    items = c.json("GET", "/api/v1/latest", ta)["items"]
    assert {x["sub_id"] for x in items} == {"p2", "bad"}


def test_我的最新_处理记录各种坏法(world):
    c, ta = world["c"], world["ta"]
    _follow_all(world, ta, ("bad", "p2"))
    bad = world["spark"] / "播客/坏节目"
    for text in ("[]", '{"entries": []}', '{"entries": {"a": 1, "b": {"ok": true, "speech_relative_path": "../../x"}}}',
                 "[" * 100000, '{"entries": {"z": {"ok": true, "speech_relative_path": "/etc/passwd"}}}'):
        _write(bad / ".manifest.json", text)
        st = os.stat(bad / ".manifest.json")
        os.utime(bad / ".manifest.json", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        r = c.call("GET", "/api/v1/latest", token=ta)
        assert r.status_code == 200
        assert {x["sub_id"] for x in r.get_json()["items"]} == {"p2"}


def test_我的最新_拿掉的订阅_关注的人还看得到旧内容(world):
    c, ta, tb = world["c"], world["ta"], world["tb"]
    c.json("PUT", "/api/v1/follows/p1", ta)
    _write_subs(world["data"], [s for s in world["subs"] if s["id"] != "p1"])
    _reconcile(world["data"])
    items = c.json("GET", "/api/v1/latest", ta)["items"]
    assert [x["title"] for x in items] == ["第二期", "第一期", "没日期"]
    assert all(x["sub_name"] == "节目一" for x in items)
    assert c.json("GET", "/api/v1/latest", tb)["items"] == []


def test_我的最新_库外和点开头的不出现(world, tmp_path):
    spark = world["spark"]
    folder = spark / "播客/节目一"
    (tmp_path / "secret.md").write_text("秘密", encoding="utf-8")
    os.symlink(tmp_path / "secret.md", folder / "speech/009_链接.md")
    (folder / ".hidden").mkdir()
    _write(folder / ".hidden/x.md", "藏")
    os.symlink(folder / ".hidden/x.md", folder / "speech/010_藏.md")
    man = json.loads((folder / ".manifest.json").read_text(encoding="utf-8"))
    man["entries"]["L"] = _row("L", 9, "链接", "20261201", speech_relative_path="speech/009_链接.md")
    man["entries"]["H"] = _row("H", 10, "藏", "20261201", speech_relative_path="speech/010_藏.md")
    man["entries"]["D"] = _row("D", 11, "点", "20261201", speech_relative_path=".hidden/x.md")
    _write(folder / ".manifest.json", json.dumps(man, ensure_ascii=False))
    # 订阅文件夹本身是指向库外的链接
    os.symlink(tmp_path / "outside" / "外面", spark / "播客/链出去")
    subs = world["subs"] + [_sub("lnk", "链出去", "podcast", spark / "播客/链出去")]
    _write_subs(world["data"], subs)
    _reconcile(world["data"])
    c, ta = world["c"], world["ta"]
    _follow_all(world, ta, ("p1", "lnk", "out"))
    items = c.json("GET", "/api/v1/latest", ta)["items"]
    assert [x["title"] for x in items] == ["第二期", "第一期", "没日期"]


def test_我的最新_处理记录里的路径指向目录_不出现(world, tmp_path):
    """第 2 步第 4 批补的缺口：/latest 只回 /public/file 能下载的路径。处理记录里的路径指向目录
    （真目录、指向目录的链接）时，这一条不出现。两层都核：core/catalog.scan 的 isfile 过滤（端到端），
    和 catalog._fetchable 本身（直接调，绕过 scan）。"""
    spark, lib = world["spark"], world["lib"]
    folder = spark / "播客/节目一"
    (folder / "speech/011_目录.md").mkdir()
    _write(folder / "speech/011_目录.md/里面.md", "目录里的")
    (folder / "speech/sub").mkdir()
    os.symlink(folder / "speech/sub", folder / "speech/012_链到目录.md")
    man = json.loads((folder / ".manifest.json").read_text(encoding="utf-8"))
    man["entries"]["DIR"] = _row("DIR", 11, "目录", "20261210", speech_relative_path="speech/011_目录.md")
    man["entries"]["LDIR"] = _row("LDIR", 12, "链到目录", "20261211", speech_relative_path="speech/012_链到目录.md")
    _write(folder / ".manifest.json", json.dumps(man, ensure_ascii=False))
    c, ta = world["c"], world["ta"]
    _follow_all(world, ta, ("p1",))
    items = c.json("GET", "/api/v1/latest", ta)["items"]
    assert [x["title"] for x in items] == ["第二期", "第一期", "没日期"]
    for x in items:
        assert c.call("GET", "/api/v1/public/file", token=ta, query={"path": x["path"]}).status_code == 200
    # 指向目录的路径交给 /public/file 是 404；_fetchable 也要说「下载不了」
    for rel in ("Spark/播客/节目一/speech/011_目录.md", "Spark/播客/节目一/speech/012_链到目录.md"):
        assert c.call("GET", "/api/v1/public/file", token=ta, query={"path": rel}).status_code == 404
        assert api_catalog._fetchable(lib.vault_root, rel) is False
    assert api_catalog._fetchable(lib.vault_root, "Spark/播客/节目一/speech/002_第二期.md") is True


@pytest.mark.parametrize("query, code", [
    ({"limit": "0"}, "bad_request"), ({"limit": "-1"}, "bad_request"), ({"limit": "abc"}, "bad_request"),
    ({"limit": "1.5"}, "bad_request"), ({"limit": "9999999"}, "bad_request"),
    ({"before": "!!"}, "bad_cursor"), ({"before": "e30"}, "bad_cursor"), ({"before": "x" * 5000}, "bad_cursor"),
    ({"before": "WyIyMDI2IiwieCJd"}, "bad_cursor"),            # ["2026","x"]：日期写法不对
])
def test_我的最新_参数不对400(world, query, code):
    r = world["c"].call("GET", "/api/v1/latest", token=world["ta"], query=query)
    assert r.status_code == 400 and _err(r) == code


def test_我的最新_参数给两个400_limit超过200按200(world):
    c, ta = world["c"], world["ta"]
    r = c.call("GET", "/api/v1/latest?limit=1&limit=2", token=ta)
    assert r.status_code == 400
    rows = [_row(f"m{i:03d}", i, f"多{i}", "20261101", speech_relative_path=f"speech/{i:03d}_多.md")
            for i in range(1, 211)]
    _show(world["spark"], "播客/节目一", rows)
    c.json("PUT", "/api/v1/follows/p1", ta)
    data = c.json("GET", "/api/v1/latest", ta, query={"limit": "500"})
    assert len(data["items"]) == 200 and data["next_before"] is not None
    assert len(c.json("GET", "/api/v1/latest", ta)["items"]) == api_catalog.DEFAULT_LIMIT


def test_我的最新_全局读取的替身开着跑通(world, monkeypatch):
    guards = install_guards(monkeypatch)
    c, ta = world["c"], world["ta"]
    _follow_all(world, ta)
    _write_subs(world["data"], [s for s in world["subs"] if s["id"] != "p2"])
    _reconcile(world["data"])
    assert len(c.json("GET", "/api/v1/latest", ta)["items"]) == 6
    c.json("GET", "/api/v1/catalog", ta)
    assert guards.hits == [] and guards.spawned == []


def test_订阅列表读不出来_503(world):
    c, ta = world["c"], world["ta"]
    c.json("PUT", "/api/v1/follows/p1", ta)
    with open(library.subscriptions_path(str(world["data"])), "w", encoding="utf-8") as f:
        f.write("{坏")
    for m, p in (("GET", "/api/v1/catalog"), ("GET", "/api/v1/latest"), ("PUT", "/api/v1/follows/p2")):
        r = c.call(m, p, token=ta)
        assert r.status_code == 503 and _err(r) == "subscriptions_unavailable"
        assert str(world["tmp"]) not in r.get_data(as_text=True)


def test_我的最新_标题里有孤立代理项_不500(world):
    folder = world["spark"] / "播客/节目一"
    man = json.loads((folder / ".manifest.json").read_text(encoding="utf-8"))
    man["entries"]["e1"]["entry"]["title"] = "坏\ud800字"
    (folder / ".manifest.json").write_text(json.dumps(man), encoding="utf-8")
    c, ta = world["c"], world["ta"]
    c.json("PUT", "/api/v1/follows/p1", ta)
    titles = [x["title"] for x in c.json("GET", "/api/v1/latest", ta)["items"]]
    assert len(titles) == 3 and "坏?字" in titles


def test_我的最新_folder是相对路径_按名字推(world):
    subs = [dict(s, folder="播客/节目一") if s["id"] == "p1" else s for s in world["subs"]]
    _write_subs(world["data"], subs)
    c, ta = world["c"], world["ta"]
    c.json("PUT", "/api/v1/follows/p1", ta)
    assert len(c.json("GET", "/api/v1/latest", ta)["items"]) == 3
