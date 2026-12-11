"""备注的网页接口（apps/read/server.py：/read/api/remark、/read/api/remark/source）和列表、文档信息上的显示。"""
import json
import os
import urllib.parse

import pytest

from core import remarks
from tests.test_reader import _client

CLIP = "剪藏/20261109_clip.md"
EP = "Show/notes/20260110 第一期.md"


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path))
    monkeypatch.setenv("SPARK_SETTINGS", str(tmp_path / "settings" / "settings.json"))
    sp = tmp_path / "Spark"
    (sp / "剪藏").mkdir(parents=True)
    (sp / CLIP).write_text(
        '---\ntitle: "T"\nsource: "S"\nurl: "https://e.com/a"\nclipped: 2026-11-09\n---\n\n# T\n\n- 来源：S\n\n## 正文\n\n字\n',
        encoding="utf-8")
    show = sp / "Show"
    (show / "notes").mkdir(parents=True)
    (sp / EP).write_text('---\n节目: "[[Show]]"\n---\n\n# 第一期\n\n> 一句话\n', encoding="utf-8")
    (show / ".manifest.json").write_text(json.dumps({"content_type": "series", "entries": {
        "e1": {"rank": 1, "ok": True, "entry": {"id": "e1", "title": "第一期", "publish_date": "20260110"},
               "note_relative_path": "notes/20260110 第一期.md"}}}, ensure_ascii=False), encoding="utf-8")
    os.makedirs(sp / "保险箱")
    (sp / "保险箱" / "x.md").write_text("---\ntitle: x\n---\n\n# x\n", encoding="utf-8")
    return tmp_path


def _q(path):
    return urllib.parse.quote(path, safe="/?=&")


def _get(c, url, **params):
    return c.get(url, query_string=params)


def _post(c, url, **body):
    return c.post(url, json=body)


def test_读剪藏备注_空串和file(vault):
    r = _get(_client(), "/read/api/remark", path=CLIP)
    assert r.status_code == 200
    assert r.get_json() == {"note": "", "store": "file", "target": {"kind": "file", "path": CLIP}, "editable": True}


def test_写剪藏备注_两处都写_再读到(vault):
    c = _client()
    r = _post(c, "/read/api/remark", path=CLIP, note="我的", base_note="")
    assert r.status_code == 200 and r.get_json() == {"ok": True, "note": "我的"}
    text = (vault / "Spark" / CLIP).read_text(encoding="utf-8")
    assert 'note: "我的"' in text and "- 备注：我的" in text
    assert _get(c, "/read/api/remark", path=CLIP).get_json()["note"] == "我的"


def test_写单集备注_走旁路文件(vault):
    c = _client()
    assert _get(c, "/read/api/remark", path=EP).get_json()["store"] == "side"
    r = _post(c, "/read/api/remark", path=EP, note="单集", base_note="")
    assert r.status_code == 200
    assert json.load(open(vault / "Spark" / ".remarks.json", encoding="utf-8"))["items"]["e1"]["note"] == "单集"


def test_基于旧值的写入409_带cur和说明(vault):
    c = _client()
    _post(c, "/read/api/remark", path=CLIP, note="电脑的", base_note="")
    r = _post(c, "/read/api/remark", path=CLIP, note="别的", base_note="")
    assert r.status_code == 409
    assert r.get_json() == {"error": "这篇的备注在别处改过了，刷新后再写", "cur": "电脑的"}


def test_相同值再写_ok带same(vault):
    c = _client()
    _post(c, "/read/api/remark", path=CLIP, note="x", base_note="")
    r = _post(c, "/read/api/remark", path=CLIP, note="x", base_note="x")
    assert r.get_json()["ok"] is True and r.get_json().get("same") is True


def test_超长备注400(vault):
    r = _post(_client(), "/read/api/remark", path=CLIP, note="字" * 2001, base_note="")
    assert r.status_code == 400 and "2000" in r.get_json()["error"]


def test_保险箱路径读404_写被拒(vault):
    c = _client()
    assert _get(c, "/read/api/remark", path="保险箱/x.md").status_code == 404
    r = _post(c, "/read/api/remark", path="保险箱/x.md", note="x", base_note="")
    assert r.status_code == 404
    assert "备注" not in (vault / "Spark" / "保险箱" / "x.md").read_text(encoding="utf-8")


def test_跑出Spark和点开头的_找不到(vault):
    c = _client()
    for bad in ("../x.md", ".remarks.json", "Show/.manifest.json"):
        assert _get(c, "/read/api/remark", path=bad).status_code == 404


def test_不支持的位置400(vault):
    (vault / "Spark" / "Show" / "散文档.md").write_text("# 散\n", encoding="utf-8")
    assert _get(_client(), "/read/api/remark", path="Show/散文档.md").status_code == 400


def test_note类型不对400(vault):
    r = _client().post("/read/api/remark", json={"path": CLIP, "note": 1, "base_note": ""})
    assert r.status_code == 400


def test_来源备注_读写清除(vault):
    c = _client()
    assert _get(c, "/read/api/remark/source", rel="Show").get_json() == {
        "note": "", "store": "side", "target": {"kind": "source", "rel": "Show"}, "editable": True}
    assert _post(c, "/read/api/remark/source", rel="Show", note="节目备注", base_note="").status_code == 200
    assert _get(c, "/read/api/remark/source", rel="Show").get_json()["note"] == "节目备注"
    assert _post(c, "/read/api/remark/source", rel="Show", note="", base_note="节目备注").status_code == 200
    assert _get(c, "/read/api/remark/source", rel="Show").get_json()["note"] == ""


def test_来源备注_不存在404_冲突409(vault):
    c = _client()
    assert _get(c, "/read/api/remark/source", rel="没有").status_code == 404
    _post(c, "/read/api/remark/source", rel="Show", note="a", base_note="")
    assert _post(c, "/read/api/remark/source", rel="Show", note="b", base_note="").status_code == 409


def test_items列表_有备注的单集带note_没有的不带(vault):
    c = _client()
    before = c.get("/read/api/items?show=Show").get_json()["items"]
    assert all("note" not in i for i in before)
    _post(c, "/read/api/remark", path=EP, note="n", base_note="")
    rows = c.get("/read/api/items?show=Show").get_json()["items"]
    assert any(i.get("note") is True for i in rows)


def test_items列表_剪藏有备注带note(vault):
    c = _client()
    _post(c, "/read/api/remark", path=CLIP, note="n", base_note="")
    rows = c.get("/read/api/items?place=clips").get_json()["items"]
    assert rows and rows[0]["note"] is True


def test_单集页文档信息里只出现一次备注(vault):
    c = _client()
    _post(c, "/read/api/remark", path=EP, note="独一份的话", base_note="")
    page = c.get(_q("/read/f/" + EP)).get_data(as_text=True)
    assert page.count("备注：") == 1 and "独一份的话" in page


def test_写备注发remark_edit(vault):
    from core import vault_events
    with vault_events.record() as rec:
        _post(_client(), "/read/api/remark", path=CLIP, note="n", base_note="")
    assert rec == [("remark_edit", "edit")]


def test_云端分享剪藏时备注被去掉(vault):
    from core import annotations
    remarks.set_any(CLIP, "只给自己看", "")
    text = (vault / "Spark" / CLIP).read_text(encoding="utf-8")
    shared = annotations.strip_notes(text)
    assert "只给自己看" not in shared and "- 备注：" not in shared


def test_写备注用base_note_旧值不对回409带cur(vault):
    c = _client()
    assert c.post("/read/api/remark", json={"path": CLIP, "note": "一句", "base_note": ""}).get_json()["note"] == "一句"
    r = c.post("/read/api/remark", json={"path": CLIP, "note": "二", "base_note": "别的"})
    assert r.status_code == 409 and r.get_json()["cur"] == "一句"
    r = c.post("/read/api/remark", json={"path": CLIP, "note": "二"})      # 不带 base_note 按空串算：有备注就冲突
    assert r.status_code == 409
    assert c.post("/read/api/remark", json={"path": CLIP, "note": "二", "base_note": "一句"}).status_code == 200


def test_写和删的接口拒绝外来的Origin(vault):
    c = _client()
    bad = {"Origin": "https://evil.example"}
    assert c.post("/read/api/remark", json={"path": CLIP, "note": "x", "base_note": ""}, headers=bad).status_code == 403
    assert c.post("/read/api/remark/source", json={"rel": "Show", "note": "x", "base_note": ""}, headers=bad).status_code == 403
    assert c.delete("/read/api/agent/cannot", headers=bad).status_code == 403
    assert c.delete("/read/api/agent/cannot/aaaaaaaaaaaa", headers=bad).status_code == 403
    assert remarks.get(CLIP)["note"] == ""
