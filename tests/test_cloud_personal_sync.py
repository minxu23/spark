"""Spark Cloud v0.8 批 8a：个人版连接的两个云端接口（docs/云端规格/v0.8-个人版连接.md 第三、五节）。

GET /follows/tree：只含账号关注、还在目录里的订阅；过滤同 /public/tree；换个账号看到他自己的；要登录。
PUT /public-notes/highlights：整篇替换划线；找不到的进 skipped 不拖累别的；不动批注和读后感；不动别人；超限 400。
不联网，数据在 tmp_path。
"""

from __future__ import annotations

import os
import pathlib

import pytest

from cloud import db
from cloud.accounts import passwords, public_notes as notes
from tests.test_cloud_api_catalog import EMAIL_A, EMAIL_B, world  # noqa: F401  (world 是 fixture)

DOC = "Spark/信息/订阅一/20261105_文章一.md"
BODY = ("# 文章一\n\n这是第一段，里面有一句话值得划线。\n\n"
        "第二段说的是别的事情，也很长，足够用来测试。\n\n"
        "重复的一句。中间隔着别的话。重复的一句。\n")
Q1 = "这是第一段，里面有一句话值得划线"
Q2 = "第二段说的是别的事情，也很长"


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 10, r=8, p=1))


def _tree(world, token):
    r = world["c"].call("GET", "/api/v1/follows/tree", token=token)
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_json()


def _follow(world, token, sid):
    r = world["c"].call("PUT", f"/api/v1/follows/{sid}", token=token)
    assert r.status_code == 200, r.get_data(as_text=True)


def _put(world, token, highlights, path=DOC):
    return world["c"].call("PUT", "/api/v1/public-notes/highlights", token=token,
                           body={"path": path, "highlights": highlights})


@pytest.fixture
def doc(world):
    p = pathlib.Path(world["lib"].vault_root) / DOC
    p.write_text(BODY, encoding="utf-8")
    return p


def _rows(world, account, kind=None):
    conn = db.open_db(str(world["data"]))
    try:
        sql = "SELECT * FROM public_notes WHERE account_id = ?"
        args = [account]
        if kind:
            sql += " AND kind = ?"
            args.append(kind)
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


# ---------------------------------------------------------------- follows/tree

def test_要登录(world):
    assert world["c"].call("GET", "/api/v1/follows/tree").status_code == 401


def test_没关注什么都没有(world):
    assert _tree(world, world["ta"]) == {"subscriptions": [], "count": 0}


def test_只含关注的订阅_路径能直接下载(world):
    _follow(world, world["ta"], "p1")
    out = _tree(world, world["ta"])
    assert out["count"] == 1
    sub = out["subscriptions"][0]
    assert sub["id"] == "p1" and sub["folder"] == "Spark/播客/节目一"
    paths = [f["path"] for f in sub["files"]]
    assert paths and all(p.startswith("Spark/播客/节目一/") for p in paths)
    assert not any(os.path.basename(p).startswith(".") for p in paths)       # 处理记录不列
    for f in sub["files"]:
        assert set(f) == {"path", "sha", "size"}
        r = world["c"].call("GET", "/api/v1/public/file", token=world["ta"], query={"path": f["path"]})
        assert r.status_code == 200 and len(r.data) == f["size"]


def test_换个账号看到他自己的(world):
    _follow(world, world["ta"], "p1")
    _follow(world, world["tb"], "t1")
    a, b = _tree(world, world["ta"]), _tree(world, world["tb"])
    assert [s["id"] for s in a["subscriptions"]] == ["p1"]
    assert [s["id"] for s in b["subscriptions"]] == ["t1"]
    assert not any("节目一" in f["path"] for s in b["subscriptions"] for f in s["files"])


def test_不带账号信息(world):
    _follow(world, world["ta"], "p1")
    text = world["c"].call("GET", "/api/v1/follows/tree", token=world["ta"]).get_data(as_text=True)
    assert EMAIL_A not in text and world["a"]["id"] not in text


def test_管理员隐藏的剪藏和符号链接不列(world):
    _follow(world, world["ta"], "t1")
    folder = pathlib.Path(world["lib"].spark_dir) / "信息" / "订阅一"
    os.symlink("/etc/hosts", folder / "link.md")
    paths = [f["path"] for f in _tree(world, world["ta"])["subscriptions"][0]["files"]]
    assert not any(p.endswith("link.md") for p in paths)
    assert DOC in paths


def test_订阅文件夹外的订阅_folder为空(world):
    _follow(world, world["ta"], "out")
    sub = _tree(world, world["ta"])["subscriptions"][0]
    assert sub["folder"] is None and sub["files"] == []


def test_过多文件截断(world, monkeypatch):
    from cloud.api import personal_sync
    monkeypatch.setattr(personal_sync, "MAX_FILES_PER_SUB", 1)
    _follow(world, world["ta"], "p1")
    sub = _tree(world, world["ta"])["subscriptions"][0]
    assert len(sub["files"]) == 1 and sub["truncated"] is True


# ---------------------------------------------------------------- highlights

def test_整篇替换_新增保留删除(world, doc):
    r = _put(world, world["ta"], [{"quote": Q1}, {"quote": Q2}])
    assert r.status_code == 200 and (r.get_json()["added"], r.get_json()["kept"], r.get_json()["removed"]) == (2, 0, 0)
    r = _put(world, world["ta"], [{"quote": Q1}])
    assert r.get_json() == {"kept": 1, "added": 0, "removed": 1, "skipped": []}
    r = _put(world, world["ta"], [])
    assert r.get_json()["removed"] == 1
    assert _rows(world, world["a"]["id"], "highlight") == []


def test_找不到的进skipped_别的照做(world, doc):
    r = _put(world, world["ta"], [{"quote": "文章里根本没有这句话的内容"}, {"quote": Q1}, {"quote": "短"}, {"quote": "重复的一句"}, 7])
    body = r.get_json()
    assert r.status_code == 200 and body["added"] == 1
    assert {s["index"]: s["code"] for s in body["skipped"]} == {
        0: "quote_not_found", 2: "quote_too_short", 3: "ambiguous_quote", 4: "bad_request"}


def test_不动批注和读后感_不动别人(world, doc):
    aid, bid = (world["a"]["id"], world["b"]["id"])
    conn = db.open_db(str(world["data"]))
    try:
        notes.create(conn, aid, DOC, "x", BODY, "note", quote=Q1, text="我的批注")
        notes.create(conn, aid, DOC, "x", BODY, "reflection", text="读后感")
        notes.create(conn, bid, DOC, "x", BODY, "highlight", quote=Q2)
    finally:
        conn.close()
    _put(world, world["ta"], [{"quote": Q1}])
    _put(world, world["ta"], [])
    assert {r["kind"] for r in _rows(world, aid)} == {"note", "reflection"}
    assert len(_rows(world, bid, "highlight")) == 1


def test_超过200条_400(world, doc):
    r = _put(world, world["ta"], [{"quote": Q1}] * 201)
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "too_many_notes"


def test_重复条目只算一条(world, doc):
    r = _put(world, world["ta"], [{"quote": Q1}, {"quote": Q1}])
    assert r.get_json()["added"] == 1


def test_文章不存在_404_要登录(world, doc):
    assert _put(world, world["ta"], [], path="Spark/信息/订阅一/没有.md").status_code == 404
    assert world["c"].call("PUT", "/api/v1/public-notes/highlights", body={"path": DOC, "highlights": []}).status_code == 401


def test_highlights不是列表_400(world, doc):
    r = world["c"].call("PUT", "/api/v1/public-notes/highlights", token=world["ta"], body={"path": DOC, "highlights": "x"})
    assert r.status_code == 400
