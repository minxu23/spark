"""文件类操作：set_note、rename_source、edit_front、replace_text。验收 A8。共用校验用例表 tests/fixtures/agent_ops_cases.json（规格 §6.9）。"""
import json
import os

import pytest

from core import agent_ops, organize_remote, remarks, source_names, tag_organize
from core.agent_ops import files, writer
from core.services import sources

HERE = os.path.dirname(os.path.abspath(__file__))
CASES = json.load(open(os.path.join(HERE, "fixtures", "agent_ops_cases.json"), encoding="utf-8"))

BODY = """---
title: "标题"
source: "某来源"
url: "https://e.com/a"
published: 2026-10-01
published_at: "2026-10-01T08:00:00+08:00"
clipped: 2026-11-09
note: "备注里有苹果"
---

# 标题

- 来源：某来源
- 备注：备注里有苹果

## 正文

苹果很好吃。==苹果划线==在这。苹果[^note-1]这里。
![苹果图](a.png) 苹果
%% 苹果 注释 %%
```
苹果代码
```
Apple 和 apple。

## 读后感

读后感里的苹果

[^note-1]: 批注里的苹果
"""
PLAIN = BODY.replace("苹果", "梨")


def _clip(n="a", text=BODY):
    return f'---\ntitle: "T{n}"\nsource: "S"\nclipped: 2026-11-0{1 if n == "a" else 2}\n---\n\n# T{n}\n\n## 正文\n\n{text}\n'


@pytest.fixture(autouse=True)
def _own_jobs(monkeypatch):
    monkeypatch.setattr(organize_remote, "_JOBS", {})


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path / "v"))
    monkeypatch.setenv("SPARK_SETTINGS", str(tmp_path / "s" / "settings.json"))
    monkeypatch.setenv("SPARK_HOME", str(tmp_path / "home"))
    sp = tmp_path / "v" / "Spark"
    (sp / "剪藏").mkdir(parents=True)
    (sp / "剪藏" / "20261109_a.md").write_text(BODY, encoding="utf-8")
    (sp / "剪藏" / "20261110_b.md").write_text(BODY.replace('title: "标题"', 'title: "第二篇"').replace("# 标题", "# 第二篇"),
                                              encoding="utf-8")
    d = sp / "播客" / "某节目"
    (d / "notes").mkdir(parents=True)
    (d / ".manifest.json").write_text(json.dumps({"content_type": "series", "entries": {
        "e1": {"rank": 1, "ok": True, "entry": {"id": "e1", "title": "一", "publish_date": "20260110"},
               "note_relative_path": "notes/20260110 一.md"}}}, ensure_ascii=False), encoding="utf-8")
    (d / "notes" / "20260110 一.md").write_text("# 一\n苹果\n", encoding="utf-8")
    (sp / "保险箱").mkdir()
    (sp / "保险箱" / "x.md").write_text("---\ntitle: x\n---\n\n苹果\n", encoding="utf-8")
    return str(tmp_path / "v")


def _read(root, rel):
    return open(os.path.join(root, "Spark", rel), encoding="utf-8").read()


def _plan(**kw):
    return tag_organize.validate_plan(kw)


def _pv(plan, root):
    return tag_organize.preview(plan, tag_organize._library(root))


def _go(plan, root, now=100.0, paths=None, expect=None):
    return tag_organize.apply_instruction(plan, paths or [], root, now, expect=expect)


A, B = "剪藏/20261109_a.md", "剪藏/20261110_b.md"
W = {"folder": "剪藏", "title_contains": "标题"}


# ---------------------------------------------------------------- 共用用例表

def test_用例表格式():
    assert len(CASES) >= 40
    for c in CASES:
        assert set(c) >= {"op", "plan", "ok", "error_contains"} and isinstance(c["ok"], bool)
    assert {c["op"] for c in CASES} >= {"set_note", "rename_source", "edit_front", "replace_text", "clear_icon"}


@pytest.mark.parametrize("case", CASES, ids=[f"{i}-{c['op']}" for i, c in enumerate(CASES)])
def test_共用用例表_校验结果一致(case, lib):
    plan = dict(case["plan"], action=case["op"])
    os.makedirs(os.path.join(lib, "Spark", "会议", "某会", "notes"), exist_ok=True)
    if case["ok"]:
        got = tag_organize.validate_plan(plan)
        assert got["action"] == case["op"]
    else:
        with pytest.raises(tag_organize.OrganizeError) as e:
            tag_organize.validate_plan(plan)
        assert case["error_contains"] in str(e.value)


# ---------------------------------------------------------------- set_note

def test_set_note_文章_预览不写_执行写_撤销还原(lib):
    plan = _plan(action="set_note", target={"kind": "path", "path": A}, note="新备注")
    pv = _pv(plan, lib)
    assert pv["old"] == "备注里有苹果" and pv["new"] == "新备注" and remarks.get(A)["note"] == "备注里有苹果"
    got = _go(plan, lib)
    assert got["changed"] == [A] and remarks.get(A)["note"] == "新备注"
    assert "- 备注：新备注" in _read(lib, A)
    out = tag_organize.undo_op(got["op"], lib)
    assert out["restored"] == [A] and remarks.get(A)["note"] == "备注里有苹果"


def test_set_note_来源_单集(lib):
    plan = _plan(action="set_note", target={"kind": "source", "path": "播客/某节目"}, note="节目备注")
    got = _go(plan, lib)
    assert remarks.get_source("播客/某节目")["note"] == "节目备注"
    tag_organize.undo_op(got["op"], lib)
    assert remarks.get_source("播客/某节目")["note"] == ""
    ep = _plan(action="set_note", target={"kind": "path", "path": "播客/某节目/notes/20260110 一.md"}, note="单集备注")
    _go(ep, lib)
    assert remarks.get("播客/某节目/notes/20260110 一.md")["note"] == "单集备注"


def test_set_note_撤销时备注又被改过_跳过说明(lib):
    plan = _plan(action="set_note", target={"kind": "path", "path": A}, note="新")
    got = _go(plan, lib)
    remarks.set_any(A, "别人改的", "新")
    out = tag_organize.undo_op(got["op"], lib)
    assert out["restored"] == [] and "又改过" in out["skipped"][0]["reason"]
    assert remarks.get(A)["note"] == "别人改的"


def test_set_note_base_note不对_拒绝(lib):
    plan = _plan(action="set_note", target={"kind": "path", "path": A}, note="新", base_note="不是现在的")
    with pytest.raises(tag_organize.OrganizeError, match="别处改过"):
        _go(plan, lib)


def test_set_note_没变化_不记操作(lib):
    plan = _plan(action="set_note", target={"kind": "path", "path": A}, note="备注里有苹果")
    got = _go(plan, lib)
    assert got["op"] == "" and got["changed"] == []


def test_set_note_保险箱和越界拒绝(lib):
    for p in ("保险箱/x.md", "../x.md", "剪藏/没有.md"):
        with pytest.raises(tag_organize.OrganizeError):
            _plan(action="set_note", target={"kind": "path", "path": p}, note="x")


def test_set_note_和备注接口同一函数_读到一样(lib):
    _go(_plan(action="set_note", target={"kind": "path", "path": A}, note="共用"), lib)
    from tests.test_reader import _client
    assert _client().get("/read/api/remark", query_string={"path": A}).get_json()["note"] == "共用"


# ---------------------------------------------------------------- rename_source

def test_rename_source_显示名变_文件夹不变(lib):
    plan = _plan(action="rename_source", rel="播客/某节目", name="新名字")
    assert _pv(plan, lib)["old"] == "某节目"
    got = _go(plan, lib)
    row = next(r for r in sources.list_sources() if r["rel"] == "播客/某节目")
    assert row["name"] == "新名字" and row["folder"] == "某节目" and os.path.isdir(os.path.join(lib, "Spark", "播客", "某节目"))
    out = tag_organize.undo_op(got["op"], lib)
    assert out["restored"] == ["播客/某节目"]
    assert next(r for r in sources.list_sources() if r["rel"] == "播客/某节目")["name"] == "某节目"


def test_rename_source_撤销时又改过_跳过(lib):
    got = _go(_plan(action="rename_source", rel="播客/某节目", name="甲"), lib)
    source_names.set_name("播客/某节目", "乙")
    out = tag_organize.undo_op(got["op"], lib)
    assert out["restored"] == [] and out["skipped"]


def test_rename_source_改回文件夹名就是清除(lib):
    _go(_plan(action="rename_source", rel="播客/某节目", name="甲"), lib)
    _go(_plan(action="rename_source", rel="播客/某节目", name="某节目"), lib)
    assert source_names.load() == {}


def test_rename_source_名称不合格拒绝(lib):
    for name in ("", "  ", "a/b", "换\n行", "字" * 61, 5):
        with pytest.raises(tag_organize.OrganizeError):
            _plan(action="rename_source", rel="播客/某节目", name=name)
    with pytest.raises(tag_organize.OrganizeError, match="找不到这个来源"):
        _plan(action="rename_source", rel="播客/没有", name="x")


def test_rename_不改候选字母(lib):
    from core.agent_ops import icons
    before = icons.candidates("播客/某节目")
    _go(_plan(action="rename_source", rel="播客/某节目", name="Zed"), lib)
    assert [c["png"] for c in icons.candidates("播客/某节目")] == [c["png"] for c in before]


# ---------------------------------------------------------------- move_articles 不做

def test_注册表没有move_articles(lib):
    assert "move_articles" not in agent_ops.names()
    with pytest.raises(tag_organize.OrganizeError, match="不认识的动作"):
        tag_organize.validate_plan({"action": "move_articles"})


# ---------------------------------------------------------------- edit_front

def test_edit_front_title_头和标题行一起改_撤销(lib):
    plan = _plan(action="edit_front", where=W, key="title", value="新标题")
    pv = _pv(plan, lib)
    assert [i["path"] for i in pv["items"]] == [A] and pv["items"][0]["sha"] and "diff" in pv["items"][0]
    assert _read(lib, A).count('title: "标题"') == 1          # 预览没写
    got = _go(plan, lib)
    text = _read(lib, A)
    assert 'title: "新标题"' in text and "\n# 新标题\n" in text and got["changed"] == [A]
    out = tag_organize.undo_op(got["op"], lib)
    assert out["restored"] == [A] and _read(lib, A) == BODY


def test_edit_front_title和retitled是同一个函数(lib):
    assert files.retitled(BODY, "x") == _read_server_retitled(BODY, "x")


def _read_server_retitled(text, title):
    from apps.read import server
    return server._retitled(text, title)


@pytest.mark.parametrize("key,value", [("source", "新来源"), ("author", "某作者"), ("tldr", "一句话"), ("lang", "zh")])
def test_edit_front_其他键(lib, key, value):
    got = _go(_plan(action="edit_front", where=W, key=key, value=value), lib)
    assert f'{key}: "{value}"' in _read(lib, A)
    tag_organize.undo_op(got["op"], lib)
    assert _read(lib, A) == BODY


def test_edit_front_source同步正文来源行(lib):
    _go(_plan(action="edit_front", where=W, key="source", value="新来源"), lib)
    assert "\n- 来源：新来源\n" in _read(lib, A)


def test_edit_front_published_日期删published_at_带时刻两个一起写(lib):
    got = _go(_plan(action="edit_front", where=W, key="published", value="2026-09-01"), lib)
    t = _read(lib, A)
    assert "published: 2026-09-01\n" in t and "published_at" not in t
    tag_organize.undo_op(got["op"], lib)
    _go(_plan(action="edit_front", where=W, key="published", value="2026-09-02T10:30:00+08:00"), lib, now=101.0)
    t = _read(lib, A)
    assert "published: 2026-09-02\n" in t and 'published_at: "2026-09-02T10:30:00+08:00"' in t
    assert clips_fm(t)["published"] == "2026-09-02"


def test_edit_front_published_接近午夜_两个字段同一天(lib):
    _go(_plan(action="edit_front", where=W, key="published", value="2026-09-02T01:00:00+08:00"), lib)
    t = _read(lib, A)
    fm = clips_fm(t)
    assert "published: 2026-09-02\n" in t and fm["published_at"].startswith("2026-09-02T01:00:00+08:00")
    _go(_plan(action="edit_front", where=W, key="published", value="2026-09-02T23:30:00-05:00"), lib, now=101.0)
    t = _read(lib, A)
    assert "published: 2026-09-02\n" in t and 'published_at: "2026-09-02T23:30:00-05:00"' in t


def clips_fm(t):
    from core import clips
    return clips.frontmatter(t)


def test_edit_front_日期认不出拒绝(lib):
    with pytest.raises(tag_organize.OrganizeError, match="认不出"):
        _plan(action="edit_front", where=W, key="published", value="下周三")


@pytest.mark.parametrize("key", ["url", "clipped", "clipped_at", "tags", "later", "starred", "pinned", "paid", "stub", "note"])
def test_edit_front_不可改的键(lib, key):
    with pytest.raises(tag_organize.OrganizeError, match="不能改"):
        _plan(action="edit_front", where=W, key=key, value="x")


def test_edit_front_范围_单集演讲拒绝_索引和保险箱不选(lib):
    for t in ("episode", "talk"):
        with pytest.raises(tag_organize.OrganizeError, match="单集和演讲"):
            _plan(action="edit_front", where={"types": [t]}, key="title", value="x")
    pv = _pv(_plan(action="edit_front", where={"title_contains": "标题"}, key="lang", value="zh"), lib)
    assert all(not i["path"].startswith(("保险箱", "播客")) for i in pv["items"])


def test_edit_front_超50篇拒绝(lib):
    d = os.path.join(lib, "Spark", "剪藏")
    for i in range(51):
        open(os.path.join(d, f"20260101_z{i:02d}.md"), "w", encoding="utf-8").write(_clip(str(i)).replace("Ti", "Tz"))
    with pytest.raises(tag_organize.OrganizeError, match="超过 50 篇"):
        _pv(_plan(action="edit_front", where={"folder": "剪藏"}, key="lang", value="zh"), lib)


def test_edit_front_撤销时文件又改过_跳过说明(lib):
    got = _go(_plan(action="edit_front", where=W, key="title", value="新标题"), lib)
    open(os.path.join(lib, "Spark", A), "a", encoding="utf-8").write("\n追加\n")
    out = tag_organize.undo_op(got["op"], lib)
    assert out["restored"] == [] and "又改过" in out["skipped"][0]["reason"]


def test_edit_front_预览后文件被改_对不上sha的跳过(lib):
    plan = _plan(action="edit_front", where={"folder": "剪藏"}, key="lang", value="zh")
    pv = _pv(plan, lib)
    shas = {i["path"]: i["sha"] for i in pv["items"]}
    open(os.path.join(lib, "Spark", A), "a", encoding="utf-8").write("\n追加\n")
    got = _go(plan, lib, expect=shas)
    assert got["changed"] == [B] and got["skipped"][0]["path"] == A and "预览之后" in got["skipped"][0]["reason"]
    assert 'lang:' not in _read(lib, A)


def test_edit_front_paths限定(lib):
    plan = _plan(action="edit_front", where={"folder": "剪藏"}, key="lang", value="zh")
    got = _go(plan, lib, paths=[B])
    assert got["changed"] == [B]


def test_edit_front_不记账_保留修改时间(lib):
    p = os.path.join(lib, "Spark", A)
    os.utime(p, (1000, 1000))
    _go(_plan(action="edit_front", where=W, key="lang", value="zh"), lib)
    assert int(os.stat(p).st_mtime) == 1000
    assert not os.path.exists(tag_organize.rewrites_path())
    rn = os.path.join(lib, "Spark", "剪藏", ".renames.json")
    assert not os.path.exists(rn) or "rewritten" not in open(rn, encoding="utf-8").read()


# ---------------------------------------------------------------- replace_text

def _rep(find="苹果", replace="梨", **kw):
    return _plan(action="replace_text", where=W, find=find, replace=replace, **kw)


def test_replace_只改普通正文行(lib):
    got = _go(_rep(), lib)
    t = _read(lib, A)
    assert got["changed"] == [A]
    assert "梨很好吃。" in t and "这里。" in t
    # 不动的七类
    for keep in ('note: "备注里有苹果"', "- 备注：备注里有苹果", "![苹果图](a.png) 苹果", "==苹果划线==", "[^note-1]: 批注里的苹果",
                 "读后感里的苹果", "%% 苹果 注释 %%", "苹果代码"):
        assert keep in t, keep
    assert "苹果[^note-1]" not in t and "梨[^note-1]" in t     # 批注号本身不动，旁边的字照改


def test_replace_每类保护一个用例(lib):
    cases = {
        "文件头": ('note: "备注里有苹果"', 1),
        "备注行": ("- 备注：备注里有苹果", 1),
        "图片行": ("![苹果图](a.png) 苹果", 1),
        "划线": ("==苹果划线==", 1),
        "批注定义": ("[^note-1]: 批注里的苹果", 1),
        "读后感": ("读后感里的苹果", 1),
        "注释": ("%% 苹果 注释 %%", 1),
        "代码块": ("```\n苹果代码\n```", 1),
    }
    _go(_rep(), lib)
    t = _read(lib, A)
    for name, (frag, n) in cases.items():
        assert t.count(frag) == n, name


def test_replace_大小写_默认不分_可以分(lib):
    _go(_plan(action="replace_text", where=W, find="apple", replace="pear"), lib)
    assert "pear 和 pear" in _read(lib, A)
    _go(_plan(action="replace_text", where={"folder": "剪藏", "title_contains": "第二篇"}, find="apple", replace="pear",
              case_sensitive=True), lib)
    t = _read(lib, B)
    assert "Apple 和 pear" in t


def test_replace_预览不写_每篇最多5处_另有N处(lib):
    many = "\n".join("苹果" for _ in range(8))
    open(os.path.join(lib, "Spark", A), "w", encoding="utf-8").write(_clip("a", many))
    before = _read(lib, A)
    pv = _pv(_plan(action="replace_text", where={"title_contains": "Ta"}, find="苹果", replace="梨"), lib)
    it = pv["items"][0]
    assert it["count"] == 8 and len(it["hits"]) == 5 and it["more"] == "另有 3 处" and pv["total_hits"] == 8
    assert it["hits"][0]["before"] and it["hits"][0]["after"] and _read(lib, A) == before


def test_replace_上下文前后各30字(lib):
    long = "甲" * 50 + "苹果" + "乙" * 50
    open(os.path.join(lib, "Spark", A), "w", encoding="utf-8").write(_clip("a", long))
    h = _pv(_plan(action="replace_text", where={"title_contains": "Ta"}, find="苹果", replace="梨"), lib)["items"][0]["hits"][0]
    assert h["before"] == "甲" * 30 + "苹果" + "乙" * 30 and h["after"] == "甲" * 30 + "梨" + "乙" * 30


def test_replace_find和replace不许含换行_find不空不超200(lib):
    for kw in ({"find": "a\nb"}, {"replace": "a\nb"}, {"find": ""}, {"find": "字" * 201}, {"replace": "字" * 201}, {"find": "x\r"}):
        with pytest.raises(tag_organize.OrganizeError):
            _rep(**kw)


def test_replace_替换文本里的结构符号拒绝(lib):
    for r in ("==x==", "[^note-9]", "%%", "```"):
        with pytest.raises(tag_organize.OrganizeError, match="不能含"):
            _rep(replace=r)


def test_replace_带三横线_不破坏文件头(lib):
    _go(_rep(replace="a---b"), lib)
    t = _read(lib, A)
    assert "a---b" in t and clips_fm(t)["title"] == "标题" and t.startswith("---\n")


def test_replace_替换会让一行变成小节标题_这一行不改(lib):
    open(os.path.join(lib, "Spark", A), "w", encoding="utf-8").write(_clip("a", "苹果\n正文苹果"))
    _go(_plan(action="replace_text", where={"title_contains": "Ta"}, find="苹果", replace="---"), lib)
    lines = _read(lib, A).split("\n")
    assert "苹果" in lines                       # 整行就是「苹果」，换成 --- 会变成分隔线：这一行不改
    assert "正文---" in lines                    # 不会变成分隔线的照改
    assert lines.count("---") == 2


def test_replace_撤销还原_记录不含全文(lib):
    got = _go(_rep(), lib)
    rec = tag_organize.get_op(got["op"])
    assert "data" in rec and BODY not in json.dumps(rec, ensure_ascii=False)
    f = rec["data"]["files"][0]
    assert set(f) == {"path", "before_sha", "after_sha", "ops"} and f["before_sha"] == writer.sha(BODY)
    out = tag_organize.undo_op(got["op"], lib)
    assert out["restored"] == [A] and _read(lib, A) == BODY


def test_replace_撤销时文件又改过_跳过(lib):
    got = _go(_rep(), lib)
    open(os.path.join(lib, "Spark", A), "a", encoding="utf-8").write("\n改\n")
    out = tag_organize.undo_op(got["op"], lib)
    assert out["restored"] == [] and "又改过" in out["skipped"][0]["reason"]


def test_replace_超500处拒绝(lib):
    big = "\n".join("苹果 " * 5 for _ in range(110))
    open(os.path.join(lib, "Spark", A), "w", encoding="utf-8").write(_clip("a", big))
    with pytest.raises(tag_organize.OrganizeError, match="超过 500 处"):
        _pv(_plan(action="replace_text", where={"title_contains": "Ta"}, find="苹果", replace="梨"), lib)


def test_replace_记录超512KB_预览阶段拒绝(lib, monkeypatch):
    from core.agent_ops import base
    monkeypatch.setattr(base, "UNDO_MAX_BYTES", 100)
    with pytest.raises(tag_organize.OrganizeError, match="改动太大"):
        _pv(_rep(), lib)


def test_replace_单集和演讲拒绝(lib):
    with pytest.raises(tag_organize.OrganizeError, match="单集和演讲"):
        _rep() if False else _plan(action="replace_text", where={"types": ["episode"]}, find="a", replace="b")


def test_replace_保险箱和单集文件不动(lib):
    _go(_plan(action="replace_text", where={"title_contains": "x"}, find="苹果", replace="梨"), lib)
    assert "苹果" in _read(lib, "保险箱/x.md") and "苹果" in _read(lib, "播客/某节目/notes/20260110 一.md")


def test_所有文件操作_路径越出Spark被拒(lib):
    bad = {"kind": "path", "path": "../v/Spark/剪藏/20261109_a.md"}
    with pytest.raises(tag_organize.OrganizeError):
        _plan(action="set_note", target=bad, note="x")
    assert writer.safe_path(lib, "../x.md") is None


def test_手机agent_op走通_撤销走agent表(lib):
    from core import agent_remote
    got = agent_remote.run_plan("ab" * 6, {"action": "edit_front", "where": W, "key": "lang", "value": "zh"})
    assert got["status"] == "applied" and 'lang: "zh"' in _read(lib, A)
    assert organize_remote.run_undo("ab" * 6)["status"] == "undone" and _read(lib, A) == BODY


def test_对话摘要里新操作不报错(lib):
    plan = {"id": "p1", "status": "pending",
            "instruction": _plan(action="rename_source", rel="播客/某节目", name="新")}
    s = tag_organize._plan_summary(plan, tag_organize._library(lib))
    assert "显示名" in s
    plan2 = {"id": "p2", "status": "pending", "instruction": _rep()}
    assert "替换文字" in tag_organize._plan_summary(plan2, tag_organize._library(lib))


def test_手机agent_op带shas_对不上的跳过(lib):
    from core import agent_remote
    plan = {"action": "replace_text", "where": W, "find": "苹果", "replace": "梨"}
    shas = {A: "0" * 64}
    got = agent_remote.run_plan("cd" * 6, plan, shas=shas)
    assert got["changed"] == 0 and got["skipped"] == 1 and "苹果很好吃" in _read(lib, A)
    with pytest.raises(agent_remote.PlanError):
        agent_remote.run_plan("ce" * 6, plan, shas=["x"])


# ---------------------------------------------------------------- 信息文章

FEED = "信息/某订阅/20261105_f.md"


def _feed(lib, name="20261105_f.md", text=None):
    d = os.path.join(lib, "Spark", "信息", "某订阅")
    os.makedirs(d, exist_ok=True)
    open(os.path.join(d, name), "w", encoding="utf-8").write(
        text or '---\ntitle: "信息甲"\nsource: "某订阅"\nurl: "https://e.com/f"\nclipped: 2026-11-05\n---\n\n# 信息甲\n\n## 正文\n\n苹果信息。\n')


def test_信息文章_新写法能改_标题顺手跟上处理记录(lib):
    _feed(lib)
    w = {"title_contains": "信息甲"}
    pv = _pv(_plan(action="replace_text", where=w, find="苹果", replace="梨"), lib)
    assert [i["path"] for i in pv["items"]] == [FEED]
    _go(_plan(action="replace_text", where=w, find="苹果", replace="梨"), lib)
    assert "梨信息。" in _read(lib, FEED)
    got = _go(_plan(action="edit_front", where=w, key="title", value="信息乙"), lib, now=101.0)
    assert got["changed"] == [FEED] and 'title: "信息乙"' in _read(lib, FEED)
    assert tag_organize.undo_op(got["op"], lib)["restored"] == [FEED]


def test_信息文章_旧写法没有文件头_跳过(lib):
    _feed(lib, "20261106_old.md", "# 旧文章甲\n\n苹果旧文。\n")
    pv = _pv(_plan(action="replace_text", where={"folder": "信息/某订阅"}, find="苹果", replace="梨"), lib)
    assert pv["items"] == [] and "没有文件头" in json.dumps(pv["skipped"], ensure_ascii=False)
    assert "苹果旧文" in _read(lib, "信息/某订阅/20261106_old.md")


# ---------------------------------------------------------------- 接口

def test_接口_apply带shas_对不上跳过_不是字典400(lib, monkeypatch):
    from tests.test_reader import _client
    cli = _client()
    answer = json.dumps({"reply": "好", "plans": [{"action": "replace_text", "where": W, "find": "苹果", "replace": "梨"}]},
                        ensure_ascii=False)
    monkeypatch.setattr(tag_organize, "default_ask", lambda: (lambda p, **k: answer))
    r = cli.post("/read/api/tags/organize/chat", json={"text": "换"})
    assert r.status_code == 200, r.get_json()
    chat = r.get_json()
    plan = chat["messages"][-1]["plans"][0]
    path = plan["preview"]["items"][0]["path"]
    body = {"chat_id": chat["id"], "plan_id": plan["id"], "paths": [path]}
    bad = cli.post("/read/api/tags/organize/apply", json=dict(body, shas=["x"]))
    assert bad.status_code == 400
    got = cli.post("/read/api/tags/organize/apply", json=dict(body, shas={path: "0" * 64}))
    assert got.status_code == 200, got.get_json()
    assert got.get_json()["result"]["skipped"][0]["path"] == path
    assert "苹果很好吃" in _read(lib, A)
    ok = cli.post("/read/api/tags/organize/apply", json=dict(body, shas={path: plan["preview"]["items"][0]["sha"]}))
    assert ok.get_json()["result"]["changed"] == [path] and "梨很好吃" in _read(lib, A)


# ---------------------------------------------------------------- 审核 I1、I2、小问题

def test_I1_带shas_预览里没有的篇不改(lib):
    from core import agent_remote
    plan = {"action": "replace_text", "where": {"folder": "剪藏"}, "find": "苹果", "replace": "梨"}
    pv = _pv(_plan(**plan), lib)
    shas = {i["path"]: i["sha"] for i in pv["items"] if i["path"] == A}    # 手机只预览过 A，B 是后来命中的
    got = agent_remote.run_plan("f1" * 6, plan, shas=shas)
    assert got["changed"] == 1 and "梨很好吃" in _read(lib, A) and "苹果很好吃" in _read(lib, B)


def test_I1_没带shas_返回里有警告(lib):
    from core import agent_remote
    got = agent_remote.run_plan("f2" * 6, {"action": "edit_front", "where": W, "key": "lang", "value": "zh"})
    assert got["status"] == "applied" and "没带预览的 sha" in got["warning"]


def test_I2_set_note_用生成计划时读到的备注_别处改过不覆盖(lib, monkeypatch):
    answer = json.dumps({"reply": "好", "plans": [{"action": "set_note", "target": {"kind": "path", "path": A}, "note": "助手写的"}]},
                        ensure_ascii=False)
    chat = tag_organize.chat("写备注", root=lib, ask=lambda p, **k: answer, now=10.0)
    plan = chat["messages"][-1]["plans"][0]
    assert plan["preview"]["instruction"]["base_note"] == "备注里有苹果" and plan["preview"]["stale"] is False
    remarks.set_any(A, "用户后来改的", "备注里有苹果")       # 预览之后别处改了
    assert tag_organize.preview(plan["preview"]["instruction"], tag_organize._library(lib))["stale"] is True
    with pytest.raises(tag_organize.OrganizeError, match="别处改过"):
        tag_organize.apply_plan(chat["id"], plan["id"], [], lib, 11.0)
    assert remarks.get(A)["note"] == "用户后来改的"


def test_小_has_note_路径取不到不报错(tmp_path, monkeypatch):
    from core.agent_ops import tools
    monkeypatch.setattr(writer, "safe_path", lambda root, rel: None)
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path / "v"))
    os.makedirs(tmp_path / "v" / "Spark" / "剪藏")
    (tmp_path / "v" / "Spark" / "剪藏" / "20261109_a.md").write_text(BODY, encoding="utf-8")
    assert "共" in tools.run("list_articles", {"where": {"folder": "剪藏"}}, {"root": str(tmp_path / "v")})["text"]


def test_小_rename_NFD写法也按NFC存(lib):
    import unicodedata
    plan = _plan(action="rename_source", rel=unicodedata.normalize("NFD", "播客/某节目"), name="甲")
    assert plan["rel"] == "播客/某节目"
    got = _go(plan, lib)
    assert source_names.load() == {"播客/某节目": "甲"} and got["changed"] == ["播客/某节目"]
