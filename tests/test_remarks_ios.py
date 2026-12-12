"""手机端备注（docs/规格-备注与智能助手.md §3、§4、§5.2、§6.9；验收标准 C、D 章）。

- RemarkIndex、RemarkOps 只用 Foundation，用 swiftc 单独编出来跑（tests/swift_probe.py）：
  备注索引怎么读（BOM、高版本、坏 JSON 读成空；折叠换算规则 3；来源按同名唯一的兜底）、
  文字怎么规整（换行成空格、2000 字上限）、剪藏文件里文件头和正文两处一起改、待交副本怎么落定；
- Shared/ServerTasks.swift：remark_set、agent_op 的请求体，解除配对后不交回旧路；
- 文本检查：两份 serverOnlyTypes 一致、isEager 认 .remarks.json、阅读功能表和 ReaderFeatures 对上。
不联网，不碰笔记库。
"""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from swift_probe import build, needs_swiftc, swift_src  # noqa: E402
from test_server_tasks_ios import _probe as _tasks_probe, group  # noqa: E402,F401

MAIN = r'''
import Foundation

let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]

func target(_ d: [String: Any]) -> RemarkOps.Target {
    (d["kind"] as! String) == "item" ? .item(folder: d["folder"] as! String, id: d["id"] as! String) : .source(rel: d["rel"] as! String)
}

if let cases = input["noted"] as? [[Any]] {
    out["noted"] = cases.map { RemarkOps.noted($0[0] as! String, $0[1] as! String) }
}
if let cases = input["fileNote"] as? [String] {
    out["fileNote"] = cases.map { RemarkOps.fileNote($0) }
}
if let cases = input["check"] as? [String] {
    out["check"] = cases.map { s -> [Any] in
        switch RemarkOps.check(s) { case .ok(let v): return ["ok", v]; case .tooLong(let n): return ["tooLong", n] }
    }
}
if let cases = input["same"] as? [[String]] {
    out["same"] = cases.map { RemarkOps.same($0[0], $0[1]) }
}
if let idx = input["index"] as? [String: Any] {
    let raw = idx["json"] as? String
    let i = RemarkIndex(json: raw.map { (idx["bom"] as? Bool == true ? "\u{feff}" : "") + $0 })
    var r: [String: Any] = ["unreadable": i.unreadable, "items": i.items.count, "sources": i.sources.count]
    let existing = Set(idx["exists"] as? [String] ?? [])
    let exists: (String) -> Bool = { existing.contains($0) }
    r["itemNotes"] = (idx["items"] as? [[String]] ?? []).map { i.itemNote(folder: $0[0], id: $0[1], exists: exists) }
    r["sourceNotes"] = (idx["sourceKeys"] as? [String] ?? []).map { i.sourceNote(rel: $0, exists: exists, existing: { Array(existing) }) }
    out["index"] = r
}
if let cases = input["settle"] as? [[String: Any]] {
    out["settle"] = cases.map { c -> String in
        let t = RemarkOps.Target.item(folder: "播客/a", id: "e1")
        var o = RemarkOps.Overlay(target: t, note: c["note"] as? String ?? "x", base: "", opID: "0123456789ab",
                                  queueID: c["queueID"] is NSNull ? nil : (c["queueID"] as? String ?? "q1"), at: 100)
        o.conflict = c["conflict"] as? String
        var rec: RemarkOps.Record?
        if let r = c["record"] as? [String: Any] {
            rec = RemarkOps.Record(accepted: r["accepted"] as? Bool ?? true, failed: r["failed"] as? String, local: r["local"] as? Bool ?? false,
                                   status: r["status"] as? String, cur: r["cur"] as? String, at: r["at"] as? Double ?? 100)
        }
        let queued = Set(c["queued"] as? [String] ?? [])
        let s = RemarkOps.settle(o, synced: c["synced"] as? String ?? "", queued: queued, record: rec, lastSync: c["lastSync"] as? Double)
        switch s {
        case .keep: return "keep"
        case .local: return "local"
        case .drop: return "drop"
        case .conflict(let cur): return "conflict:\(cur)"
        case .rejected(let why): return "rejected:\(why)"
        }
    }
}
if let ts = input["task"] as? [String: Any] {
    let t = RemarkOps.task(opID: "0123456789ab", target: target(ts["target"] as! [String: Any]), note: ts["note"] as! String, base: ts["base"] as! String)
    out["task"] = t
    out["keys"] = [RemarkOps.Target.item(folder: "播客/a", id: "e1").key, RemarkOps.Target.source(rel: "播客/a").key]
}
let data = try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys])
print(String(decoding: data, as: UTF8.self))
'''


def probe():
    return build("remarks", ["Spark/RemarkIndex.swift", "Spark/RemarkOps.swift"], MAIN)


CLIP = """---
title: "示例"
url: "https://example.com/a"
clipped: 2026-12-01
tags: [AI]
---

# 示例

- 来源：example.com
- 剪藏时间：2026-12-01

## 摘要

正文第一段。

- 备注：这行在文章里，不是备注
"""


@needs_swiftc
def test_剪藏文件头和正文两处一起改():
    r = probe().run({"noted": [[CLIP, "先看第三节"], [CLIP, ""], [CLIP, "第一行\n第二行"]]})["noted"]
    added = r[0]
    assert 'note: "先看第三节"\n---' in added, "文件头：没有 note 行时加在最后"
    assert "- 来源：example.com\n- 剪藏时间：2026-12-01\n- 备注：先看第三节\n\n## 摘要" in added, "正文：加在来源那一块的末尾"
    assert added.endswith("- 备注：这行在文章里，不是备注\n"), "第一个 ## 之后的同名行不碰"
    assert r[1] == CLIP, "没有备注时清除等于没动"
    assert 'note: "第一行 第二行"' in r[2] and "- 备注：第一行 第二行\n" in r[2], "换行变空格"


@needs_swiftc
def test_改备注和清除备注_原地换_清除时两处都删():
    p = probe()
    once = p.run({"noted": [[CLIP, "甲"]]})["noted"][0]
    twice, cleared = p.run({"noted": [[once, "乙/丙"], [once, ""]]})["noted"]
    assert twice.count("note:") == 1 and 'note: "乙/丙"' in twice, "斜杠不转义"
    assert twice.count("- 备注：乙/丙") == 1 and "甲" not in twice
    assert cleared == CLIP, "清除后和最初一字不差"


@needs_swiftc
def test_没有文件头的文件原样返回_没有来源行时放在标题后():
    p = probe()
    plain = "# 标题\n\n正文\n"
    no_src = "---\ntitle: a\n---\n\n# 标题\n\n## 小节\n\n正文\n"
    a, b = p.run({"noted": [[plain, "x"], [no_src, "x"]]})["noted"]
    assert a == plain
    assert b == '---\ntitle: a\nnote: "x"\n---\n\n# 标题\n\n- 备注：x\n\n## 小节\n\n正文\n'


@needs_swiftc
def test_读文件里的备注_正文行优先_没有就读文件头():
    head_only = '---\ntitle: a\nnote: "只在头里"\n---\n\n# a\n\n- 来源：x\n'
    got = probe().run({"fileNote": [CLIP, head_only, "没有文件头"]})["fileNote"]
    assert got[0] == "", "第一个 ## 之后的同名行不算备注"
    assert got[1] == "只在头里"
    assert got[2] == ""
    once = probe().run({"noted": [[CLIP, "甲"]]})["noted"][0]
    assert probe().run({"fileNote": [once]})["fileNote"] == ["甲"]


@needs_swiftc
def test_多个换行和两边的空白换成一个空格_同电脑():
    out = probe().run({"check": ["a \n\n  b", "a\r\n\r\nb", " 前后 "]})["check"]
    assert out == [["ok", "a b"], ["ok", "a b"], ["ok", "前后"]]


def test_没有文件头的文件不给写备注_备注状态落定接在发队后():
    shell = swift_src("Spark/ReaderShell.swift")
    assert shell.count('hasPrefix("---\\n")') >= 2
    center = swift_src("Spark/ServerTaskCenter.swift")
    assert center.count("RemarkStore.shared.settle()") == 2, "发队后、交回旧路后各落定一次"


@needs_swiftc
def test_规整和2000字上限():
    long_ok = "字" * 2000
    long_bad = "字" * 2001
    out = probe().run({"check": ["  你好\r\n世界\n再来\r  ", long_ok, long_bad, ""],
                       "same": [["a  b", "a b"], ["a\nb", "a b"], ["a", "b"]]})
    assert out["check"][0] == ["ok", "你好 世界 再来"]
    assert out["check"][1][0] == "ok"
    assert out["check"][2] == ["tooLong", 2001]
    assert out["check"][3] == ["ok", ""]
    assert out["same"] == [True, True, False]


INDEX = ('{"version":1,"items":{"e1":{"folder":"播客/甲","note":"单集备注","at":"2026-12-01"},'
         '"e2":{"folder":"播客/旧名","note":"旧文件夹","at":"x"},"e3":{"folder":"播客/乙","note":"","at":"x"}},'
         '"sources":{"播客/甲":{"note":"来源备注","name":"甲","at":"x"},'
         '"播客/搬走前/丙":{"note":"丙的备注","name":"丙","at":"x"}}}')


@needs_swiftc
def test_备注索引_折叠换算规则和来源兜底():
    r = probe().run({"index": {
        "json": INDEX, "exists": ["播客/甲", "播客/乙", "播客/新家/丙"],
        "items": [["播客/甲", "e1"], ["播客/乙", "e1"], ["播客/新名", "e2"], ["播客/甲", "e3"], ["播客/甲/子", "e1"]],
        "sourceKeys": ["播客/甲", "播客/新家/丙", "播客/乙"]}})["index"]
    assert r["unreadable"] is False
    assert r["items"] == 2, "空备注不收"
    n = r["itemNotes"]
    assert n[0] == "单集备注", "记的文件夹就是现在的"
    assert n[1] == "", "记的文件夹还在、不是同一个：不是这篇"
    assert n[2] == "旧文件夹", "记的文件夹已经不在：认"
    assert n[3] == ""
    assert n[4] == "单集备注", "父子文件夹：认"
    s = r["sourceNotes"]
    assert s[0] == "来源备注"
    assert s[1] == "丙的备注", "路径变了：原路径没了、同名只有一个"
    assert s[2] == ""


@needs_swiftc
def test_备注索引_BOM_高版本_坏JSON读成空():
    p = probe()
    cases = [(INDEX, True), (INDEX.replace('"version":1', '"version":2'), False), ("{坏", False), (None, False),
             ('{"version":"1","items":{}}', False)]
    for js, bom in cases:
        r = p.run({"index": {"json": js, "bom": bom}})["index"]
        assert r["unreadable"] is (js is not None or bom) and r["items"] == 0 and r["sources"] == 0, js


@needs_swiftc
def test_待交副本怎么落定():
    cases = [
        {"queued": ["q1"]},                                                                          # 0 还在队里
        {"record": {"status": "applied"}},                                                           # 1
        {"record": {"status": "same"}},                                                              # 2
        {"record": {"status": "conflict", "cur": "电脑的"}},                                          # 3
        {"record": {"failed": "备注太长"}},                                                          # 4
        {"record": {"failed": ""}},                                                                  # 5
        {"record": {"local": True, "accepted": False}},                                              # 6
        {"queueID": None},                                                                           # 7 没配对没排上
        {"conflict": "电脑的", "record": {"status": "applied"}},                                      # 8 冲突要人选
        {"note": "甲", "synced": "甲", "record": {"accepted": True, "at": 100}},                      # 9 同步来的等于手机写的
        {"note": "甲", "synced": "乙", "record": {"accepted": True, "at": 100}},                      # 10 还没同步回来
        {"note": "", "synced": "", "record": {"accepted": True, "at": 100}, "lastSync": 90},        # 11 清除：同步没到
        {"note": "", "synced": "", "record": {"accepted": True, "at": 100}, "lastSync": 200},       # 12 清除：同步到了
        {},                                                                                          # 13 没有记录没在队里
    ]
    got = probe().run({"settle": cases})["settle"]
    assert got == ["keep", "drop", "drop", "conflict:电脑的", "rejected:备注太长", "rejected:没说原因", "local", "local",
                   "conflict:电脑的", "drop", "keep", "keep", "drop", "keep"]


@needs_swiftc
def test_任务参数和键():
    out = probe().run({"task": {"target": {"kind": "source", "rel": "播客/甲"}, "note": "看", "base": ""}})
    assert out["task"] == {"type": "remark_set", "op_id": "0123456789ab", "target": {"kind": "source", "rel": "播客/甲"},
                           "note": "看", "base_note": ""}
    assert out["keys"] == ["item|播客/a|e1", "source|播客/a"]


# ---- Shared/ServerTasks.swift：remark_set、agent_op ----

ITEM = {"kind": "item", "folder": "播客/甲", "id": "e1"}
SET = {"type": "remark_set", "op_id": "0123456789ab", "target": ITEM, "note": "看", "base_note": ""}


@needs_swiftc
def test_remark_set和agent_op的请求体(group):
    out = _tasks_probe().run({"bodies": [
        SET,
        {**SET, "extra": 1},
        {**SET, "op_id": "xyz"},
        {**SET, "op_id": "0123456789AB"},
        {k: v for k, v in SET.items() if k != "target"},
        {k: v for k, v in SET.items() if k != "base_note"},
        {"type": "agent_op", "op_id": "0123456789ab", "plan": {"action": "add_tag"}, "extra": 1},
        {"type": "agent_op", "op_id": "0123456789ab"},
    ]})["bodies"]
    assert out[0] == {"kind": "remark_set", "params": {k: v for k, v in SET.items() if k != "type"}}
    assert out[1] == out[0], "多余的参数不带"
    assert out[2:6] == [None] * 4, "op_id 不是 12 位小写十六进制、缺 target、缺 base_note：不收"
    assert out[6] == {"kind": "agent_op", "params": {"op_id": "0123456789ab", "plan": {"action": "add_tag"}}}
    assert out[7] is None


@needs_swiftc
def test_解除配对后备注不交回旧路_记成只在本机(group):
    rounds = _tasks_probe().run({"drain": [
        {"paired": True, "enqueue": [{"title": "备注：甲", "task": SET}]},
        {"paired": False, "hand_back": True},
    ]})["drain"]
    qid = rounds[0]["enqueued"][0]
    assert qid and rounds[1]["hand_back"] == []
    assert qid not in [q["id"] for q in rounds[1]["queue"]]
    rec = {r["queueID"]: r for r in rounds[1]["records"]}[qid]
    assert rec["state"] == "local" and rec["failed"] == "解除了配对，没交给电脑"


# ---- 文本检查 ----

def _set_of(src: str, anchor: str) -> set:
    m = re.search(anchor + r'[^=\n]*=\s*\[([^\]]*)\]', src)
    assert m, anchor
    return set(re.findall(r'"([a-z_]+)"', m.group(1)))


def test_两份serverOnlyTypes一致_含remark_set和agent_op():
    a = _set_of(swift_src("Shared/ServerTasks.swift"), r"static let serverOnlyTypes")
    b = _set_of(swift_src("Spark/OrganizeOps.swift"), r"static let serverOnlyTypes")
    assert a == b
    assert {"remark_set", "agent_op", "organize_plan", "organize_undo", "agent_name", "fold_digest"} <= a


def test_备注索引同步完就要用_isEager认它():
    src = swift_src("Spark/Vault.swift")
    assert "RemarkIndex.filePath" in src.split("func isEager")[1][:600]
    assert swift_src("Spark/RemarkIndex.swift").count('filePath = "Spark/.remarks.json"') == 1


def test_备注走的路():
    clip = swift_src("Spark/DocEdits.swift")
    assert "RemarkOps.noted(text, note)" in clip, "DocEdit.noted 只是转给 RemarkOps.noted"
    shell = swift_src("Spark/ReaderShell.swift")
    assert "DocEdit.noted(text, n)" in shell and "remarks.save(target" in shell
    store = swift_src("Spark/RemarkSheet.swift")
    assert "path: RemarkOps.queuePath" in store, "同一条备注的任务排成先后（同一队列路径串行）"
    assert "先在设置里和电脑配对，备注才能交给电脑" in store
    assert "电脑上改过\\(noun)的备注" in store, "冲突提示写明电脑上改过备注"
    assert "没交成：电脑没接受" in store
    assert '"用我的"' in store and '"用电脑的"' in store
    assert "remark_set" in swift_src("Shared/ServerTasks.swift").split("func label")[1]


def test_阅读功能表加了备注一列_ReaderFeatures一并对上():
    feats = swift_src("Spark/ReaderFeatures.swift")
    assert 'var remark = false' in feats and '("备注", { yn($0.remark) })' in feats
    table = swift_src("阅读功能表.md")
    head = next(line for line in table.splitlines() if line.startswith("| 种类"))
    assert "| 备注 |" in head
    col = [c.strip() for c in head.strip("|").split("|")].index("备注")
    rows = {}
    for line in table.splitlines():
        if line.startswith("| ") and not line.startswith("| 种类"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            rows[cells[0]] = cells[col]
    for yes in ["剪藏", "论文", "论文（PDF）", "信息文章（原文）", "信息文章（小结）", "单集小结", "处理记录里的小结", "整理稿", "文字记录"]:
        assert rows[yes] == "有", yes
    for no in ["简报", "报告", "复盘", "会议资料", "随手记", "总览页"]:
        assert rows[no] == "没有", no


def test_列表上有备注的小标记():
    assert "RemarkMark()" in swift_src("Spark/Clips.swift")
    assert "RemarkMark()" in swift_src("Spark/LatestView.swift")
    assert "RemarkMark()" in swift_src("Spark/LibraryView.swift")
    assert 'accessibilityLabel("有备注")' in swift_src("Spark/RemarkSheet.swift")


NO_TITLE = '---\ntitle: "x"\nnote: "头里的"\n---\n\n- 备注：正文里的\n\nbody\n'
TITLED = '---\ntitle: "x"\nnote: "头里的"\n---\n\n# x\n\n- 来源：s\n- 备注：说明块里的\n\n## 摘要\n\n- 备注：文章里的\n'


@needs_swiftc
def test_读备注同电脑_只认标题后的说明块():
    # 电脑 remarks._body_block：「# 标题」后连着的「- 」行才算；没有标题时正文里的同名行不认，读文件头
    r = probe().run({"fileNote": [NO_TITLE, TITLED]})["fileNote"]
    assert r == ["头里的", "说明块里的"]


@needs_swiftc
def test_没有标题的文件_手机写备注不往正文加行():
    t = '---\ntitle: "x"\n---\n\nbody\n'
    r = probe().run({"noted": [[t, "one"], [NO_TITLE, ""]]})["noted"]
    assert r[0] == '---\ntitle: "x"\nnote: "one"\n---\n\nbody\n'
    assert "- 备注：正文里的" in r[1] and "note:" not in r[1]   # 电脑不认的行，手机清除时也不碰
