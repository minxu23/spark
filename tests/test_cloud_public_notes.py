"""Spark Cloud v0.7 批 7a：公共文章上的划线、批注、读后感，和「N 人划过」
（docs/云端规格/v0.7-社交与数据主权.md 第三节）。

核对：骨架文本对表（tests/fixtures/skeleton_cases.json）；定位（重复句、找不到、太短、文章更新后重新找）；
人数只算「别的账号」、同一账号一人、小于 2 不返回、关闭计入后不进别人的人数、区间原文来自文章不来自任何人选的字；
划线不能公开、公开要昵称；别人看不到私有笔记、也看不到账号 id 和邮箱；别人的笔记改、删都是 404；限额；写入限速。
不联网，数据在 tmp_path。
"""

from __future__ import annotations

import json
import pathlib

import pytest

from cloud import db
from cloud.accounts import nicknames, passwords, public_notes, service
from cloud.api import app as api_app
from cloud.api import public_notes as notes_api
from cloud.public import library
from cloud.public import skeleton as sk
from tests.test_cloud_api_catalog import DOMAIN, PW, Client

A, B, C = "a@example.com", "b@example.com", "c@example.com"
DOC = "Spark/信息/订阅一/20261105_文章一.md"
BODY = ("# 文章一\n\n这是第一段，里面有一句话值得划线。\n\n"
        "第二段说的是别的事情，也很长，足够用来测试。\n\n"
        "重复的一句。中间隔着别的话。重复的一句。\n")
CASES = json.loads((pathlib.Path(__file__).parent / "fixtures" / "skeleton_cases.json").read_text("utf-8"))


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 10, r=8, p=1))


def _make_app(root):
    app = api_app.create_app(str(root), DOMAIN)
    if "public_notes.get_notes" not in app.view_functions:      # 合入 app.py 以后这里不再需要
        app.register_blueprint(notes_api.bp, url_prefix=api_app.PREFIX)
    return app


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "cloud-data"
    root.mkdir()
    conn = db.open_db(str(root))
    for email in (A, B, C):
        service.create_account(conn, email, PW)
    ids = {r["email"]: r["id"] for r in conn.execute("SELECT id, email FROM accounts")}
    for email, nick in ((A, "阿甲"), (B, "阿乙")):                 # C 没有昵称
        nicknames.change(conn, ids[email], nick)
    conn.close()
    lib = library.locate(str(root))
    library.ensure(lib)
    doc = pathlib.Path(lib.vault_root) / DOC
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text(BODY, encoding="utf-8")
    c = Client(_make_app(root))
    return {"root": root, "ids": ids, "c": c, "doc": doc, "t": {e: c.token(e) for e in (A, B, C)}}


def _post(env, who, **body):
    body.setdefault("path", DOC)
    return env["c"].call("POST", "/api/v1/public-notes", token=env["t"][who], body=body)


def _view(env, who, path=DOC):
    r = env["c"].call("GET", "/api/v1/public-notes", token=env["t"][who], query={"path": path})
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_json()


QUOTE = "这是第一段，里面有一句话值得划线"


# ---------------------------------------------------------------- 骨架

@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_骨架对表(case):
    s = sk.build(case["md"])
    assert s.text == case["skeleton"]
    for q in case["queries"]:
        assert sk.locate(s.text, q["quote"], q["before"]) == (q["start"], q["end"])
        assert s.snippet(q["start"], q["end"]) == q["snippet"]


def test_定位_太短_找不到_重复分不出():
    s = sk.build(BODY).text
    with pytest.raises(sk.TooShort):
        sk.locate(s, "。，！", "")
    with pytest.raises(sk.TooShort):
        sk.locate(s, "字", "")
    with pytest.raises(sk.NotFound):
        sk.locate(s, "文章里没有这句话", "")
    with pytest.raises(sk.Ambiguous):
        sk.locate(s, "重复的一句", "")
    a, b = sk.locate(s, "重复的一句", "中间隔着别的话")
    assert s[a:b] == sk.fold("重复的一句") and a > s.index(sk.fold("重复的一句"))


def test_人数扫描_同一账号一人_小于门槛不出_相邻同数合并():
    segs = public_notes.people_segments({"x": [(0, 10), (5, 15)], "y": [(8, 20)], "z": [(100, 110)]})
    assert segs == [(8, 15, 2)]
    assert public_notes.people_segments({"x": [(0, 10), (2, 5)]}) == []                # 同一账号盖多次还是一人
    assert public_notes.people_segments({"x": [(0, 10)], "y": [(10, 20)]}) == []        # 首尾相接不算重叠
    assert public_notes.people_segments({"x": [(0, 10)], "y": [(0, 10)], "z": [(5, 10)]}) == [(0, 5, 2), (5, 10, 3)]


# ---------------------------------------------------------------- 接口

def test_要登录_文章不在_被隐藏_不是md_都404(env):
    c = env["c"]
    assert c.call("GET", "/api/v1/public-notes", query={"path": DOC}).status_code == 401
    for path in ("Spark/不存在.md", "../x.md", "Spark/信息/订阅一/20261105_文章一.txt", ".hidden/x.md"):
        r = c.call("GET", "/api/v1/public-notes", token=env["t"][A], query={"path": path})
        assert r.status_code in (400, 404), (path, r.status_code)
    assert _post(env, A, kind="highlight", quote=QUOTE, path="Spark/不存在.md").status_code == 404


def test_划线_批注_读后感_各自存下来_我的列表里看得到(env):
    r = _post(env, A, kind="highlight", quote=QUOTE)
    assert r.status_code == 201 and r.get_json()["visibility"] == "private"
    r = _post(env, A, kind="note", quote="第二段说的是别的事情", text="我的批注")
    assert r.status_code == 201 and r.get_json()["text"] == "我的批注"
    r = _post(env, A, kind="reflection", text="整篇读后的想法")
    assert r.status_code == 201 and r.get_json()["start"] is None
    mine = _view(env, A)["mine"]
    assert sorted(m["kind"] for m in mine) == ["highlight", "note", "reflection"]
    assert _post(env, A, kind="reflection", text="再来一条").status_code == 409              # 每篇一条
    again = _post(env, A, kind="highlight", quote=QUOTE)                                     # 同一段再划：不加
    assert again.status_code == 201 and len(_view(env, A)["mine"]) == 3
    page = env["c"].call("GET", "/api/v1/public-notes/mine", token=env["t"][A]).get_json()
    assert len(page["entries"]) == 3 and page["next"] is None and {e["path"] for e in page["entries"]} == {DOC}


def test_定位出错的各种请求(env):
    assert _post(env, A, kind="highlight", quote="文章里没有的话").get_json()["error"]["code"] == "quote_not_found"
    assert _post(env, A, kind="highlight", quote="字").get_json()["error"]["code"] == "quote_too_short"
    assert _post(env, A, kind="highlight", quote="重复的一句").get_json()["error"]["code"] == "ambiguous_quote"
    assert _post(env, A, kind="highlight", quote="重复的一句", before="中间隔着别的话").status_code == 201
    assert _post(env, A, kind="highlight", quote="字" * 501).get_json()["error"]["code"] == "quote_too_long"
    assert _post(env, A, kind="note", quote=QUOTE).status_code == 400                         # 批注没有话
    assert _post(env, A, kind="note", quote=QUOTE, text="x" * 2001).get_json()["error"]["code"] == "text_too_long"
    assert _post(env, A, kind="nope", quote=QUOTE).status_code == 400
    assert _post(env, A, kind="note", quote=QUOTE, text="带\x00控制字符").status_code == 400
    assert _post(env, A, kind="note", quote=QUOTE, text="   ").status_code == 400


def test_公开_划线不行_没昵称不行_改回私有马上看不到(env):
    c, t = env["c"], env["t"]
    hl = _post(env, A, kind="highlight", quote=QUOTE).get_json()["id"]
    r = c.call("PUT", f"/api/v1/public-notes/{hl}", token=t[A], body={"visibility": "public"})
    assert r.status_code == 409 and r.get_json()["error"]["code"] == "highlight_stays_private"
    note = _post(env, C, kind="note", quote=QUOTE, text="没昵称的批注").get_json()["id"]
    r = c.call("PUT", f"/api/v1/public-notes/{note}", token=t[C], body={"visibility": "public"})
    assert r.status_code == 403 and r.get_json()["error"]["code"] == "nickname_required"
    mine = _post(env, A, kind="note", quote="第二段说的是别的事情", text="可以公开的批注").get_json()["id"]
    refl = _post(env, A, kind="reflection", text="可以公开的读后感").get_json()["id"]
    assert _view(env, B)["others"] == []                                                    # 默认私有
    for nid in (mine, refl):
        assert c.call("PUT", f"/api/v1/public-notes/{nid}", token=t[A], body={"visibility": "public"}).status_code == 200
    others = _view(env, B)["others"]
    assert sorted((o["kind"], o["nickname"], o["text"]) for o in others) == [
        ("note", "阿甲", "可以公开的批注"), ("reflection", "阿甲", "可以公开的读后感")]
    blob = json.dumps(_view(env, B), ensure_ascii=False)
    assert env["ids"][A] not in blob and A not in blob and "account" not in blob                # 没有账号 id、邮箱
    assert c.call("PUT", f"/api/v1/public-notes/{mine}", token=t[A], body={"visibility": "private"}).status_code == 200
    assert [o["kind"] for o in _view(env, B)["others"]] == ["reflection"]
    assert c.call("PUT", f"/api/v1/public-notes/{mine}", token=t[A], body={"text": "改了"}).get_json()["text"] == "改了"


def test_别人的笔记_改和删都是404_自己能删(env):
    c, t = env["c"], env["t"]
    nid = _post(env, A, kind="note", quote=QUOTE, text="我的").get_json()["id"]
    for method, body in (("PUT", {"text": "x"}), ("DELETE", None)):
        r = c.call(method, f"/api/v1/public-notes/{nid}", token=t[B], body=body)
        assert r.status_code == 404
    assert c.call("DELETE", "/api/v1/public-notes/" + "0" * 32, token=t[A]).status_code == 404
    assert c.call("DELETE", f"/api/v1/public-notes/{nid}", token=t[A]).status_code == 204
    assert _view(env, A)["mine"] == []
    assert c.call("PUT", f"/api/v1/public-notes/{nid}", token=t[A], body={"text": "x"}).status_code == 404


def test_N人划过_只算别的账号_同一账号一人_不到2个别人不显示_区间原文来自文章(env):
    _post(env, A, kind="highlight", quote=QUOTE)
    assert _view(env, B)["people"] == []                                                   # 只有 1 个别人
    _post(env, B, kind="highlight", quote="第一段，里面有一句话")                              # 和 A 的划线重叠
    assert [p["people"] for p in _view(env, C)["people"]] == [2]
    assert _view(env, A)["people"] == []                                                   # A 看：别人只有 B 一个
    assert _view(env, B)["people"] == []
    seen = _view(env, C)["people"]
    assert len(seen) == 1 and seen[0]["people"] == 2
    assert seen[0]["text"] == "第一段，里面有一句话"
    # 同一账号多条重叠只算一人
    _post(env, B, kind="note", quote="一句话值得划线", text="b 的批注")
    assert _view(env, C)["people"][0]["people"] == 2
    # 第三个账号划线以后，C 以外的人看到 2，C 自己看到的是别人（A、B）
    _post(env, C, kind="highlight", quote="里面有一句话值得")
    assert _view(env, A)["people"] and max(p["people"] for p in _view(env, A)["people"]) == 2
    assert max(p["people"] for p in _view(env, C)["people"]) == 2


def test_区间原文不带任何人选中的字(env):
    _post(env, A, kind="highlight", quote="这是第一段，里面有一句话值得划线")
    _post(env, B, kind="highlight", quote="里面有一句话")
    _post(env, C, kind="highlight", quote="里面有一句话")
    seg = _view(env, A)["people"]
    assert len(seg) == 1 and seg[0]["people"] == 2
    assert seg[0]["text"] == "里面有一句话"                                                  # 只有两人重叠的这一段
    assert "值得划线" not in json.dumps(seg, ensure_ascii=False)                            # A 的更长的选择不在里面


def test_关闭计入_他的划线不进别人的人数_自己的照常(env):
    c, t = env["c"], env["t"]
    _post(env, A, kind="highlight", quote=QUOTE)
    _post(env, B, kind="highlight", quote=QUOTE)
    assert _view(env, C)["people"][0]["people"] == 2
    assert c.call("PUT", "/api/v1/account/social", token=t[B], body={"count_highlights": False}).status_code == 200
    assert c.call("GET", "/api/v1/account/social", token=t[B]).get_json() == {"count_highlights": False}
    assert _view(env, C)["people"] == []
    assert len(_view(env, B)["mine"]) == 1
    assert c.call("PUT", "/api/v1/account/social", token=t[B], body={"count_highlights": "no"}).status_code == 400


def test_文章更新后重新定位_找不到的标原文已变_不进人数(env):
    _post(env, A, kind="highlight", quote=QUOTE)
    _post(env, B, kind="highlight", quote=QUOTE)
    first = _view(env, C)
    assert len(first["people"]) == 1
    env["doc"].write_text("新增的开头。\n\n" + BODY, encoding="utf-8")                       # 位置整体后移
    after = _view(env, C)
    assert after["sha"] != first["sha"] and after["people"][0]["start"] > first["people"][0]["start"]
    assert [m["stale"] for m in _view(env, A)["mine"]] == [False]
    env["doc"].write_text("# 全改了\n\n完全不同的内容，没有原来的话。\n", encoding="utf-8")
    gone = _view(env, C)
    assert gone["people"] == [] and [m["stale"] for m in _view(env, A)["mine"]] == [True]
    env["doc"].write_text(BODY, encoding="utf-8")                                            # 原文回来，笔记又对上
    assert [m["stale"] for m in _view(env, A)["mine"]] == [False]


def test_骨架长度和sha随响应返回_客户端用来核对(env):
    got = _view(env, A)
    s = sk.build(BODY)
    import hashlib
    assert got["skeleton"] == {"length": len(s.text), "sha": hashlib.sha256(s.text.encode()).hexdigest()}


def test_限额_每篇每人和写入限速(env, monkeypatch):
    monkeypatch.setattr(public_notes, "PER_DOC_MAX", 2)
    assert _post(env, A, kind="highlight", quote="这是第一段").status_code == 201
    assert _post(env, A, kind="highlight", quote="第二段说的是").status_code == 201
    r = _post(env, A, kind="highlight", quote="足够用来测试")
    assert r.status_code == 409 and r.get_json()["error"]["code"] == "too_many_notes"
    assert _post(env, A, kind="reflection", text="读后感不占这个额度").status_code == 201
    monkeypatch.setattr(notes_api, "WRITES_PER_MINUTE", 2)
    codes = [_post(env, B, kind="highlight", quote=q).status_code for q in ("这是第一段", "第二段说的是", "足够用来测试")]
    assert codes == [201, 201, 429]


def test_我的列表分页(env, monkeypatch):
    monkeypatch.setattr(public_notes, "MINE_PAGE", 2)
    for q in ("这是第一段", "第二段说的是", "足够用来测试"):
        assert _post(env, A, kind="highlight", quote=q).status_code == 201
    c, t = env["c"], env["t"]
    p1 = c.call("GET", "/api/v1/public-notes/mine", token=t[A]).get_json()
    assert len(p1["entries"]) == 2 and p1["next"]
    p2 = c.call("GET", "/api/v1/public-notes/mine", token=t[A], query={"before": p1["next"]}).get_json()
    assert len(p2["entries"]) == 1 and p2["next"] is None
    assert not ({e["id"] for e in p1["entries"]} & {e["id"] for e in p2["entries"]})
    assert c.call("GET", "/api/v1/public-notes/mine", token=t[A], query={"before": "乱写"}).status_code == 400
    assert c.call("GET", "/api/v1/public-notes/mine", token=t[B]).get_json()["entries"] == []


def test_账号行删掉时笔记跟着没(env):
    """表上有 ON DELETE CASCADE（注销清除时账号行留作墓碑，但别的清理路径不会留下孤儿笔记）。C 没设昵称，没有别的引用。"""
    _post(env, C, kind="highlight", quote=QUOTE)
    conn = db.open_db(str(env["root"]))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("DELETE FROM sessions WHERE account_id = ?", (env["ids"][C],))
    conn.execute("DELETE FROM accounts WHERE id = ?", (env["ids"][C],))
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM public_notes").fetchone()[0] == 0
    conn.close()
