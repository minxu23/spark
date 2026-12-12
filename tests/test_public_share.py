"""M8 上行：阅读页逐条公开批注、读后感，逐篇推荐剪藏（core/public_share.py + /api/public-share）。端到端：真的云端 Flask app。"""
from __future__ import annotations

import pathlib

import pytest

from cloud import db
from cloud.accounts import nicknames
from core import public_share
from tests.public_link_support import fast_hash, link, world  # noqa: F401
from tests.test_public_link_settings import _call, client  # noqa: F401

DOC = "Spark/信息/订阅一/20261105_文章一.md"
BODY = ("# 文章一\n\n这是第一段，里面有一句话值得划线。\n\n"
        "第二段说的是别的事情，也很长，足够用来测试。\n")
NOTED = (BODY.replace("里面有一句话值得划线", "==里面有一句话值得划线==[^note-1]")
         + "\n[^note-1]: 我的批注\n")


def _cloud_doc(link):
    return pathlib.Path(link.world["lib"].vault_root) / DOC


def _setup(link, nick=True, text=NOTED):
    _cloud_doc(link).write_text(BODY, "utf-8")
    link.follow("t1")
    link.connect()
    assert link.sync()["ok"]
    link.local(DOC).write_text(text, "utf-8")
    if nick:
        conn = db.open_db(str(link.world["data"]))
        nicknames.change(conn, link.world["a"]["id"], "阿甲")
        conn.close()


def _rows(link):
    conn = db.open_db(str(link.world["data"]))
    try:
        return [dict(r) for r in conn.execute("SELECT kind, text, visibility FROM public_notes WHERE account_id = ? AND kind <> 'highlight'",
                                              (link.world["a"]["id"],))]
    finally:
        conn.close()


def _view(client, path=DOC):
    return _call(client, "GET", f"/api/public-share/notes?path={path}").get_json()


def test_没连时接口回400(link, client):
    assert _call(client, "GET", f"/api/public-share/notes?path={DOC}").status_code == 400
    assert _call(client, "POST", "/api/public-share/notes", {"path": DOC, "key": "k", "action": "publish"}).status_code == 400
    assert _call(client, "GET", f"/api/public-share/clip?path={DOC}").status_code == 400


def test_列出批注_默认没公开_不联网也不自动公开(link, client):
    _setup(link)
    link.log.clear()
    v = _view(client)
    assert v["eligible"] and [(i["kind"], i["text"], i["state"]) for i in v["items"]] == [("note", "我的批注", "private")]
    assert not [x for x in link.log if "public-notes" in x[1]]
    link.sync()                                      # 同步一轮也不会公开
    assert _rows(link) == []


def test_公开_改字更新_撤回(link, client):
    _setup(link)
    key = _view(client)["items"][0]["key"]
    r = _call(client, "POST", "/api/public-share/notes", {"path": DOC, "key": key, "action": "publish"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["items"][0]["state"] == "public"
    assert [(x["kind"], x["text"], x["visibility"]) for x in _rows(link)] == [("note", "我的批注", "public")]
    assert _call(client, "POST", "/api/public-share/notes", {"path": DOC, "key": key, "action": "publish"}).status_code == 409
    # 本地改字：状态变成 changed，点更新才同步
    link.local(DOC).write_text(NOTED.replace("我的批注", "改过的批注"), "utf-8")
    v = _view(client)
    assert v["items"][0]["state"] == "changed" and v["items"][0]["key"] == key
    assert _rows(link)[0]["text"] == "我的批注"
    r = _call(client, "POST", "/api/public-share/notes", {"path": DOC, "key": key, "action": "update"})
    assert r.status_code == 200 and r.get_json()["items"][0]["state"] == "public"
    assert _rows(link)[0]["text"] == "改过的批注"
    # 本地删掉：列在 removed，点撤回服务器上才删
    link.local(DOC).write_text(BODY, "utf-8")
    v = _view(client)
    assert v["items"] == [] and [x["key"] for x in v["removed"]] == [key]
    assert len(_rows(link)) == 1
    r = _call(client, "POST", "/api/public-share/notes", {"path": DOC, "key": key, "action": "withdraw"})
    assert r.status_code == 200 and r.get_json()["removed"] == [] and _rows(link) == []
    assert public_share.pl.load_state(public_share.pl.config())["shared"] == {}


def test_读后感_公开后再改字_按更新处理(link, client):
    _setup(link, text=BODY + "\n## 读后感\n\n第一版读后感\n")
    it = [i for i in _view(client)["items"] if i["kind"] == "reflection"][0]
    assert _call(client, "POST", "/api/public-share/notes", {"path": DOC, "key": it["key"], "action": "publish"}).status_code == 200
    link.local(DOC).write_text(BODY + "\n## 读后感\n\n第二版读后感\n", "utf-8")
    assert _view(client)["items"][0]["state"] == "changed"
    assert _call(client, "POST", "/api/public-share/notes", {"path": DOC, "key": it["key"], "action": "update"}).status_code == 200
    assert [(r["kind"], r["text"]) for r in _rows(link)] == [("reflection", "第二版读后感")]


def test_没昵称公开失败_不留私人副本_不记录(link, client):
    _setup(link, nick=False)
    key = _view(client)["items"][0]["key"]
    r = _call(client, "POST", "/api/public-share/notes", {"path": DOC, "key": key, "action": "publish"})
    assert r.status_code == 403 and "昵称" in r.get_json()["error"]
    assert _rows(link) == []
    assert public_share.pl.load_state(public_share.pl.config())["shared"] == {}


def test_同步一轮不冲掉公开记录(link, client):
    _setup(link)
    key = _view(client)["items"][0]["key"]
    _call(client, "POST", "/api/public-share/notes", {"path": DOC, "key": key, "action": "publish"})
    assert link.sync()["ok"]
    assert key in public_share.pl.load_state(public_share.pl.config())["shared"]


def test_不是下载来的文章_不能公开(link, client):
    _setup(link)
    v = _call(client, "GET", "/api/public-share/notes?path=Spark/信息/别处/x.md").get_json()
    assert v["eligible"] is False
    assert _call(client, "POST", "/api/public-share/notes",
                 {"path": "Spark/信息/别处/x.md", "key": "k", "action": "publish"}).status_code == 400
    assert _call(client, "POST", "/api/public-share/notes", {"path": DOC, "key": "k", "action": "bogus"}).status_code == 400


def test_本地键稳定_同一划线两条批注各一个键():
    text = BODY.replace("里面有一句话值得划线", "==里面有一句话值得划线==[^note-1][^note-2]") + "\n[^note-1]: 甲\n[^note-2]: 乙\n"
    a = public_share.local_notes("p.md", text)
    b = public_share.local_notes("p.md", text)
    assert [x["key"] for x in a] == [x["key"] for x in b] and len({x["key"] for x in a}) == 2
    assert [x["text"] for x in a] == ["甲", "乙"]
    assert public_share.local_notes("p.md", "没有笔记") == []


# ---------------------------------------------------------------- 广场剪藏

CLIP = "Spark/剪藏/20261212_一篇剪藏.md"
CLIP_MD = ("---\ntitle: 一篇剪藏\nurl: https://example.org/post/1\n---\n\n# 一篇剪藏\n\n"
           "正文正文正文，==这句划过线==[^note-1]，还有一段。\n\n[^note-1]: 私人批注不能上传\n")


def _clip(link, text=CLIP_MD, images=None):
    link.connect()
    conn = db.open_db(str(link.world["data"]))
    nicknames.change(conn, link.world["a"]["id"], "阿甲")
    conn.close()
    p = link.local(CLIP)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, "utf-8")
    for name, data in (images or {}).items():
        (p.parent / "attachments").mkdir(exist_ok=True)
        (p.parent / "attachments" / name).write_bytes(data)


def test_剪藏_只收剪藏文件夹(link, client):
    _setup(link)
    v = _call(client, "GET", f"/api/public-share/clip?path={DOC}").get_json()
    assert v["eligible"] is False
    r = _call(client, "POST", "/api/public-share/clip", {"path": DOC})
    assert r.status_code == 400


def test_剪藏_推荐前去掉笔记_服务器上没有私人批注(link, client):
    _clip(link)
    v = _call(client, "GET", f"/api/public-share/clip?path={CLIP}").get_json()
    assert v == {"eligible": True, "images": 0, "shared": None}
    r = _call(client, "POST", "/api/public-share/clip", {"path": CLIP})
    assert r.status_code == 200, r.get_json()
    shared = r.get_json()["shared"]["path"]
    assert shared.startswith("Spark/")
    on_server = (pathlib.Path(link.world["lib"].vault_root) / shared)
    text = on_server.read_text("utf-8") if on_server.exists() else ""
    assert "私人批注" not in text and "==" not in text
    assert _call(client, "GET", f"/api/public-share/clip?path={CLIP}").get_json()["shared"]["path"] == shared


def test_剪藏_带图片_只传服务器要的图(link, client):
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    name = "0123456789abcdef.png"
    md = CLIP_MD.replace("正文正文正文", f"![图](attachments/{name})\n\n正文正文正文")
    _clip(link, md, {name: png})
    link.log.clear()
    r = _call(client, "POST", "/api/public-share/clip", {"path": CLIP})
    assert r.status_code == 200, r.get_json()
    assert [x for x in link.log if x[0] == "PUT" and "/images/" in x[1]]


@pytest.mark.parametrize("fix,want", [
    (lambda t: t.replace("url: https://example.org/post/1\n", ""), "原链接"),
    (lambda t: t.replace("---\ntitle", "---\nstub: true\ntitle", 1), "没抓到正文"),
    (lambda t: t.replace("正文正文正文", "![图](attachments/0123456789abcdef.png)\n\n正文"), "找不到"),
])
def test_剪藏_不能推荐的原因给人看(link, client, fix, want):
    _clip(link, fix(CLIP_MD))
    r = _call(client, "POST", "/api/public-share/clip", {"path": CLIP})
    assert r.status_code == 400 and want in r.get_json()["error"]
    view = _call(client, "GET", f"/api/public-share/clip?path={CLIP}").get_json()
    assert view["eligible"] is (want == "找不到")          # 缺图要到上传时才查，其余在列表里就拦住


def test_阅读页脚本只经本机服务_每次点按钮才发():
    js = (pathlib.Path(__file__).resolve().parent.parent / "apps" / "read" / "static" / "public-share.js").read_text("utf-8")
    assert "/api/public-share" in js and "confirm(" in js
    assert js.count("'POST'") == 2 and "setInterval" not in js and "setTimeout" not in js
    assert "看到" in js and "昵称" in js


def test_同步一轮手里的旧状态不覆盖用户刚公开的记录(link, client):
    _setup(link)
    cfg = public_share.pl.config()
    stale = public_share.pl.load_state(cfg)                # 一轮开始时读的状态
    key = _view(client)["items"][0]["key"]
    _call(client, "POST", "/api/public-share/notes", {"path": DOC, "key": key, "action": "publish"})
    public_share.pl._keep_answers(stale, cfg)              # 一轮结束前并入用户在中途做的
    assert key in stale["shared"]
