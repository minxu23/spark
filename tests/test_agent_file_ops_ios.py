"""手机智能体批 3：edit_front、replace_text、set_note 在手机本地执行，不再排 agent_op 交给电脑
（apps/mobile-ios/Spark/AgentFileOps.swift、AgentFileOpStore.swift、AgentLocalOpCard.swift）。

swiftc 编 AgentFileOps + AgentOps + AgentTools + OrganizeRules + RemarkOps：
- 对夹具的文件结果：改了该改的，跟电脑 core/agent_ops/files.py 的改写函数逐字节一样；没勾选的、不命中的字节不动；
- 执行前核对 sha：预览之后又改过的跳过；路径不合格、没有文件头、读不到（没下载到手机上）的跳过；超 50 篇、500 处整批拒绝；
- 撤销：逐字节还原；这篇后来又改过的不还原；
- set_note（写在文件里的）：新全文跟电脑 remarks.with_file_note 一样；一样不写、base_note 对不上是冲突、没有文件头拒绝、撤销要备注没变过；
- 记录的存取：最近 20 次；
- 假模型多轮：「把某来源改名」（rename_source，留给电脑）、「把正文里 X 全替换成 Y」（replace_text，本地改完文件）；
- 文本检查：本地执行的路径里没有 agent_op、ServerTasks.enqueue；三种交给电脑的仍走 agent_op。
"""
import hashlib
import json

import pytest

from swift_probe import build, needs_swiftc, swift_src

SOURCES = ["Spark/AgentFileOps.swift", "Spark/AgentOps.swift", "Spark/AgentTools.swift", "Spark/OrganizeRules.swift",
           "Spark/RemarkOps.swift", "Spark/RemarkIndex.swift", "Shared/DocTime.swift"]

MAIN = r'''
import Foundation
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]

func skips(_ s: [AgentFileOps.Skip]) -> [[String]] { s.map { [$0.path, $0.reason] } }

// 一整轮：预览 → 勾选 → （预览之后手机上又变了几篇）→ 核对改写 → 写进假笔记库 → 撤销
if let r = input["run"] as? [String: Any] {
    var vault = r["files"] as! [String: String]
    for k in (r["bom"] as? [String]) ?? [] { vault[k] = "\u{FEFF}" + vault[k]! }       // JSON 里带不过去 BOM，这里加
    let plan = r["plan"] as! [String: Any]
    let list = vault.keys.sorted().map { (path: $0, title: $0, text: vault[$0] as String?) }
    let staleSet = Set((r["stale"] as? [String]) ?? [])
    let pv = AgentOps.preview(plan, files: list, stale: staleSet)
    let chosen = Set(r["selected"] as! [String])
    var expect: [String: String] = [:]
    for c in pv.changes where chosen.contains(c.path) { expect[c.path] = c.sha }
    for (k, v) in (r["extraExpect"] as? [String: String]) ?? [:] { expect[k] = v }
    for k in (r["bom"] as? [String]) ?? [] { expect[k] = AgentOps.sha(vault[k]!) }
    for (k, v) in (r["after"] as? [String: String]) ?? [:] { vault[k] = v }       // 预览之后又变了
    for k in (r["gone"] as? [String]) ?? [] { vault[k] = nil }                    // 没下载到手机上
    let start = vault
    do {
        let prep = try AgentFileOps.prepare(plan, expect: expect, read: { vault[$0] }, stale: { staleSet.contains($0) })
        for e in prep.edits { vault[e.path] = e.new }
        var rec = AgentFileOps.Record(id: "abc", action: plan["action"] as! String, title: "t", said: "s", at: 1)
        rec.files = AgentFileOps.files(of: prep.edits)
        rec.hits = prep.totalHits
        rec.skipped = prep.skipped
        let round = AgentFileOps.parse(AgentFileOps.encode([rec]))!
        out["roundTrip"] = round == [rec]
        out["previewChanges"] = pv.changes.map(\.path)
        out["edits"] = prep.edits.map { ["path": $0.path, "hits": $0.hits, "oldSha": $0.oldSha, "newSha": $0.newSha] }
        out["hits"] = prep.totalHits
        out["skipped"] = skips(prep.skipped)
        out["vault"] = vault
        out["line"] = AgentFileOps.resultLine(rec)
        // 撤销
        for (k, v) in (r["afterApply"] as? [String: String]) ?? [:] { vault[k] = v }   // 改完以后手机上又改了
        let (todo, skip) = AgentFileOps.undoPrepare(rec, read: { vault[$0] })
        for t in todo { vault[t.path] = t.text }
        out["undone"] = vault
        out["undoSkipped"] = skips(skip)
        out["start"] = start
    } catch let e as OrganizeRules.Failure { out["error"] = e.message }
    catch { out["error"] = "\(error)" }
}

// 备注
if let cases = input["notes"] as? [[String: Any]] {
    out["notes"] = cases.map { c -> [String: Any] in
        let text = c["text"] as! String
        let r = AgentFileOps.fileNote(text, note: c["note"] as! String, base: c["base"] as? String)
        switch r {
        case .same: return ["kind": "same"]
        case .conflict: return ["kind": "conflict"]
        case .write(let n): return ["kind": "write", "text": n]
        case .refuse(let w): return ["kind": "refuse", "why": w]
        }
    }
}
if let cases = input["noteUndo"] as? [[String: Any]] {
    out["noteUndo"] = cases.map { c -> [String: Any] in
        let rec = AgentFileOps.NoteRec(route: "file", path: "a.md", target: nil, old: c["old"] as! String, new: c["new"] as! String)
        switch AgentFileOps.fileNoteUndo(c["text"] as! String, rec: rec) {
        case .same: return ["kind": "same"]
        case .conflict: return ["kind": "conflict"]
        case .write(let n): return ["kind": "write", "text": n]
        case .refuse(let w): return ["kind": "refuse", "why": w]
        }
    }
}
if let cases = input["decide"] as? [[String: Any]] {
    out["decide"] = cases.map { c -> String in
        "\(AgentFileOps.decide(cur: c["cur"] as! String, base: c["base"] as? String, new: c["new"] as! String))"
    }
}
if let n = input["trim"] as? Int {
    let recs = (0..<n).map { AgentFileOps.Record(id: "r\($0)", action: "edit_front", title: "", said: "", at: Double($0)) }
    out["trim"] = AgentFileOps.trimmed(recs).map(\.id)
}
if let bad = input["parse"] as? [String] {
    out["parse"] = bad.map { AgentFileOps.parse(Data($0.utf8)).map { "\($0.count)" } ?? "nil" }
}
if let texts = input["formats"] as? [String] {
    out["formats"] = texts.map { ["old": AgentFileOps.isOldFormat($0), "front": AgentFileOps.hasFrontmatter($0), "backed": AgentFileOps.feedFileBacked($0)] as [String: Any] }
}
if input["gate"] != nil {
    var g = AgentFileOps.Gate()
    let a1 = g.begin("a"), a2 = g.begin("a"), b1 = g.begin("b")
    let busyA = g.isBusy("a")
    g.end("a")
    out["gate"] = ["first": a1, "second": a2, "other": b1, "busy": busyA, "after": g.isBusy("a"), "again": g.begin("a"), "bStill": g.isBusy("b")] as [String: Any]
}
if let cases = input["undoFinish"] as? [[String: Any]] {
    out["undoFinish"] = cases.map { c -> [String: Any] in
        let sk = (c["skips"] as! [[String]]).map { AgentFileOps.Skip(path: $0[0], reason: $0[1]) }
        let r = AgentFileOps.undoFinish(restored: c["restored"] as! Int, skipped: sk)
        return ["done": r.done, "message": r.message ?? ""]
    }
}
if let cases = input["base"] as? [[String: Any]] {
    out["base"] = cases.map { c -> String in AgentFileOps.effectiveBase(base: c["base"] as? String, shown: c["shown"] as? String) ?? "<nil>" }
}
print(String(data: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), encoding: .utf8)!)
'''

TEXT_A = """---
title: "标题"
source: "某来源"
url: https://e.com/a
published: 2026-10-01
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
## 读后感
读后感里的苹果

[^note-1]: 批注里的苹果
"""
TEXT_B = TEXT_A.replace("某来源", "另一个来源").replace("标题", "第二篇")
TEXT_C = "---\ntitle: \"没有\"\n---\n\n# 没有\n\n这里什么都没有。\n"
TEXT_OLD = "# 旧写法没有文件头\n\n苹果\n"

FILES = {"剪藏/a.md": TEXT_A, "剪藏/b.md": TEXT_B, "剪藏/c.md": TEXT_C, "剪藏/old.md": TEXT_OLD}
REPLACE = {"action": "replace_text", "find": "苹果", "replace": "梨", "case_sensitive": False, "where": {"folder": "剪藏"}}


def _sha(t):
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def _run(plan, selected, **extra):
    return build("agent_file_ops", SOURCES, MAIN).run({"run": dict({"files": FILES, "plan": plan, "selected": selected}, **extra)})


def _py_replace(text, find="苹果", repl="梨", cs=False):
    from core.agent_ops import files
    return files.replace_in_text(text, find, repl, cs)[0]


# ---------------------------------------------------------------- 文件结果

@needs_swiftc
def test_replace_text_文件结果跟电脑一样_没勾的不命中的字节不动():
    o = _run(REPLACE, ["剪藏/a.md"])
    v = o["vault"]
    assert v["剪藏/a.md"] == _py_replace(TEXT_A) and v["剪藏/a.md"] != TEXT_A
    # 没勾选的 b、不命中的 c、旧写法的 old：一个字节都不动
    assert v["剪藏/b.md"] == TEXT_B and v["剪藏/c.md"] == TEXT_C and v["剪藏/old.md"] == TEXT_OLD
    assert o["previewChanges"] == ["剪藏/a.md", "剪藏/b.md"]
    assert [e["path"] for e in o["edits"]] == ["剪藏/a.md"] and o["hits"] == o["edits"][0]["hits"] > 0
    assert o["edits"][0]["oldSha"] == _sha(TEXT_A) and o["edits"][0]["newSha"] == _sha(v["剪藏/a.md"])
    # 备注行、划线、图片行、注释、代码块、读后感、批注定义都没动
    new = v["剪藏/a.md"]
    for keep in ("备注：备注里有苹果", "==苹果划线==", "![苹果图]", "%% 苹果注释 %%", "苹果代码", "读后感里的苹果", "[^note-1]: 批注里的苹果"):
        assert keep in new
    assert o["skipped"] == [] and o["roundTrip"] is True
    assert o["line"] == f"已改 1 篇，共 {o['hits']} 处"


@needs_swiftc
def test_replace_text_两篇都勾_每篇都跟电脑一样():
    o = _run(REPLACE, ["剪藏/a.md", "剪藏/b.md"])
    for p, t in (("剪藏/a.md", TEXT_A), ("剪藏/b.md", TEXT_B)):
        assert o["vault"][p] == _py_replace(t)
    assert o["vault"]["剪藏/c.md"] == TEXT_C and o["vault"]["剪藏/old.md"] == TEXT_OLD


@needs_swiftc
def test_edit_front_文件结果跟电脑一样():
    from core.agent_ops import files
    for key, value in [("title", "新标题"), ("author", "某作者"), ("tldr", "一句话"), ("published", "2026-09-01"),
                       ("source", "新来源"), ("lang", "zh"), ("title", 'a"b/c')]:
        plan = {"action": "edit_front", "key": key, "value": value, "where": {"folder": "剪藏"}}
        o = _run(plan, ["剪藏/a.md", "剪藏/b.md", "剪藏/c.md"])
        for p, t in (("剪藏/a.md", TEXT_A), ("剪藏/b.md", TEXT_B), ("剪藏/c.md", TEXT_C)):
            want = files._edit_front_text(t, key, value)
            assert o["vault"][p] == want, (key, p)
        assert o["vault"]["剪藏/old.md"] == TEXT_OLD, key
        # 撤销逐字节还原
        assert o["undone"] == FILES, key
        assert o["undoSkipped"] == []


@needs_swiftc
def test_撤销_逐字节还原_replace():
    o = _run(REPLACE, ["剪藏/a.md", "剪藏/b.md"])
    assert o["vault"] != FILES and o["undone"] == FILES and o["undoSkipped"] == []


@needs_swiftc
def test_撤销_改完以后又改过的那篇不还原_别的照还原():
    later = TEXT_A.replace("苹果", "梨").replace("标题", "后来改的标题", 1)
    o = _run(REPLACE, ["剪藏/a.md", "剪藏/b.md"], afterApply={"剪藏/a.md": later})
    assert o["undone"]["剪藏/a.md"] == later                      # 不动
    assert o["undone"]["剪藏/b.md"] == TEXT_B                     # 还原
    assert o["undoSkipped"] == [["剪藏/a.md", "这篇后来又改过，没还原"]]


@needs_swiftc
def test_执行前核对sha_预览之后改过的跳过_读不到的跳过():
    changed = TEXT_B + "\n后来多写的一行\n"
    o = _run(REPLACE, ["剪藏/a.md", "剪藏/b.md"], after={"剪藏/b.md": changed})
    assert o["vault"]["剪藏/a.md"] == _py_replace(TEXT_A)
    assert o["vault"]["剪藏/b.md"] == changed                      # 跳过：字节不动，连后来多写的一行也在
    assert o["skipped"] == [["剪藏/b.md", "预览之后这篇又改过，没动"]]
    o = _run(REPLACE, ["剪藏/a.md", "剪藏/b.md"], gone=["剪藏/b.md"])
    assert o["skipped"] == [["剪藏/b.md", "还没下载到手机上，没动"]] and "剪藏/b.md" not in o["vault"]


@needs_swiftc
def test_路径不合格_没有文件头_的篇跳过():
    fake = {"剪藏/索引.md": _sha(TEXT_A), "保险箱/x.md": _sha(TEXT_A), "剪藏/.hidden.md": _sha(TEXT_A), "剪藏/a.txt": _sha(TEXT_A),
            "剪藏/old.md": _sha(TEXT_OLD)}
    files = dict(FILES, **{"剪藏/索引.md": TEXT_A, "保险箱/x.md": TEXT_A, "剪藏/.hidden.md": TEXT_A, "剪藏/a.txt": TEXT_A})
    o = build("agent_file_ops", SOURCES, MAIN).run({"run": {"files": files, "plan": REPLACE, "selected": [], "extraExpect": fake}})
    reasons = dict(map(tuple, o["skipped"]))
    assert reasons["剪藏/索引.md"] == "不是文章文件" and reasons["保险箱/x.md"] == "不是文章文件"
    assert reasons["剪藏/.hidden.md"] == "不是文章文件" and reasons["剪藏/a.txt"] == "不是文章文件"
    assert reasons["剪藏/old.md"] == "旧写法，没有文件头"
    assert o["edits"] == []
    for p in fake:
        assert o["vault"][p] == files[p]            # 一个字节都没动


@needs_swiftc
def test_超过50篇或500处_整批拒绝_一篇不改():
    one = "---\ntitle: t\n---\n\n# t\n\n苹果\n"
    many = {f"剪藏/{i:03d}.md": one for i in range(51)}
    plan = dict(REPLACE)
    sel = list(many)
    o = build("agent_file_ops", SOURCES, MAIN).run({"run": {"files": many, "plan": plan, "selected": sel}})
    assert "超过 50 篇" in o["error"] and "vault" not in o
    big = "---\ntitle: t\n---\n\n# t\n\n" + "\n".join("苹果" for _ in range(501)) + "\n"
    o = build("agent_file_ops", SOURCES, MAIN).run({"run": {"files": {"剪藏/a.md": big}, "plan": plan, "selected": ["剪藏/a.md"]}})
    assert "超过 500 处" in o["error"]


@needs_swiftc
def test_没有变化的不算改():
    plan = {"action": "edit_front", "key": "title", "value": "标题", "where": {"folder": "剪藏"}}     # 已经是这个标题
    o = _run(plan, ["剪藏/a.md"])
    assert "剪藏/a.md" not in o["previewChanges"] and o["edits"] == [] and o["vault"] == FILES


# ---------------------------------------------------------------- 备注

NOTE_TEXT = TEXT_A


@needs_swiftc
def test_set_note_文件里的备注_新全文跟电脑一样():
    from core import remarks
    cases = [{"text": NOTE_TEXT, "note": "新备注"}, {"text": NOTE_TEXT, "note": ""}, {"text": TEXT_C, "note": "加一条"},
             {"text": NOTE_TEXT, "note": "新备注", "base": "备注里有苹果"}]
    got = build("agent_file_ops", SOURCES, MAIN).run({"notes": cases})["notes"]
    for c, g in zip(cases, got):
        assert g["kind"] == "write", c
        assert g["text"] == remarks.with_file_note(c["text"], c["note"]), c
    # 备注一样：不写；头和正文都一样才算一样
    same = build("agent_file_ops", SOURCES, MAIN).run({"notes": [{"text": NOTE_TEXT, "note": "备注里有苹果"}]})["notes"]
    assert same[0]["kind"] == "same"
    # 没有文件头：拒绝，不写
    no_head = build("agent_file_ops", SOURCES, MAIN).run({"notes": [{"text": TEXT_OLD, "note": "x"}]})["notes"]
    assert no_head[0] == {"kind": "refuse", "why": "这篇的文件没有文件头，手机上写不了备注"}


@needs_swiftc
def test_set_note_base_note对不上是冲突_不写():
    got = build("agent_file_ops", SOURCES, MAIN).run({"notes": [
        {"text": NOTE_TEXT, "note": "新备注", "base": "别人改过的旧备注"},
        {"text": NOTE_TEXT, "note": "新备注", "base": "备注里有苹果"}]})["notes"]
    assert got[0]["kind"] == "conflict" and got[1]["kind"] == "write"
    dec = build("agent_file_ops", SOURCES, MAIN).run({"decide": [
        {"cur": "a", "new": "a"}, {"cur": "a", "new": "b"}, {"cur": "a", "base": "x", "new": "b"}, {"cur": "a", "base": "a", "new": "b"},
        {"cur": "a  b", "new": "a b"}]})["decide"]
    assert dec == ["same", "write", "conflict", "write", "same"]


@needs_swiftc
def test_set_note_撤销_备注没变过才还原_字节还原():
    from core import remarks
    new_text = remarks.with_file_note(NOTE_TEXT, "新备注")
    got = build("agent_file_ops", SOURCES, MAIN).run({"noteUndo": [
        {"text": new_text, "old": "备注里有苹果", "new": "新备注"},
        {"text": remarks.with_file_note(NOTE_TEXT, "后来又改了"), "old": "备注里有苹果", "new": "新备注"},
        {"text": TEXT_OLD, "old": "", "new": "x"}]})["noteUndo"]
    assert got[0] == {"kind": "write", "text": remarks.with_file_note(new_text, "备注里有苹果")}
    canon = remarks.with_file_note(NOTE_TEXT, "备注里有苹果")      # 备注写法规范化后的原文：写了再撤销，逐字节回到它
    assert got[0]["text"] == canon
    assert got[1] == {"kind": "refuse", "why": "备注后来又改过，没还原"}
    assert got[2]["kind"] == "refuse"
    # 原来没有备注：写了再撤销，回到没有备注的原文
    plain = TEXT_C
    with_note = remarks.with_file_note(plain, "加一条")
    back = build("agent_file_ops", SOURCES, MAIN).run({"noteUndo": [{"text": with_note, "old": "", "new": "加一条"}]})["noteUndo"][0]
    assert back["text"] == remarks.with_file_note(with_note, "")


# ---------------------------------------------------------------- 记录

@needs_swiftc
def test_撤销记录_最多20次_坏文件读成nil():
    o = build("agent_file_ops", SOURCES, MAIN).run({"trim": 25, "parse": ["不是 JSON", '{"version":1}', '{"version":1,"records":[]}',
                                                                        '{"version":1,"records":[{"id":"a","action":"edit_front"},{"x":1}]}']})
    assert o["trim"] == [f"r{i}" for i in range(5, 25)]
    assert o["parse"] == ["nil", "nil", "0", "1"]       # 缺字段的记录给默认值、认不出的丢掉；整份不是 JSON 才是 nil（调用方挪边）


# ---------------------------------------------------------------- 假模型多轮

LOOP_MAIN = r'''
import Foundation
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var vault = input["files"] as! [String: String]
var ents: [OrganizeRules.Entry] = []
for p in vault.keys.sorted() {
    var e = OrganizeRules.Entry(path: p, title: p, source: "某来源", host: "", type: "clip"); e.date = "2026-12-01"; ents.append(e)
}
let sources: [AgentToolData.Source] = [.init(rel: "信息/某来源", name: "某来源", kind: "信息", count: 3)]
var out: [String: Any] = [:]

// 例一：把某来源改名（rename_source：留给电脑）
do {
    var prompts: [String] = [], n = 0
    let data = AgentToolData(entries: ents, sources: sources)
    let o = try await AgentLoop.run(prompt: "提示词", budget: 5000, data: data, ask: { p in
        prompts.append(p); n += 1
        if n == 1 { return #"{"reply": "我先看看有哪些来源", "tools": [{"name": "list_sources"}]}"# }
        return #"{"reply": "把「某来源」改名为「新名字」。", "plans": [{"action": "rename_source", "rel": "信息/某来源", "name": "新名字"}]}"#
    })
    let r = try OrganizePlan.parse(o.answer)
    let known = AgentOps.Known(sources: ["信息/某来源"], paths: Set(vault.keys))
    let plan = try AgentOps.validate(r.plans[0], known: known)
    out["rename"] = ["asks": prompts.count, "sawSource": prompts[1].contains("信息/某来源"), "plan": plan,
                     "local": AgentOps.isLocal("rename_source"), "mac": AgentOps.macNames.contains("rename_source"),
                     "title": AgentOps.title(plan)]
}

// 例二：把正文里「苹果」全替换成「梨」（replace_text：本地改文件）
do {
    var prompts: [String] = [], n = 0
    let data = AgentToolData(entries: ents, sources: sources)
    let o = try await AgentLoop.run(prompt: "提示词", budget: 5000, data: data, ask: { p in
        prompts.append(p); n += 1
        if n == 1 { return #"{"reply": "先数一数", "tools": [{"name": "count", "args": {"where": {"types": ["clip"]}}}]}"# }
        return #"{"reply": "把正文里的「苹果」换成「梨」。", "plans": [{"action": "replace_text", "find": "苹果", "replace": "梨", "where": {"types": ["clip"]}}]}"#
    })
    let r = try OrganizePlan.parse(o.answer)
    let known = AgentOps.Known(sources: ["信息/某来源"], paths: Set(vault.keys))
    let plan = try AgentOps.validate(r.plans[0], known: known)
    let list = vault.keys.sorted().map { (path: $0, title: $0, text: vault[$0] as String?) }
    let pv = AgentOps.preview(plan, files: list)
    var expect: [String: String] = [:]
    for c in pv.changes { expect[c.path] = c.sha }
    let prep = try AgentFileOps.prepare(plan, expect: expect, read: { vault[$0] })
    for e in prep.edits { vault[e.path] = e.new }
    out["replace"] = ["asks": prompts.count, "rounds": o.rounds, "plan": plan, "local": AgentOps.isLocal("replace_text"),
                      "mac": AgentOps.macNames.contains("replace_text"), "changed": prep.edits.map(\.path), "hits": prep.totalHits, "vault": vault]
}
print(String(data: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), encoding: .utf8)!)
'''


@needs_swiftc
def test_假模型_把某来源改名_留给电脑_把苹果换成梨_本地改完文件():
    o = build("agent_file_ops_loop", SOURCES, LOOP_MAIN).run({"files": FILES})
    r = o["rename"]
    assert r["asks"] == 2 and r["sawSource"] is True
    assert r["plan"] == {"action": "rename_source", "rel": "信息/某来源", "name": "新名字"}
    assert r["mac"] is True and r["local"] is False and r["title"] == "改显示名：某来源"
    p = o["replace"]
    assert p["asks"] == 2 and p["rounds"] == 1
    assert p["plan"] == {"action": "replace_text", "find": "苹果", "replace": "梨", "case_sensitive": False, "where": {"types": ["clip"]}}
    assert p["local"] is True and p["mac"] is False
    assert p["changed"] == ["剪藏/a.md", "剪藏/b.md"]
    assert p["vault"]["剪藏/a.md"] == _py_replace(TEXT_A) and p["vault"]["剪藏/b.md"] == _py_replace(TEXT_B)
    assert p["vault"]["剪藏/c.md"] == TEXT_C and p["vault"]["剪藏/old.md"] == TEXT_OLD


# ---------------------------------------------------------------- 批 3 审查后的修复

STALE_MSG = "电脑上有新版，先同步"


@needs_swiftc
def test_旧副本_电脑上有新版的篇_预览和执行都跳过_字节不动():
    plan = REPLACE
    o = _run(plan, ["剪藏/a.md", "剪藏/b.md"], stale=["剪藏/a.md"])
    assert "剪藏/a.md" not in o["previewChanges"] and "剪藏/b.md" in o["previewChanges"]
    # 预览阶段 a 也要进跳过（用一份没勾选限制的预览看原因）
    o2 = _run(plan, ["剪藏/b.md"], stale=["剪藏/a.md"], extraExpect={"剪藏/a.md": _sha(TEXT_A)})
    assert ["剪藏/a.md", STALE_MSG] in o2["skipped"]
    assert o2["vault"]["剪藏/a.md"] == TEXT_A                      # 一个字节没动
    assert o2["vault"]["剪藏/b.md"] == _py_replace(TEXT_B)
    assert [e["path"] for e in o2["edits"]] == ["剪藏/b.md"]


@needs_swiftc
def test_旧副本_edit_front也跳过():
    plan = {"action": "edit_front", "key": "source", "value": "新来源", "where": {"folder": "剪藏"}}
    o = _run(plan, ["剪藏/b.md"], stale=["剪藏/a.md"], extraExpect={"剪藏/a.md": _sha(TEXT_A)})
    assert ["剪藏/a.md", STALE_MSG] in o["skipped"] and o["vault"]["剪藏/a.md"] == TEXT_A


@needs_swiftc
def test_带BOM的篇跳过_说明原因():
    o = _run(REPLACE, ["剪藏/b.md"], bom=["剪藏/a.md"])
    assert ["剪藏/a.md", "文件开头有 BOM，没动"] in o["skipped"]
    assert o["vault"]["剪藏/a.md"] == "\ufeff" + TEXT_A and "剪藏/a.md" not in o["previewChanges"]
    assert [e["path"] for e in o["edits"]] == ["剪藏/b.md"]



FORMAT_CASES = [
    TEXT_A,                                                                      # 剪藏写法
    "---\ntitle: \"T\"\n---\n\n# T\n\n## 小结\n\n小结\n\n## 原文\n\n正文\n",         # 旧写法
    "---\ntitle: \"T\"\n---\n\n# T\n\n## 小结\n\n小结\n\n## 原文\n\n引用：\n## 正文\n只出现在引用里\n",   # 「## 正文」只在原文里
    "---\ntitle: \"T\"\n---\n\n# T\n\n## 小结\n## 原文\n正文\n",                 # 两节挨着
    "---\ntitle: \"T\"\n---\n\n# T\n\n## 正文\n\n## 小结\n\n小结\n\n## 原文\n\n原文\n",  # 新写法里也有这两节
    "# 没有文件头\n\n## 正文\n苹果\n",
    "---\n---\n# 空文件头\n## 正文\n",
    "---\n没有冒号\n---\n# 头\n## 正文\n",
    "---\ntitle: x\n# 没有结尾\n## 正文\n",
    "",
]


@needs_swiftc
def test_信息文章写法判断_跟电脑feed_migrate和clips一样():
    from core import clips, feed_migrate
    o = build("agent_file_ops_fmt", SOURCES, MAIN).run({"formats": FORMAT_CASES})["formats"]
    for t, r in zip(FORMAT_CASES, o):
        assert r["old"] == feed_migrate.is_old_format(t), t
        assert r["front"] == bool(clips.frontmatter(t)), t
        assert r["backed"] == (bool(clips.frontmatter(t)) and not feed_migrate.is_old_format(t)), t
    assert [r["backed"] for r in o][:5] == [True, False, False, False, True]


@needs_swiftc
def test_执行中的闸_同一张卡不能进两次_结束后能再进():
    g = build("agent_file_ops_gate", SOURCES, MAIN).run({"gate": 1})["gate"]
    assert g == {"first": True, "second": False, "other": True, "busy": True, "after": False, "again": True, "bStill": True}


@needs_swiftc
def test_撤销只还原一部分_没还原的留着重试():
    cases = [
        {"restored": 3, "skips": []},
        {"restored": 2, "skips": [["a", "这篇没有改过，不用还原"]]},
        {"restored": 2, "skips": [["a", "这篇后来又改过，没还原"]]},
        {"restored": 0, "skips": [["a", "这篇后来又改过，没还原"], ["b", "文件已经不在手机上了"]]},
        {"restored": 0, "skips": [["a", "这篇没有改过，不用还原"]]},
    ]
    r = build("agent_file_ops_uf", SOURCES, MAIN).run({"undoFinish": cases})["undoFinish"]
    assert [x["done"] for x in r] == [True, True, False, False, True]
    assert r[2]["message"] and "再试" in r[2]["message"] and "1" in r[2]["message"]
    assert r[0]["message"] == "" and r[4]["message"] == ""


@needs_swiftc
def test_set_note_没有base_note时用卡片上的旧备注做基准():
    cases = [{"base": "给的", "shown": "卡片上的"}, {"shown": "卡片上的"}, {"base": "给的"}, {}]
    r = build("agent_file_ops_base", SOURCES, MAIN).run({"base": cases})["base"]
    assert r == ["给的", "卡片上的", "给的", "<nil>"]


# ---------------------------------------------------------------- 文本检查

def test_本地执行的路径里没有agent_op_不排任务():
    for f in ("Spark/AgentFileOps.swift", "Spark/AgentLocalOpCard.swift"):
        src = swift_src(f)
        for bad in ('"agent_op"', "ServerTasks.enqueue", "executeAgentOp", "shasPassThrough", "现在连不上电脑"):
            assert bad not in src, (f, bad)
    store = swift_src("Spark/AgentFileOpStore.swift")
    assert '"agent_op"' not in store and "ServerTasks.enqueue" not in store and "executeAgentOp" not in store
    assert "vault.saveEdited(path:" in store and "AgentFileOps.prepare(" in store and "AgentFileOps.undoPrepare(" in store
    # 先存快照再写：persist 在第一次 saveEdited 之前
    body = store[store.index("func executeFiles("):store.index("// MARK: set_note")]
    assert body.index("guard persist()") < body.index("vault.saveEdited(")
    # set_note 单集、来源的备注走手动写备注的老通道，不是 agent_op
    assert "RemarkStore.shared.save(" in store


def test_卡片和聊天_本地三种走本地卡片_三种交给电脑走原卡片():
    chat = swift_src("Spark/AgentChat.swift")
    assert chat.index("AgentOps.isLocal(a)", chat.index("ForEach(m.cards)")) < chat.index("AgentOpCardView(card: c")
    assert "AgentLocalOpCardView(card: c" in chat and "var localOpID: String?" in chat
    # 提示词：本地三种写「手机上执行」，交给电脑的三种写明连上电脑才生效；没有「回家连上再做」
    tpl = chat[chat.index("static let template"):chat.index("static let listMax")]
    assert tpl.count("手机上执行，点「执行」后马上生效，可以撤销") == 3
    assert "排队交给电脑改，连上电脑才生效" in tpl and "排队交给电脑，连上电脑才生效" in tpl and "要连上电脑才能选和执行" in tpl
    assert "回家" not in tpl and "回到家" not in tpl
    assert "指令有十二种（前六种整理列表" in tpl
    cards = swift_src("Spark/AgentOpCards.swift")
    assert "isFiles" not in cards and "shasPassThrough" not in cards
    local = swift_src("Spark/AgentLocalOpCard.swift")
    assert "ops.runFiles(" in local and "ops.runNote(" in local and "ops.undo(" in local
    assert "Toggle(isOn:" in local             # 勾选篇
    ops = swift_src("Spark/AgentOps.swift")
    assert "func shas(" not in ops and "skipSha" not in ops


def test_审查修复_状态在store里_不在列表行的State里():
    local = swift_src("Spark/AgentLocalOpCard.swift")
    assert "@State private var working" not in local
    assert "ops.busy(card.id)" in local and ".disabled(ops.busy(id))" in local      # 执行、撤销都有进行中保护
    store = swift_src("Spark/AgentFileOpStore.swift")
    assert "AgentFileOps.Gate()" in store
    assert "guard $0.localOpID == nil else { return }" in store                       # 只在没值时写
    assert 'AgentChat.shared.card(card)?.localOpID != nil' in store                   # 已有记录的卡不再执行
    assert "guard gate.begin(id) else" in store                                       # 撤销也进闸


def test_审查修复_旧副本和旧写法判断接到了执行路径():
    store = swift_src("Spark/AgentFileOpStore.swift")
    assert "stale: { store.agentStale($0) }" in store and "store.agentStale(rel)" in store
    assert "AgentFileOps.feedFileBacked(" in store and "ReaderPlace.isClipFormat" not in store
    assert "AgentFileOps.effectiveBase(" in store
    assert "AgentFileOps.undoFinish(" in store
    local = swift_src("Spark/AgentLocalOpCard.swift")
    assert "stale: stale" in local and "ops.rememberShown(" in local
    assert "func isStale(" in swift_src("Spark/Vault.swift")


def test_审查修复_最近操作列表在智能体界面里_含没做完的记录():
    chat = swift_src("Spark/AgentChat.swift")
    assert "AgentRecentOpsView()" in chat and '"最近操作"' in chat
    v = swift_src("Spark/AgentRecentOps.swift")
    assert "r.writing" in v and "上次没做完" in v and "ops.undo(" in v
