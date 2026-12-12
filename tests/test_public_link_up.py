"""M8 个人版连接：上行（划线人数）和另外三样的封装（docs/云端规格/v0.8-个人版连接.md 第四节第 4 条）。端到端：真的云端 Flask app。"""
from __future__ import annotations

import json

import pytest

from cloud import db
from cloud.accounts import nicknames
from core import public_link
from core.public_client import ApiError
from tests.public_link_support import DOMAIN, EMAIL_A, fast_hash, link, world  # noqa: F401

DOC = "Spark/信息/订阅一/20261105_文章一.md"
BODY = ("# 文章一\n\n这是第一段，里面有一句话值得划线。\n\n"
        "第二段说的是别的事情，也很长，足够用来测试。\n\n"
        "重复的一句。中间隔着别的话。重复的一句。\n")
MARKED = BODY.replace("里面有一句话值得划线", "==里面有一句话值得划线==")


def _setup(link, text=BODY):
    pub = pathlib_of(link)
    pub.write_text(text, "utf-8")
    link.follow("t1")
    link.connect()
    assert link.sync()["ok"]


def pathlib_of(link):
    import pathlib
    return pathlib.Path(link.world["lib"].vault_root) / DOC


def _cloud_rows(link, kind="highlight"):
    conn = db.open_db(str(link.world["data"]))
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM public_notes WHERE account_id = ? AND kind = ?", (link.world["a"]["id"], kind))]
    finally:
        conn.close()


def _mark_local(link, text):
    link.local(DOC).write_text(text, "utf-8")


def test_有划线_传一次_云端有了(link):
    _setup(link)
    _mark_local(link, MARKED)
    res = link.sync()
    assert res["ok"] and res["summary"]["uploaded"] == 1
    rows = _cloud_rows(link)
    assert [r["quote"] for r in rows] == ["里面有一句话值得划线"]
    body = json.loads(link.puts()[0][3])
    assert body["path"] == DOC and body["highlights"][0]["quote"] == "里面有一句话值得划线"


def test_没变化不重复传(link):
    _setup(link)
    _mark_local(link, MARKED)
    link.sync()
    link.log.clear()
    res = link.sync()
    assert res["ok"] and link.puts() == []


def test_划线变了才再传(link):
    _setup(link)
    _mark_local(link, MARKED)
    link.sync()
    _mark_local(link, MARKED.replace("第二段说的是别的事情", "==第二段说的是别的事情=="))
    link.log.clear()
    link.sync()
    assert len(link.puts()) == 1
    assert len(_cloud_rows(link)) == 2


def test_云端正文变了_指纹变了会再传(link):
    _setup(link)
    _mark_local(link, MARKED)
    link.sync()
    # 云端正文改了：本地被另存云端新版，本地正文不变；先不传（刚另存的护栏），之后云端又改一次才再试
    pub = pathlib_of(link)
    pub.write_text(BODY + "\n新增一段。\n", "utf-8")
    link.log.clear()
    link.sync()
    assert link.puts() == []


def test_重复句靠前文定位_before对得上(link):
    _setup(link)
    second = BODY.rsplit("重复的一句", 1)
    marked = second[0] + "==重复的一句==" + second[1]
    _mark_local(link, marked)
    res = link.sync()
    assert res["ok"] and res["summary"]["uploaded"] == 1
    rows = _cloud_rows(link)
    assert len(rows) == 1
    body = json.loads(link.puts()[0][3])
    assert body["highlights"][0]["before"].endswith("重复的一句中间隔着别的话")
    # 服务器定位到的是第二处（骨架下标比第一处靠后）
    assert rows[0]["start"] > rows[0]["quote"].__len__() + 40


def test_带批注号的划线_前文不带note3(link):
    _setup(link)
    marked = (MARKED.replace("==里面有一句话值得划线==", "==里面有一句话值得划线==[^note-3]")
              .replace("重复的一句。中间隔着别的话。重复的一句。", "重复的一句。中间隔着别的话。==重复的一句==[^note-4]。")
              + "\n[^note-3]: 批注甲\n[^note-4]: 批注乙\n")
    _mark_local(link, marked)
    res = link.sync()
    assert res["ok"]
    assert len(_cloud_rows(link)) == 2                                  # 重复句也定位上了
    for item in json.loads(link.puts()[0][3])["highlights"]:
        assert "note" not in item["before"] or "note" in item["quote"]


def test_全部_skipped_不再重复传同一份(link):
    _setup(link)
    _mark_local(link, BODY.replace("里面有一句话值得划线", "==云端正文里根本没有这句话=="))
    res = link.sync()
    assert res["ok"] and res["summary"]["uploaded"] == 1
    assert len(link.puts()) == 1
    st = link.state()["hl"][DOC]
    assert st["blocked"] is True and st["blocked_fp"] and st["fp"] == ""
    link.log.clear()
    link.sync()
    link.sync()
    assert link.puts() == []                                            # 同一份不再传
    # 划线变了：再传
    _mark_local(link, MARKED)
    link.sync()
    assert len(link.puts()) == 1 and len(_cloud_rows(link)) == 1


def test_全部skipped护栏_云端文章变了_另存新版先不传(link, monkeypatch):
    _setup(link)
    _mark_local(link, BODY.replace("这是第一段", "==云端没有的话=="))
    link.sync()
    assert link.state()["hl"][DOC]["blocked"] is True
    link.log.clear()
    link.sync()
    assert link.puts() == []
    # 云端新增了这句话：云端 sha 变了 → 指纹变了 → 再试一次
    pub = pathlib_of(link)
    pub.write_text(BODY.replace("这是第一段", "云端没有的话。这是第一段"), "utf-8")
    link.sync()
    assert link.puts() == []                                            # 本地有划线的文章会另存新版，护栏先不传
    assert link.state()["files"][DOC]["newer"] is True


def test_空列表照常传_用户把划线全删了(link):
    _setup(link)
    _mark_local(link, MARKED)
    link.sync()
    assert len(_cloud_rows(link)) == 1
    _mark_local(link, BODY)                                             # 划线全删了
    link.log.clear()
    res = link.sync()
    assert res["ok"]
    puts = link.puts()
    assert len(puts) == 1 and json.loads(puts[0][3])["highlights"] == []
    assert _cloud_rows(link) == []
    link.log.clear()
    link.sync()
    assert link.puts() == []                                            # 空的也只传一次


def test_从来没传过也没划线_不发请求(link):
    _setup(link)
    link.log.clear()
    link.sync()
    assert link.puts() == [] and link.requests_to("/public-notes") == []


def test_刚另存云端新版_划线先不传(link):
    _setup(link)
    _mark_local(link, MARKED)
    link.sync()                                                         # 先传一次
    pub = pathlib_of(link)
    pub.write_text("# 文章一\n\n完全改写的新正文，原来的话都没了。\n", "utf-8")
    link.log.clear()
    res = link.sync()
    assert res["summary"]["newer"] == 1
    assert link.puts() == []                                            # 护栏：本地划线和云端新正文对不上，不传
    assert len(_cloud_rows(link)) == 1                                  # 云端原有的划线没被抹掉
    link.log.clear()
    link.sync()
    assert link.puts() == []
    # 用户改了划线：重新评估，照常传
    _mark_local(link, MARKED.replace("这是第一段", "==这是第一段=="))
    link.sync()
    assert len(link.puts()) == 1


def test_开关关了不上传_并调一次social(link):
    _setup(link)
    _mark_local(link, MARKED)
    out = public_link.set_counting(False)
    assert out["count_highlights"] is False
    link.log.clear()
    res = link.sync()
    assert res["ok"] and link.puts() == []
    social = link.puts("/api/v1/account/social")
    assert len(social) == 1 and json.loads(social[0][3]) == {"count_highlights": False}
    assert link.c.json("GET", "/api/v1/account/social", link.world["ta"]) == {"count_highlights": False}
    link.log.clear()
    link.sync()
    assert link.puts("/api/v1/account/social") == []                    # 只调一次
    # 开回去：social true，划线补传
    public_link.set_counting(True)
    link.sync()
    assert json.loads(link.puts("/api/v1/account/social")[0][3]) == {"count_highlights": True}
    assert len(link.puts()) == 1


def test_默认开_局部保存别的设置不会把它关掉(link):
    from core import settings
    assert settings.get("public_server.count_highlights") is True
    settings.save({"sync": {"auto": "after_task"}})
    assert settings.get("public_server.count_highlights") is True
    settings.save({"public_server": {"count_highlights": False}})
    settings.save({"sync": {"auto": ""}})
    assert settings.get("public_server.count_highlights") is False


def test_上传间隔_逐篇不一起发(link, monkeypatch):
    _setup(link)
    pauses = []
    monkeypatch.setattr(public_link, "SLEEP", lambda s: pauses.append(s))
    _mark_local(link, MARKED)
    link.sync()
    assert public_link.PAUSE_BETWEEN_UPLOADS in pauses


def test_服务器限速429_停止本轮上传_不记指纹(link, monkeypatch):
    _setup(link)
    _mark_local(link, MARKED)
    client = public_link._client_for(public_link.config())

    def limited(path, items):
        raise ApiError(429, "rate_limited", "请稍后再试", 5.0)
    monkeypatch.setattr(client, "put_highlights", limited)
    res = link.sync()
    assert not res["ok"] and res["code"] == "rate_limited"
    assert DOC not in link.state()["hl"]


# ---------------------------------------------------------------- 另外三样的封装：只测请求形状，不做界面

def _client(link):
    link.connect()
    return public_link._client_for(public_link.config())


def test_封装_订阅建议(link):
    c = _client(link)
    out = c.suggest("podcast", "https://example.org/feed.xml", "某节目", "很好听")
    assert out["id"] and out["status"]
    with pytest.raises(ApiError) as e:
        c.suggest("podcast", "https://example.org/feed.xml", "某节目", "重复")
    assert e.value.status == 409 and e.value.code == "duplicate"
    with pytest.raises(ApiError) as e:
        c.suggest("podcast", "https://user:pw@example.org/feed.xml", "x")
    assert e.value.status == 400


def test_封装_公开批注和读后感(link):
    _setup(link)
    conn = db.open_db(str(link.world["data"]))
    nicknames.change(conn, link.world["a"]["id"], "阿甲")
    conn.close()
    c = public_link._client_for(public_link.config())
    note = c.post_note(DOC, "note", quote="里面有一句话值得划线", before="这是第一段", text="我的批注")
    assert note["id"]
    out = c.set_note_visibility(note["id"], "public")
    assert out["visibility"] == "public"
    refl = c.post_note(DOC, "reflection", text="读后感一篇")
    assert refl["id"]
    with pytest.raises(ApiError) as e:
        c.post_note(DOC, "note", quote="文章里没有这句话", text="x")
    assert e.value.status == 400 or e.value.status == 404 or e.value.status == 409


def test_封装_广场剪藏三步(link):
    link.connect()
    conn = db.open_db(str(link.world["data"]))
    nicknames.change(conn, link.world["a"]["id"], "阿甲")
    conn.close()
    c = public_link._client_for(public_link.config())
    md = "---\ntitle: 一篇剪藏\nurl: https://example.org/post/1\n---\n\n# 一篇剪藏\n\n正文正文正文。\n"
    out = c.clip_create(md, "推荐语", [])
    assert out["id"] and "need" in out
    pub = c.clip_publish(out["id"])
    assert pub["path"].startswith("Spark/")
