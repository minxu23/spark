"""手机端助手的新操作（docs/规格-备注与智能助手.md §6.4、§6.8、§6.9、§10 I3；验收标准 C3、E 章）。

- AgentOps.swift 用 swiftc 单独编出来跑：
  1. 校验读电脑那份共用用例表 tests/fixtures/agent_ops_cases.json，结果要跟电脑一致；Swift 函数缺失判失败，不跳过；
  2. set_icon 电脑那份表里没有用例，这里自己加；
  3. replace_text、edit_front 的本机预览跟电脑 core/agent_ops/files.py 跑同样的文章，结果要一样；
  4. 指纹。（执行、勾选、撤销在 tests/test_agent_file_ops_ios.py）
- AgentCannot.swift：做不到的事记在手机本地（规格 §6.7），格式、去重、上限同电脑 core/agent_cannot.py。
- 文本检查：提示词、图标候选只在能连上电脑时取、只有三种交给电脑、被拒的卡片字样、设置页入口。
不联网，不碰笔记库。
"""

import hashlib
import json
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from swift_probe import build, needs_swiftc, swift_src  # noqa: E402

CASES = os.path.join(ROOT, "tests", "fixtures", "agent_ops_cases.json")
SOURCES = ["Spark/AgentOps.swift", "Spark/AgentCannot.swift", "Spark/OrganizeRules.swift", "Spark/RemarkOps.swift",
           "Spark/RemarkIndex.swift", "Shared/DocTime.swift"]

MAIN = r'''
import Foundation

let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]

if let cases = input["validate"] as? [[String: Any]] {
    let sources = (input["sources"] as? [String]).map { Set($0) }
    let paths = (input["paths"] as? [String]).map { Set($0) }
    out["validate"] = cases.map { c -> [String: Any] in
        var plan = c["plan"] as! [String: Any]
        plan["action"] = c["op"] as! String
        do {
            let r = try AgentOps.validate(plan, known: AgentOps.Known(sources: sources, paths: paths), draft: c["draft"] as? Bool ?? false)
            return ["ok": true, "plan": r]
        } catch let e as OrganizeRules.Failure { return ["ok": false, "error": e.message] }
        catch { return ["ok": false, "error": "\(error)"] }
    }
}
if let cases = input["replace"] as? [[String: Any]] {
    out["replace"] = cases.map { c -> [String: Any] in
        let (new, hits) = AgentOps.replaceInText(c["text"] as! String, find: c["find"] as! String, replace: c["replace"] as! String,
                                                 caseSensitive: c["cs"] as! Bool)
        return ["new": new, "hits": hits.map { ["line": $0.line, "before": $0.before, "after": $0.after] }]
    }
}
if let cases = input["front"] as? [[String: Any]] {
    out["front"] = cases.map { c -> Any in
        AgentOps.editFrontText(c["text"] as! String, key: c["key"] as! String, value: c["value"] as! String) ?? NSNull()
    }
}
if let texts = input["sha"] as? [String] { out["sha"] = texts.map { AgentOps.sha($0) } }
if let p = input["preview"] as? [String: Any] {
    let files = (p["files"] as! [[String: Any]]).map { (path: $0["path"] as! String, title: $0["title"] as! String, text: $0["text"] as? String) }
    let pv = AgentOps.preview(p["plan"] as! [String: Any], files: files)
    out["preview"] = [
        "matched": pv.matched, "total": pv.totalHits, "over": pv.over ?? NSNull(),
        "changes": pv.changes.map { c -> [String: Any] in
            ["path": c.path, "sha": c.sha, "count": c.count, "more": c.more, "hits": c.hits.count,
             "diff": c.diff.map { [$0.before, $0.after] }]
        },
        "skipped": pv.skipped.map { [$0.path, $0.reason] },
    ]
}
if let cases = input["lineDiff"] as? [[String]] {
    out["lineDiff"] = cases.map { c in AgentOps.lineDiff(c[0], c[1]).map { [$0.before, $0.after] } }
}
if let c = input["cannot"] as? [String: Any] {
    var items = AgentCannot.parse(Data((c["start"] as! String).utf8))
    for r in c["records"] as! [[Any]] {
        items = AgentCannot.record(items, ask: r[0] as! String, why: r[1] as! String, alt: r[2] as! String, now: (r[3] as! NSNumber).doubleValue)
    }
    let data = AgentCannot.encode(items)
    out["cannot"] = ["items": items.map { ["ask": $0.ask, "why": $0.why, "alt": $0.alt, "count": $0.count, "at": $0.at, "id": $0.id] },
                     "json": String(decoding: data, as: UTF8.self)]
    out["remove"] = AgentCannot.remove(items, id: items.first?.id ?? "").count
}
if let rs = input["refusal"] as? [String] {
    out["refusal"] = rs.map { r -> Any in
        guard let x = AgentCannot.refusal(reply: r) else { return NSNull() }
        return [x.why, x.alt]
    }
}
let data = try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys])
print(String(decoding: data, as: UTF8.self))
'''

KNOWN_SOURCES = ["播客/某节目", "信息/a16z"]
KNOWN_PATHS = ["剪藏/20261109_a.md"]


def _probe():
    return build("agentops", SOURCES, MAIN)


def _load_cases():
    with open(CASES, encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------- 共用用例表

def test_Swift函数在_缺了就失败不跳过():
    # 新功能不能悄悄不测（规格 §6.9）：文件和函数都必须在
    src = swift_src("Spark/AgentOps.swift")
    for sig in ("static func validate(", "static func replaceInText(", "static func editFrontText(", "static func preview("):
        assert sig in src, f"AgentOps.swift 里没有 {sig}"
    assert "enum AgentOps" in src
    assert len(_load_cases()) >= 60


@needs_swiftc
def test_共用用例表_手机校验跟电脑一致():
    cases = _load_cases()
    got = _probe().run({"validate": cases, "sources": KNOWN_SOURCES, "paths": KNOWN_PATHS})["validate"]
    assert len(got) == len(cases)
    bad = []
    for c, g in zip(cases, got):
        if g["ok"] != c["ok"]:
            bad.append((c["op"], c["plan"], "应该" + ("通过" if c["ok"] else "拒绝"), g.get("error", "")))
        elif not c["ok"] and c["error_contains"] and c["error_contains"] not in g["error"]:
            bad.append((c["op"], c["plan"], c["error_contains"], g["error"]))
    assert not bad, "\n".join(str(b)[:300] for b in bad)


@needs_swiftc
def test_共用用例表_不查本地数据时纯参数用例也一致():
    # 来源和文章清单不给（nil）：只剩跟本地数据无关的用例，仍然不能出入
    cases = [c for c in _load_cases() if "找不到" not in c["error_contains"] and c["plan"].get("rel") != "../x"
             and c["plan"].get("rel") != "播客/没有这个"]
    got = _probe().run({"validate": cases})["validate"]
    for c, g in zip(cases, got):
        tgt = c["plan"].get("target")
        if c["op"] == "set_note" and isinstance(tgt, dict) and tgt.get("path") == "保险箱/x.md":
            assert not g["ok"]
            continue
        assert g["ok"] == c["ok"], (c, g)


@needs_swiftc
def test_校验返回规范化的指令():
    cases = [
        {"op": "replace_text", "plan": {"where": {"folder": "剪藏"}, "find": "苹果", "replace": "梨"}},
        {"op": "set_note", "plan": {"target": {"kind": "path", "path": "剪藏/20261109_a.md"}, "note": " 两行\n  内容 "}},
        {"op": "rename_source", "plan": {"rel": "播客/某节目", "name": "  新名 "}},
        {"op": "edit_front", "plan": {"where": {"folder": "剪藏/"}, "key": "title", "value": " 新 "}},
    ]
    got = _probe().run({"validate": cases})["validate"]
    assert got[0]["plan"] == {"action": "replace_text", "find": "苹果", "replace": "梨", "case_sensitive": False,
                              "where": {"folder": "剪藏"}}
    assert got[1]["plan"]["note"] == "两行 内容"
    assert got[2]["plan"]["name"] == "新名"
    assert got[3]["plan"]["where"] == {"folder": "剪藏"} and got[3]["plan"]["value"] == "新"


@needs_swiftc
def test_多余字段拒绝并带字段名():
    cases = [{"op": "rename_source", "plan": {"rel": "播客/某节目", "name": "x", "extra": 1}},
             {"op": "replace_text", "plan": {"where": {"folder": "剪藏"}, "find": "a", "replace": "b", "foo": 1, "bar": 2}}]
    got = _probe().run({"validate": cases, "sources": KNOWN_SOURCES})["validate"]
    assert not got[0]["ok"] and "extra" in got[0]["error"]
    assert not got[1]["ok"] and "bar" in got[1]["error"] and "foo" in got[1]["error"]


@needs_swiftc
def test_不认识的动作和旧六项不走这里():
    cases = [{"op": "delete_article", "plan": {}}, {"op": "move_articles", "plan": {}}, {"op": "fold", "plan": {"name": "x"}}]
    for g in _probe().run({"validate": cases})["validate"]:
        assert not g["ok"] and "不认识的动作" in g["error"]


# ---------------------------------------------------------------- set_icon（电脑的用例表里没有，这里加）

@needs_swiftc
def test_set_icon_校验():
    cases = [
        {"op": "set_icon", "plan": {"rel": "播客/某节目", "candidate": "c2"}, "ok": True, "err": ""},
        {"op": "set_icon", "plan": {"rel": "播客/某节目", "candidate": "c4"}, "ok": False, "err": "candidate 要是"},
        {"op": "set_icon", "plan": {"rel": "播客/没有这个", "candidate": "c1"}, "ok": False, "err": "找不到这个来源"},
        {"op": "set_icon", "plan": {"rel": "播客/某节目"}, "ok": False, "err": "candidate 要是"},
        {"op": "set_icon", "plan": {"rel": "播客/某节目", "candidate": "c1", "color": "red"}, "ok": False, "err": "color"},
        {"op": "set_icon", "plan": {"rel": "播客/某节目", "candidate": 1}, "ok": False, "err": "candidate 要是"},
        {"op": "clear_icon", "plan": {"rel": "播客/某节目", "candidate": "c1"}, "ok": False, "err": "candidate"},
    ]
    got = _probe().run({"validate": cases, "sources": KNOWN_SOURCES})["validate"]
    for c, g in zip(cases, got):
        assert g["ok"] == c["ok"], (c, g)
        if not c["ok"]:
            assert c["err"] in g["error"], (c, g)


@needs_swiftc
def test_set_icon_草稿_没选候选也能出候选卡():
    # 模型没说选哪个：手机先显示三张候选，用户点一张才出完整的指令（规格 §6.4）
    draft = {"op": "set_icon", "plan": {"rel": "播客/某节目"}, "draft": True}
    bad = {"op": "set_icon", "plan": {"rel": "播客/没有这个"}, "draft": True}
    wrong = {"op": "set_icon", "plan": {"rel": "播客/某节目", "candidate": "x"}, "draft": True}
    a, b, c = _probe().run({"validate": [draft, bad, wrong], "sources": KNOWN_SOURCES})["validate"]
    assert a["ok"] and a["plan"] == {"action": "set_icon", "rel": "播客/某节目"}
    assert not b["ok"] and not c["ok"]


# ---------------------------------------------------------------- 本机预览跟电脑一样

TEXT = """---
title: "标题"
source: "某来源"
url: https://e.com/a
published: 2026-10-01
published_at: "2026-10-01T08:00:00+08:00"
clipped: 2026-11-09
tags: [a]
note: 备注里有苹果
---

# 标题

- 来源：某来源
- 备注：备注里有苹果

苹果很好吃。==苹果划线==在这。苹果[^note-1]这里。
## 小节
Apple pie 和 APPLE 都在。
![苹果图](x.png)
%% 苹果注释 %%
```
苹果代码
```
苹果
## 读后感
读后感里的苹果

[^note-1]: 批注里的苹果
"""


def _py_replace(text, find, repl, cs):
    from core.agent_ops import files
    new, hits = files.replace_in_text(text, find, repl, cs)
    return new, [{"line": h["line"], "before": h["before"], "after": h["after"]} for h in hits]


@needs_swiftc
def test_replace_text_预览跟电脑逐处一样():
    cases = [
        {"text": TEXT, "find": "苹果", "replace": "梨", "cs": False},
        {"text": TEXT, "find": "apple", "replace": "pear", "cs": False},
        {"text": TEXT, "find": "apple", "replace": "pear", "cs": True},
        {"text": TEXT, "find": "Apple", "replace": "", "cs": True},
        {"text": TEXT, "find": "苹果", "replace": "# 梨", "cs": False},         # 会让整行变成标题：这一行不改
        {"text": TEXT, "find": "标题", "replace": "题目", "cs": False},         # 文件头和标题行不动
        {"text": TEXT, "find": "划线", "replace": "x", "cs": False},            # 在 == == 里面
        {"text": "没有文件头\n\n苹果 苹果苹果\n", "find": "苹果", "replace": "梨", "cs": False},
        {"text": TEXT.replace("苹果很好吃", "😀苹果很好吃😀" * 12), "find": "苹果", "replace": "梨", "cs": False},
    ]
    got = _probe().run({"replace": cases})["replace"]
    for c, g in zip(cases, got):
        new, hits = _py_replace(c["text"], c["find"], c["replace"], c["cs"])
        assert g["new"] == new, c["find"]
        assert g["hits"] == hits, c["find"]
    # 备注行、含图片的行、注释、代码块、读后感、批注定义：都没动
    first = got[0]["new"]
    assert "备注：备注里有苹果" in first and "![苹果图]" in first and "%% 苹果注释 %%" in first
    assert "读后感里的苹果" in first and "[^note-1]: 批注里的苹果" in first and "==苹果划线==" in first


def _py_front(text, key, value):
    from core.agent_ops import files
    return files._edit_front_text(text, key, value)


@needs_swiftc
def test_edit_front_预览跟电脑一样():
    cases = [{"text": TEXT, "key": k, "value": v} for k, v in [
        ("title", "新标题"), ("source", "新来源"), ("author", "某作者"), ("tldr", "一句话"), ("lang", "zh"),
        ("published", "2026-09-01"), ("published", "2026-09-01T10:00:00+08:00"), ("published", "2026-09-01T10:00:00-07:00"),
        ("title", 'a"b/c')]]
    got = _probe().run({"front": cases})["front"]
    for c, g in zip(cases, got):
        assert g == _py_front(c["text"], c["key"], c["value"]), (c["key"], c["value"])
    # 没有文件头：改不了，返回空
    assert _probe().run({"front": [{"text": "# 标题\n\n正文", "key": "author", "value": "x"}]})["front"] == [None]


@needs_swiftc
def test_指纹是全文UTF8字节的sha256():
    texts = ["", "abc", TEXT, "换行\r\n混着\n写"]
    got = _probe().run({"sha": texts})["sha"]
    assert got == [hashlib.sha256(t.encode("utf-8")).hexdigest() for t in texts]


@needs_swiftc
def test_预览_每篇最多5处_总数_跳过_勾选():
    many = "---\ntitle: t\n---\n\n# t\n\n" + "\n".join(f"苹果{i}" for i in range(8)) + "\n"
    files = [{"path": "剪藏/a.md", "title": "A", "text": TEXT},
             {"path": "剪藏/b.md", "title": "B", "text": many},
             {"path": "剪藏/c.md", "title": "C", "text": "# 没有文件头 苹果\n"},
             {"path": "剪藏/索引.md", "title": "I", "text": TEXT},
             {"path": "保险箱/d.md", "title": "D", "text": TEXT},
             {"path": "剪藏/e.md", "title": "E", "text": None},
             {"path": "剪藏/f.md", "title": "F", "text": TEXT.replace("苹果", "桃")}]
    plan = {"action": "replace_text", "find": "苹果", "replace": "梨", "case_sensitive": False, "where": {"folder": "剪藏"}}
    out = _probe().run({"preview": {"plan": plan, "files": files, "selected": ["剪藏/a.md"]}})
    pv = out["preview"]
    by = {c["path"]: c for c in pv["changes"]}
    assert set(by) == {"剪藏/a.md", "剪藏/b.md"}
    assert by["剪藏/b.md"]["count"] == 8 and by["剪藏/b.md"]["hits"] == 5 and by["剪藏/b.md"]["more"] == 3
    assert by["剪藏/a.md"]["sha"] == hashlib.sha256(TEXT.encode()).hexdigest()
    assert pv["total"] == 8 + by["剪藏/a.md"]["count"]
    reasons = dict(map(tuple, pv["skipped"]))
    assert reasons["剪藏/c.md"] == "旧写法，没有文件头" and reasons["剪藏/索引.md"] == "不是文章文件"
    assert reasons["保险箱/d.md"] == "不是文章文件" and reasons["剪藏/e.md"] == "读不出来"
    assert "shas" not in out         # 勾选在本地执行时核对（AgentFileOps.prepare），不再生成交给电脑的 sha 表


@needs_swiftc
def test_预览_超过50篇或500处要缩小范围():
    one = "---\ntitle: t\n---\n\n# t\n\n苹果\n"
    files = [{"path": f"剪藏/{i}.md", "title": str(i), "text": one} for i in range(51)]
    plan = {"action": "replace_text", "find": "苹果", "replace": "梨", "case_sensitive": False, "where": {"folder": "剪藏"}}
    pv = _probe().run({"preview": {"plan": plan, "files": files, "selected": []}})["preview"]
    assert pv["over"] and "超过 50 篇" in pv["over"]
    big = "---\ntitle: t\n---\n\n# t\n\n" + "\n".join("苹果" for _ in range(501)) + "\n"
    pv = _probe().run({"preview": {"plan": plan, "files": [{"path": "剪藏/a.md", "title": "a", "text": big}], "selected": []}})["preview"]
    assert pv["over"] and "超过 500 处" in pv["over"]


@needs_swiftc
def test_edit_front预览给改前改后的行():
    files = [{"path": "剪藏/a.md", "title": "A", "text": TEXT}]
    plan = {"action": "edit_front", "key": "title", "value": "新标题", "where": {"folder": "剪藏"}}
    pv = _probe().run({"preview": {"plan": plan, "files": files, "selected": []}})["preview"]
    diff = pv["changes"][0]["diff"]
    assert ['title: "标题"', 'title: "新标题"'] in diff and ["# 标题", "# 新标题"] in diff
    # 已经是这个值：不算要改
    plan["value"] = "标题"
    assert _probe().run({"preview": {"plan": plan, "files": files, "selected": []}})["preview"]["changes"] == []


@needs_swiftc
def test_行差异():
    got = _probe().run({"lineDiff": [["a\nb\nc", "a\nB\nc"], ["a\nb", "a\nb\nc"], ["a\nb\nc", "a\nc"], ["x", "x"]]})["lineDiff"]
    assert got[0] == [["b", "B"]] and got[1] == [["", "c"]] and got[2] == [["b", ""]] and got[3] == []


# ---------------------------------------------------------------- 做不到清单（手机本地）

@needs_swiftc
def test_做不到清单_同电脑的格式去重和上限():
    recs = [["把所有文章删掉", "现在没有删文章的操作。", "可以先折叠起来。", 100], ["  把所有 文章删掉  ", "", "", 200],
            ["x" * 400, "w" * 300, "a" * 300, 300]]
    out = _probe().run({"cannot": {"start": "", "records": recs}})
    items = out["cannot"]["items"]
    assert len(items) == 2
    first = next(i for i in items if i["ask"].startswith("把所有"))
    assert first["count"] == 2 and first["at"] == 200 and first["why"] == "现在没有删文章的操作。"
    long = next(i for i in items if i["ask"].startswith("x"))
    assert len(long["ask"]) == 300 and len(long["why"]) == 120 and len(long["alt"]) == 120
    data = json.loads(out["cannot"]["json"])
    assert data["version"] == 1 and set(data["items"][0]) == {"id", "at", "ask", "why", "alt", "count"}
    assert re.fullmatch(r"[0-9a-f]{12}", data["items"][0]["id"])


@needs_swiftc
def test_做不到清单_最多200条_坏文件读成空():
    recs = [[f"事情{i}", "", "", i] for i in range(205)]
    out = _probe().run({"cannot": {"start": "不是 JSON", "records": recs}})
    assert len(out["cannot"]["items"]) == 200
    asks = {i["ask"] for i in out["cannot"]["items"]}
    assert "事情0" not in asks and "事情204" in asks       # 淘汰最旧的
    assert out["remove"] == 199


@needs_swiftc
def test_拒绝话术_第二句缺什么_第三句替代办法():
    got = _probe().run({"refusal": [
        "这个我做不了。现在没有改文件夹名的操作。可以只改显示名。",
        "这个我做不了。现在没有搬文章的操作。暂时没有替代办法。",
        "这个我做不了。",
        "好，已经给出卡片。",
        "我想想。这个我做不了。",
    ]})["refusal"]
    assert got[0] == ["现在没有改文件夹名的操作。", "可以只改显示名。"]
    assert got[1] == ["现在没有搬文章的操作。", "暂时没有替代办法。"]
    assert got[2] == ["", ""]
    assert got[3] is None and got[4] is None


# ---------------------------------------------------------------- 文本检查（界面和队列）

def test_提示词_六种新操作_取数约束_拒绝三句():
    src = swift_src("Spark/AgentChat.swift")
    for a in AGENT_ACTIONS:
        assert f'"action": "{a}"' in src, a
    assert "这个我做不了。" in src and "暂时没有替代办法。" in src
    assert "不道歉" in src
    # 手机本机有七个取数工具（AgentTools，同电脑）；说明在 AgentTools.promptText，提示词里用 {tools} 带进去
    tools = swift_src("Spark/AgentTools.swift")
    assert "没有取数工具" not in src and "{tools}" in src and "AgentTools.promptText" in src
    for n in ("read_front", "read_section", "read_note"):
        assert n in tools[tools.index("promptText"):tools.index("struct Result")], n
    # 合并标签做了：提示词有 merge 和相近标签，不再写「还没做」；十二种指令
    assert "合并标签还没做" not in src and "到 Mac 上说" not in src
    assert '{"action": "merge", "src"' in src and "{similar}" in src and "指令有十二种（前六种整理列表" in src
    assert "不能用在播客单集和演讲上" in src
    assert "AgentCannotStore.shared" in src


AGENT_ACTIONS = ["set_note", "rename_source", "edit_front", "replace_text", "set_icon", "clear_icon"]


def test_只有三种交给电脑_走agent_op_体是op_id_plan():
    store = swift_src("Spark/OrganizeStore.swift")
    assert '"type": "agent_op"' in store and "func executeAgentOp(" in store
    body = store[store.index("func executeAgentOp("):]
    body = body[:body.index("/// 这件新操作电脑回的结果")]
    # 只收 rename_source、set_icon、clear_icon；改文章、写备注在手机本地执行，不排 agent_op
    assert "AgentOps.macNames.contains(action)" in body and '"shas"' not in body and "shasPassThrough" not in store
    ops = swift_src("Spark/AgentOps.swift")
    assert 'static let macNames = ["rename_source", "set_icon", "clear_icon"]' in ops
    assert 'static let localNames = ["set_note", "edit_front", "replace_text"]' in ops
    # 出门（连不上电脑）不入队选图标：图标走候选卡，没取到图就不能点执行
    cards = swift_src("Spark/AgentOpCards.swift")
    assert "/api/v1/agent/icons/candidates" in cards
    assert "现在连不上电脑" in cards and "回到家连上电脑后再选图标" in cards
    assert "没交成" in cards and "电脑没接受" in cards
    assert "只能撤销最近 20 次操作" in cards
    # 卡片里不再有逐篇预览、勾选、出门限制那一套
    assert "filesContent" not in cards and "awayNote" not in cards and "回到家里才能看逐篇变化" not in cards


def test_新操作不是旧六项_不走本机效果():
    ops = swift_src("Spark/OrganizeOps.swift")
    assert "agent_op" in ops                       # serverOnlyTypes 里已有（I1）
    store = swift_src("Spark/OrganizeStore.swift")
    # 撤销沿用 organize_undo
    assert '"type": "organize_undo"' in store


def test_设置页_智能体_做不到的事():
    me = swift_src("Spark/MeView.swift")
    assert "智能体" in me and "做不到的事" in me and "AgentCannotView" in me
    cards = swift_src("Spark/AgentOpCards.swift")
    assert "struct AgentCannotView" in cards and "不会上传" in cards
    # 手机本地存，不进队列、不进笔记库：存储类里没有 ServerTasks、Vault
    store = cards.split("final class AgentCannotStore")[1].split("struct AgentCannotView")[0]
    assert "ServerTasks" not in store and "Vault" not in store and "agent-cannot.json" in store
