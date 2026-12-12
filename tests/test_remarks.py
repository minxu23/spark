"""备注（core/remarks.py）：文件里两处一起写、旁路文件按条目 id 存、冲突规则、搬家后跟着走、迁移工具、保险箱、写盘不记账。
规格 docs/规格-备注与智能助手.md §3、§4；验收 A1–A3、D、E。"""
import hashlib
import json
import os
import time

import pytest

from core import catalog, clips, remarks, sync_apply, tag_chats, vault_events

CLIP = "剪藏/20261109_clip.md"
FEED_NEW = "信息/某订阅/20261109_new.md"
FEED_OLD = "信息/某订阅/20261108_old.md"
EP_FOLDER = "播客/某节目"
EP_NOTE = "notes/20261105 第一期.md"


def _clip_text(note=""):
    head = f'note: {json.dumps(note, ensure_ascii=False)}\n' if note else ""
    body = f"- 备注：{note}\n" if note else ""
    return (f'---\ntitle: "T"\nsource: "S"\nurl: "https://e.com/a"\nclipped: 2026-11-09\ntldr: "一句"\n{head}---\n\n'
            f"# T\n\n- 来源：S\n- 收录：2026年11月9日\n{body}\n## 摘要\n\n一句\n\n## 正文\n\n正文 - 备注：不是说明行\n")


OLD_FEED = ("# 旧文\n\n- 来源：某订阅\n- 原文链接：https://e.com/o\n\n## 小结\n\n**一句话**\n\n## 原文\n\n正文\n")


def _manifest(folder, entries):
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, ".manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"entries": entries}, f, ensure_ascii=False)


@pytest.fixture
def lib(tmp_path, monkeypatch):
    root = tmp_path / "vault"
    sp = root / "Spark"
    monkeypatch.setenv("SPARK_VAULT", str(root))
    monkeypatch.setenv("SPARK_SETTINGS", str(tmp_path / "settings" / "settings.json"))
    (sp / "剪藏").mkdir(parents=True)
    (sp / CLIP).write_text(_clip_text(), encoding="utf-8")
    feed = sp / "信息" / "某订阅"
    feed.mkdir(parents=True)
    (sp / FEED_NEW).write_text(_clip_text(), encoding="utf-8")
    (sp / FEED_OLD).write_text(OLD_FEED, encoding="utf-8")
    _manifest(str(feed), {"fe1": {"relative_path": "20261108_old.md", "ok": True,
                                  "entry": {"title": "旧文", "publish_date": "2026-11-08"}},
                          "fe2": {"relative_path": "20261109_new.md", "ok": True,
                                  "entry": {"title": "新文", "publish_date": "2026-11-09"}}})
    ep = sp / EP_FOLDER
    (ep / "notes").mkdir(parents=True)
    (ep / EP_NOTE).write_text("# 第一期\n\n正文\n", encoding="utf-8")
    _manifest(str(ep), {"ep1": {"ok": True, "note_relative_path": EP_NOTE,
                                "entry": {"title": "第一期", "publish_date": "2026-11-05"}}})
    return {"root": str(root), "sp": str(sp)}


def _read(lib, rel):
    with open(os.path.join(lib["sp"], *rel.split("/")), encoding="utf-8") as f:
        return f.read()


# ---------------------------------------------------------------- 归一化与上限

def test_换行变空格_去两头空白():
    assert remarks.norm("  甲\r\n乙\n\n丙  ") == "甲 乙 丙"


def test_空备注是空串():
    assert remarks.norm(None) == "" and remarks.norm("  \n ") == ""


def test_超过2000字是拒绝不是截断(lib):
    with pytest.raises(remarks.RemarkError) as e:
        remarks.set_any(CLIP, "字" * 2001, "")
    assert e.value.status == 400
    assert remarks.get(CLIP)["note"] == ""


def test_刚好2000字可以写(lib):
    remarks.set_any(CLIP, "字" * 2000, "")
    assert len(remarks.get(CLIP)["note"]) == 2000


# ---------------------------------------------------------------- 文件里：两处一起写

def test_剪藏写备注_文件头和正文两处都有(lib):
    got = remarks.set_any(CLIP, "我的备注", "")
    assert got["status"] == "applied"
    text = _read(lib, CLIP)
    assert 'note: "我的备注"' in text and "- 备注：我的备注\n" in text
    assert clips.frontmatter(text)["note"] == "我的备注"
    assert remarks.get(CLIP) == {"note": "我的备注", "store": "file",
                                 "target": {"kind": "file", "path": CLIP}, "editable": True}


def test_备注行在说明行末尾_第一个二级标题之前(lib):
    remarks.set_any(CLIP, "x", "")
    text = _read(lib, CLIP)
    assert text.index("- 备注：x") < text.index("## 摘要")
    assert text.index("- 收录：") < text.index("- 备注：x")


def test_正文里别处出现的备注两个字不当说明行(lib):
    assert remarks.get(CLIP)["note"] == ""
    assert remarks.file_note(_read(lib, CLIP))["body"] == ""


def test_改备注_两处一起换_清备注_两处一起去(lib):
    remarks.set_any(CLIP, "甲", "")
    remarks.set_any(CLIP, "乙", "甲")
    text = _read(lib, CLIP)
    assert text.count("乙") == 2 and "甲" not in text
    remarks.set_any(CLIP, "", "乙")
    assert _read(lib, CLIP) == _clip_text()


def test_头和正文不一致_以正文为准并给warning(lib):
    p = os.path.join(lib["sp"], CLIP)
    open(p, "w", encoding="utf-8").write(_clip_text("正文这个").replace('note: "正文这个"', 'note: "头那个"'))
    got = remarks.get(CLIP)
    assert got["note"] == "正文这个" and got["warning"] == "head_body_differ"
    remarks.set_any(CLIP, "统一", "正文这个")
    assert "warning" not in remarks.get(CLIP)


def test_只有头有备注也读得到(lib):
    p = os.path.join(lib["sp"], CLIP)
    open(p, "w", encoding="utf-8").write(_clip_text().replace("---\n\n# T", 'note: "仅头"\n---\n\n# T', 1))
    assert remarks.get(CLIP)["note"] == "仅头"


def test_写备注保留文件修改时间(lib):
    p = os.path.join(lib["sp"], CLIP)
    old = time.time() - 86400 * 30
    os.utime(p, (old, old))
    remarks.set_any(CLIP, "x", "")
    assert abs(os.stat(p).st_mtime - old) < 1


def test_写备注不记rewritten账也不写标签改写账(lib, tmp_path):
    from core import tag_organize
    remarks.set_any(CLIP, "x", "")
    jp = os.path.join(lib["root"], "Spark", "剪藏", ".renames.json")
    assert not os.path.exists(jp) or not json.load(open(jp, encoding="utf-8")).get("rewritten")
    assert not os.path.exists(tag_organize.rewrites_path())


def test_信息文章带文件头存在文件里(lib):
    assert remarks.locate(FEED_NEW) == ("file", FEED_NEW)
    remarks.set_any(FEED_NEW, "订阅里的备注", "")
    assert "- 备注：订阅里的备注" in _read(lib, FEED_NEW)


# ---------------------------------------------------------------- 旁路文件

def test_旧写法信息文章和单集走旁路文件_按条目id(lib):
    assert remarks.locate(FEED_OLD) == ("item", "信息/某订阅", "fe1")
    assert remarks.locate(f"{EP_FOLDER}/{EP_NOTE}") == ("item", EP_FOLDER, "ep1")
    remarks.set_any(f"{EP_FOLDER}/{EP_NOTE}", "单集备注", "")
    data = json.load(open(remarks.side_path(), encoding="utf-8"))
    assert data["version"] == 1
    assert data["items"]["ep1"]["note"] == "单集备注" and data["items"]["ep1"]["folder"] == EP_FOLDER
    assert _read(lib, f"{EP_FOLDER}/{EP_NOTE}") == "# 第一期\n\n正文\n"   # 单集文件不动


def test_读单集备注返回store_side和target(lib):
    remarks.set_any(f"{EP_FOLDER}/{EP_NOTE}", "n", "")
    assert remarks.get(f"{EP_FOLDER}/{EP_NOTE}") == {
        "note": "n", "store": "side", "target": {"kind": "item", "folder": EP_FOLDER, "id": "ep1"}, "editable": True}


def test_单集挪进notes_按日期改名_备注还在(lib):
    remarks.set_any(f"{EP_FOLDER}/{EP_NOTE}", "n", "")
    new = "notes/20261105 第一期（改名）.md"
    os.rename(os.path.join(lib["sp"], EP_FOLDER, EP_NOTE), os.path.join(lib["sp"], EP_FOLDER, new))
    m = json.load(open(os.path.join(lib["sp"], EP_FOLDER, ".manifest.json"), encoding="utf-8"))
    m["entries"]["ep1"]["note_relative_path"] = new
    json.dump(m, open(os.path.join(lib["sp"], EP_FOLDER, ".manifest.json"), "w", encoding="utf-8"), ensure_ascii=False)
    assert remarks.get(f"{EP_FOLDER}/{new}")["note"] == "n"


def test_节目文件夹改名后条目备注还在(lib):
    remarks.set_any(f"{EP_FOLDER}/{EP_NOTE}", "n", "")
    os.rename(os.path.join(lib["sp"], EP_FOLDER), os.path.join(lib["sp"], "播客", "新名字"))
    assert remarks.get_item("播客/新名字", "ep1") == "n"


def test_同一个id在别的还在的文件夹里_不是同一条(lib):
    remarks.set_any(f"{EP_FOLDER}/{EP_NOTE}", "n", "")
    other = os.path.join(lib["sp"], "播客", "另一个")
    _manifest(other, {"ep1": {"ok": True}})
    assert remarks.get_item("播客/另一个", "ep1") == ""
    assert remarks.get_item(EP_FOLDER, "ep1") == "n"


def test_父子文件夹算同一条(lib):
    remarks.set_item(EP_FOLDER, "ep1", "n", "")
    assert remarks.get_item(EP_FOLDER + "/专题", "ep1") == "n"


def test_散文档_报告_保险箱_点开头都不支持(lib):
    sp = lib["sp"]
    open(os.path.join(sp, EP_FOLDER, "散文档.md"), "w", encoding="utf-8").write("# 散\n")
    for bad in (f"{EP_FOLDER}/散文档.md", "保险箱/x.md", ".remarks.json", "报告/r.md", "剪藏/x.txt"):
        with pytest.raises(remarks.RemarkError):
            remarks.locate(bad)


def test_空备注删记录(lib):
    remarks.set_item(EP_FOLDER, "ep1", "n", "")
    remarks.set_item(EP_FOLDER, "ep1", "", "n")
    assert remarks.read_side()["items"] == {}


def test_坏的旁路文件读成空_写时挪开(lib):
    open(remarks.side_path(), "w").write("{坏")
    assert remarks.get_item(EP_FOLDER, "ep1") == ""
    remarks.set_item(EP_FOLDER, "ep1", "n", "")
    names = os.listdir(lib["sp"])
    assert any(n.startswith(".remarks.bad-") for n in names)
    assert remarks.get_item(EP_FOLDER, "ep1") == "n"


def test_更高版本的旁路文件读成空_拒绝写(lib):
    open(remarks.side_path(), "w").write(json.dumps({"version": 2, "items": {"ep1": {"folder": EP_FOLDER, "note": "x"}}}))
    assert remarks.get_item(EP_FOLDER, "ep1") == ""
    with pytest.raises(remarks.StoreFailed):
        remarks.set_item(EP_FOLDER, "ep1", "n", "")


# ---------------------------------------------------------------- 冲突

def test_base_note对不上_Conflict带当前值(lib):
    remarks.set_any(CLIP, "电脑写的", "")
    with pytest.raises(remarks.Conflict) as e:
        remarks.set_any(CLIP, "手机写的", "")
    assert e.value.cur == "电脑写的" and e.value.status == 409
    assert remarks.get(CLIP)["note"] == "电脑写的"


def test_已经是新值_same不写盘(lib):
    remarks.set_item(EP_FOLDER, "ep1", "x", "")
    at = os.stat(remarks.side_path()).st_mtime_ns
    assert remarks.set_item(EP_FOLDER, "ep1", "x", "别的")["status"] == "same"
    assert os.stat(remarks.side_path()).st_mtime_ns == at


def test_base_note归一化后再比(lib):
    remarks.set_item(EP_FOLDER, "ep1", "甲 乙", "")
    assert remarks.set_item(EP_FOLDER, "ep1", "丙", " 甲\n乙 ")["status"] == "applied"


def test_信息源备注_存取和清除(lib):
    got = remarks.write_source("播客/某节目", "这个节目", "", name="某节目")
    assert got["note"] == "这个节目"
    assert remarks.get_source("播客/某节目")["note"] == "这个节目"
    remarks.write_source("播客/某节目", "", "这个节目")
    assert remarks.get_source("播客/某节目")["note"] == ""


def test_信息源不存在_找不到(lib):
    with pytest.raises(remarks.NotFound):
        remarks.get_source("播客/没有的")
    with pytest.raises(remarks.NotFound):
        remarks.write_source("保险箱", "x", "")


def test_信息源路径对不上_全库唯一同名则找回(lib):
    remarks.write_source("播客/某节目", "n", "")
    os.rename(os.path.join(lib["sp"], "播客", "某节目"), os.path.join(lib["sp"], "播客", "改了名"))
    assert remarks.get_source("播客/某节目".replace("某节目", "改了名"))["note"] == ""   # 名字也变了：不猜


def test_信息源搬了位置_同名唯一_找回并改键(lib):
    remarks.write_source("播客/某节目", "n", "")
    os.makedirs(os.path.join(lib["sp"], "会议"))
    os.rename(os.path.join(lib["sp"], "播客", "某节目"), os.path.join(lib["sp"], "会议", "某节目"))
    assert remarks.get_source("会议/某节目")["note"] == "n"
    remarks.write_source("会议/某节目", "m", "n")
    assert list(remarks.read_side()["sources"]) == ["会议/某节目"]


# ---------------------------------------------------------------- 列表标记

def test_clip_item只在有备注时带has_note(lib):
    remarks.set_any(CLIP, "x", "")
    got = {c["name"]: c for c in clips.load_clips(lib["root"], "Spark/剪藏")}
    assert got["20261109_clip.md"]["has_note"] is True
    remarks.set_any(CLIP, "", "x")
    assert "has_note" not in {c["name"]: c for c in clips.load_clips(lib["root"], "Spark/剪藏")}["20261109_clip.md"]


def test_annotate_items_只给有备注的单集加note(lib):
    remarks.set_any(f"{EP_FOLDER}/{EP_NOTE}", "n", "")
    rows = [{"id": f"{EP_FOLDER}/{EP_NOTE}"}, {"id": "剪藏/20261109_clip.md"}]
    remarks.annotate_items(rows)
    assert rows[0]["note"] is True and "note" not in rows[1]


def test_旁路文件为空时不扫目录(lib, monkeypatch):
    monkeypatch.setattr(catalog, "scan", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该扫")))
    assert remarks.noted_paths() == set()


def test_list_sources有备注才带note键(lib):
    from core.services import sources
    remarks.write_source("播客/某节目", "n", "")
    rows = {r["rel"]: r for r in sources.list_sources(lib["root"])}
    assert rows["播客/某节目"]["note"] is True
    assert all("note" not in r for k, r in rows.items() if k != "播客/某节目")


# ---------------------------------------------------------------- 搬家、合并时跟着走

def test_移动条目记录_两边都有备注合成一句_目标在前(lib):
    remarks.set_item("播客/甲", "a1", "甲的", "") if False else None
    remarks.update_side(lambda d: d["items"].update({"a1": {"folder": "播客/甲", "note": "来源的", "at": 1},
                                                   "b1": {"folder": "播客/乙", "note": "目标的", "at": 2}}))
    n = remarks.move_item_records([("a1", "播客/甲", "b1", "播客/乙")])
    assert n == 1
    items = remarks.read_side()["items"]
    assert "a1" not in items and items["b1"]["note"].startswith("目标的") and "来源的" in items["b1"]["note"]
    assert items["b1"]["folder"] == "播客/乙"


def test_移动记录可以重跑_没有记录不建文件(lib):
    assert remarks.move_item_records([("zz", "a", "yy", "b")]) == 0
    assert remarks.move_source_records([("a", "b")]) == 0
    assert not os.path.exists(remarks.side_path())


def test_合并节目文件夹时备注跟着走(lib):
    from tools import merge_show_folders as msf
    remarks.update_side(lambda d: d["sources"].update({"播客/旧": {"note": "旧源", "name": "旧", "at": 1}}))
    plan = {"target": "播客/某节目", "sources": ["播客/旧"], "gone": [], "entries": [
        {"id": "ep1", "candidates": [{"folder": "播客/某节目", "id": "ep1"}, {"folder": "播客/旧", "id": "o9"}]}]}
    remarks.update_side(lambda d: d["items"].update({"o9": {"folder": "播客/旧", "note": "旧单集", "at": 1}}))
    msf._move_remarks(lib["root"], plan)
    data = remarks.read_side()
    assert data["items"]["ep1"]["note"] == "旧单集" and data["items"]["ep1"]["folder"] == "播客/某节目"
    assert data["sources"]["播客/某节目"]["note"] == "旧源" and "播客/旧" not in data["sources"]
    msf._move_remarks(lib["root"], plan)   # 重跑
    assert remarks.read_side()["items"]["ep1"]["note"] == "旧单集"


def test_旧写法信息文章转剪藏写法_备注搬进文件(lib):
    from tools import migrate_feed_articles as mfa
    remarks.set_any(FEED_OLD, "旧文备注", "")
    plan = mfa.build(lib["root"])
    new = plan.writes[f"Spark/{FEED_OLD}"][1]
    assert 'note: "旧文备注"' in new and "- 备注：旧文备注" in new
    mfa.apply(lib["root"], plan)
    assert remarks.read_side()["items"] == {}
    assert remarks.get(FEED_OLD)["note"] == "旧文备注" and remarks.get(FEED_OLD)["store"] == "file"


# ---------------------------------------------------------------- 保险箱

def test_保险箱路径不能写备注(lib):
    os.makedirs(os.path.join(lib["sp"], "保险箱"))
    open(os.path.join(lib["sp"], "保险箱", "x.md"), "w").write("---\ntitle: x\n---\n")
    with pytest.raises(remarks.RemarkError):
        remarks.set_any("保险箱/x.md", "n", "")


def test_保险箱放进取出_旧写法信息文章的备注随包走(lib, monkeypatch):
    from core import vault_safe
    monkeypatch.setattr(vault_safe, "TEST_KDF_ITERATIONS", 1000)
    remarks.set_any(FEED_OLD, "秘密备注", "")
    g = vault_safe._gather(lib["root"], f"Spark/{FEED_OLD}", os.path.join(lib["sp"], FEED_OLD))
    assert g["remark"] == {"id": "fe1", "folder": "信息/某订阅", "note": "秘密备注"}


def test_旧版本放回逻辑不认remark记录_不报错():
    import inspect
    src = inspect.getsource(__import__("core.vault_safe", fromlist=["x"]).check_item)
    assert "remark" not in src   # 包格式核对只看 format、version、files：未知记录被忽略


# ---------------------------------------------------------------- 同步：手机的旧版不被认作同一版

def test_Mac写备注后_手机基于旧版的保存不被认作同一版(lib):
    p = os.path.join(lib["sp"], CLIP)
    old = open(p, "rb").read()
    remarks.set_any(CLIP, "Mac备注", "")
    cur = open(p, "rb").read()
    rel = f"Spark/{CLIP}"
    task = {"bases": [hashlib.sha256(old).hexdigest()], "content": old.decode("utf-8") + "手机改的\n"}
    assert not sync_apply.same_version(lib["root"], rel, task, cur)
    assert not sync_apply.contained(lib["root"], rel, task, cur)
    assert "Mac备注" in cur.decode("utf-8")


# ---------------------------------------------------------------- 写盘

def test_vault_events_remark_edit_发一次edit(lib):
    with vault_events.record() as rec:
        remarks.set_any(CLIP, "x", "")
    assert rec == [("remark_edit", "edit")]
    with vault_events.record() as rec:
        remarks.set_any(CLIP, "x", "x")   # same：不写、不发
    assert rec == []


# ---------------------------------------------------------------- 条目 id 撞车（审核 B1）

@pytest.fixture
def two(lib):
    """两个文件夹里各有 id 为 x1 的一期。"""
    for name in ("甲", "乙"):
        d = os.path.join(lib["sp"], "播客", name)
        os.makedirs(os.path.join(d, "notes"))
        open(os.path.join(d, "notes", "一.md"), "w", encoding="utf-8").write("# 一\n")
        _manifest(d, {"x1": {"ok": True, "note_relative_path": "notes/一.md", "entry": {"title": "一", "publish_date": "2026-11-05"}}})
    return lib


def test_id撞车_写另一个文件夹的备注_回409_不冲掉(two):
    remarks.set_item("播客/甲", "x1", "甲的备注", "")
    with pytest.raises(remarks.RemarkError) as e:
        remarks.set_item("播客/乙", "x1", "乙的备注", "")
    assert e.value.status == 409 and "同编号" in str(e.value)
    assert remarks.get_item("播客/甲", "x1") == "甲的备注" and remarks.get_item("播客/乙", "x1") == ""


def test_id撞车_读各读各的(two):
    remarks.set_item("播客/甲", "x1", "甲的备注", "")
    assert remarks.get("播客/乙/notes/一.md")["note"] == ""
    assert remarks.get("播客/甲/notes/一.md")["note"] == "甲的备注"


def test_id撞车_移动记录只动自己文件夹的(two):
    remarks.update_side(lambda d: d["items"].update({"x1": {"folder": "播客/甲", "note": "甲的", "at": 1}}))
    assert remarks.move_item_records([("x1", "播客/乙", "y9", "播客/丙")]) == 0
    items = remarks.read_side()["items"]
    assert items["x1"]["note"] == "甲的" and "y9" not in items
    assert remarks.move_item_records([("x1", "播客/甲", "y9", "播客/丙")]) == 1
    assert "x1" not in remarks.read_side()["items"]


def test_id撞车_移动记录_新键属于别的文件夹时跳过(two):
    remarks.update_side(lambda d: d["items"].update({
        "x1": {"folder": "播客/乙", "note": "乙的", "at": 1},
        "y0": {"folder": "播客/甲", "note": "甲的", "at": 1}}))
    skipped = []
    assert remarks.move_item_records([("y0", "播客/甲", "x1", "播客/丙")], skipped=skipped) == 0
    items = remarks.read_side()["items"]
    assert items["x1"] == {"folder": "播客/乙", "note": "乙的", "at": 1}      # 乙那期的备注不动
    assert items["y0"]["note"] == "甲的"                                       # 甲的记录留在原处，下次还能处理
    assert skipped == [("y0", "播客/甲", "x1", "播客/丙")]


def test_id撞车_移动记录_新键属于目标文件夹时照常合并(two):
    remarks.update_side(lambda d: d["items"].update({
        "x1": {"folder": "播客/乙", "note": "乙的", "at": 1},
        "y0": {"folder": "播客/甲", "note": "甲的", "at": 1}}))
    skipped = []
    assert remarks.move_item_records([("y0", "播客/甲", "x1", "播客/乙")], skipped=skipped) == 1
    assert skipped == []
    assert remarks.read_side()["items"]["x1"]["note"] == "乙的（另一处：甲的）"


def test_id撞车_peek和take按文件夹(two):
    remarks.update_side(lambda d: d["items"].update({"x1": {"folder": "播客/甲", "note": "甲的", "at": 1}}))
    assert remarks.peek_item_note("x1", "", "播客/乙") == "" and remarks.take_item_note("x1", "", "播客/乙") == ""
    assert remarks.read_side()["items"]["x1"]["note"] == "甲的"
    assert remarks.peek_item_note("x1", "", "播客/甲") == "甲的"
    assert remarks.take_item_note("x1", "", "播客/甲") == "甲的" and remarks.read_side()["items"] == {}


def _other_feed(lib, note):
    d = os.path.join(lib["sp"], "信息", "另一订阅")
    os.makedirs(d)
    open(os.path.join(d, "20261108_old.md"), "w", encoding="utf-8").write(OLD_FEED)
    _manifest(d, {"fe1": {"relative_path": "20261108_old.md", "ok": True, "entry": {"title": "旧文", "publish_date": "2026-11-08"}}})
    remarks.update_side(lambda x: x["items"].update({"fe1": {"folder": "信息/另一订阅", "note": note, "at": 1}}))


def test_id撞车_迁移工具不把别人的备注搬进这篇(lib):
    from tools import migrate_feed_articles as mfa
    _other_feed(lib, "另一订阅的备注")
    plan = mfa.build(lib["root"])
    mfa.apply(lib["root"], plan)
    assert "另一订阅的备注" not in _read(lib, FEED_OLD)                      # 这篇没有备注，不拿别人的
    assert "另一订阅的备注" in _read(lib, "信息/另一订阅/20261108_old.md")   # 备注只进它自己的文件


def test_id撞车_保险箱不带走别人的备注(lib, monkeypatch):
    from core import vault_safe
    _other_feed(lib, "另一订阅的备注")
    g = vault_safe._gather(lib["root"], f"Spark/{FEED_OLD}", os.path.join(lib["sp"], FEED_OLD))
    assert g["remark"] is None


def test_手机交来的保险箱文件夹拒绝(lib):
    os.makedirs(os.path.join(lib["sp"], "保险箱", "x"))
    for f in ("保险箱/x", "../x", ".hid/x"):
        with pytest.raises(remarks.RemarkError):
            remarks.set_item(f, "e1", "n", "")


def test_无标题文件反复写备注_不堆叠旧行():
    t = "---\ntitle: x\n---\n\nbody\n"
    one = remarks.with_file_note(t, "one")
    two = remarks.with_file_note(one, "two")
    assert two.count("- 备注：") == 1 and "- 备注：two" in two and "one" not in two
    assert remarks.with_file_note(two, "") == t
    assert remarks.with_file_note(one, "") == t


def test_id撞车_合并工具的输出带上跳过的数量(two):
    from tools import merge_show_folders as msf
    remarks.update_side(lambda d: d["items"].update({
        "x1": {"folder": "播客/乙", "note": "乙的", "at": 1},
        "y0": {"folder": "播客/甲", "note": "甲的", "at": 1}}))
    plan = {"target": "播客/丙", "sources": [], "gone": [],
            "entries": [{"id": "x1", "candidates": [{"id": "y0", "folder": "播客/甲"}]}]}
    out = msf._move_remarks(two["root"], plan)
    assert out == {"remarks_moved": 0, "remarks_skipped": 1}
    assert remarks.read_side(two["root"])["items"]["x1"]["note"] == "乙的"
