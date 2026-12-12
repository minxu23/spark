"""手机智能体批 2：读文件的取数工具（read_front、read_section、read_note）、合并标签、相近标签
（apps/mobile-ios/Spark/AgentTools.swift、AgentMerge.swift）。

swiftc 编 AgentTools + AgentMerge + OrganizeRules（只用 Foundation）：
- 三个读工具对夹具的结果与截断、读不到的原因、路径限制（保险箱、点开头、..、非 .md）、一句话最多读 5 节；
- 合并标签：校验同电脑、预览（命中篇数；步骤只有一条 merge，src、dst 规范化同电脑）、不命中的不动；
- 相近标签：和电脑 core/tag_organize.similar_tags、_similar_pairs 逐例对照；
- 文件结果：手机交的那一步 plan 交给电脑的 _merge_apply，只改别名表、文章不动；撤销还原别名；
- 假模型多轮：「把 大模型 和 LLM 合并」先 list_tags 再给 merge，卡片列出命中篇数。
"""
import json

import pytest

from swift_probe import build, needs_swiftc, swift_src

READ_MAIN = r'''
import Foundation
let input = (try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile())) as! [String: Any]
let files = input["files"] as! [String: String]
let notes = input["notes"] as! [String: String]      // "kind|path" → 备注
func ent(_ p: String) -> OrganizeRules.Entry { var e = OrganizeRules.Entry(path: p, title: "t " + p, source: "s", host: "", type: "track"); e.date = "2026-12-01"; return e }
func mk() -> AgentToolData {
    var d = AgentToolData(entries: ["a.md", "b.md", "c.md"].map(ent), sources: [])
    d.readFile = { files[$0] }
    d.note = { k, p in notes["\(k)|\(p)"] }
    d.hasNote = { notes["path|\($0.path)"].map { !$0.isEmpty } ?? false }
    return d
}
func run(_ n: String, _ a: Any?, _ d: AgentToolData) -> String { AgentTools.run(n, a, d).text }
var out: [String: Any] = [:]
let d = mk()
out["front"] = run("read_front", ["path": "a.md"], d)
out["frontNone"] = run("read_front", ["path": "plain.md"], d)
out["frontStatus"] = AgentTools.run("read_front", ["path": "a.md"], d).status
out["frontMissing"] = run("read_front", ["path": "nope.md"], d)
out["frontVault"] = run("read_front", ["path": "保险箱/x.md"], d)
out["frontDot"] = run("read_front", ["path": "信息/.hidden/x.md"], d)
out["frontDotDot"] = run("read_front", ["path": "../x.md"], d)
out["frontNotMd"] = run("read_front", ["path": "a.txt"], d)
out["frontEmptyPath"] = run("read_front", ["path": "  "], d)
out["frontNoPath"] = run("read_front", [:], d)
out["frontArg"] = run("read_front", ["path": "a.md", "x": 1], d)
out["sec"] = run("read_section", ["path": "a.md", "heading": "小结"], d)
out["secHash"] = run("read_section", ["path": "a.md", "heading": "## 小结"], d)
out["secStatus"] = AgentTools.run("read_section", ["path": "a.md", "heading": "小结"], d).status
out["secCode"] = run("read_section", ["path": "a.md", "heading": "代码"], d)
out["secLong"] = run("read_section", ["path": "a.md", "heading": "很长"], d)
out["secH1End"] = run("read_section", ["path": "a.md", "heading": "最后"], mk())
out["secTail"] = run("read_section", ["path": "a.md", "heading": "尾巴"], mk())
out["secMissing"] = run("read_section", ["path": "a.md", "heading": "不存在"], mk())
out["secNoHeading"] = run("read_section", ["path": "a.md"], d)
out["secNoHeading2"] = run("read_section", ["path": "a.md", "heading": " "], d)
// 一句话最多读 5 节：已经读过的次数跨工具调用累计，失败的也算
let d2 = mk()
var seq: [String] = []
for _ in 0..<7 { seq.append(run("read_section", ["path": "a.md", "heading": "小结"], d2)) }
out["secCap"] = seq.map { $0.hasPrefix("read_section 没成功") ? $0 : "ok" }
let d3 = mk()
var bad = 0
for _ in 0..<6 { if run("read_section", ["path": "nope.md", "heading": "x"], d3).contains("一轮最多") { bad += 1 } }
out["secCapFail"] = bad
out["noteFile"] = run("read_note", ["target": ["kind": "path", "path": "a.md"]], d)
out["noteEmpty"] = run("read_note", ["target": ["kind": "path", "path": "b.md"]], d)
out["noteSource"] = run("read_note", ["target": ["kind": "source", "path": "/信息/X/"]], d)
out["noteLong"] = run("read_note", ["target": ["kind": "path", "path": "c.md"]], d).count
out["noteMissing"] = run("read_note", ["target": ["kind": "path", "path": "zzz.md"]], d)
out["noteMissingSource"] = run("read_note", ["target": ["kind": "source", "path": "zzz"]], d)
out["noteBadKind"] = run("read_note", ["target": ["kind": "x", "path": "a.md"]], d)
out["noteBadTarget"] = run("read_note", ["target": "a.md"], d)
out["noteExtra"] = run("read_note", ["target": ["kind": "path", "path": "a.md", "z": 1]], d)
out["noteDotDot"] = run("read_note", ["target": ["kind": "path", "path": "a/../b.md"]], d)
out["articles"] = run("list_articles", [:], d)
out["unwired"] = run("read_front", ["path": "a.md"], AgentToolData())
out["safe"] = ["a/b.md", "a\\b.md", "/a/b.md", "保险箱", "保险箱/a.md", "a/.b.md", "a.MD", "a/b.md/"].map { AgentTools.safeRel($0) ?? "nil" }
print(String(data: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), encoding: .utf8)!)
'''

A_MD = ('---\ntitle: "第一篇"\nsource: 某来源\ntags: ["x", "y"]\n' + 'summary: ' + "长" * 400 + '\n---\n'
        '# 第一篇\n\n## 小结\n小结的内容。\n\n## 代码\n```\n## 不是小节\n# 也不是\n```\n代码后的字。\n\n'
        '## 很长\n' + "字" * 1700 + '\n\n## 尾巴\n尾巴的字。\n\n# 最后\n一级标题截断了上一节。\n')


def _read():
    files = {"a.md": A_MD, "plain.md": "没有文件头\n", "保险箱/x.md": "secret"}
    notes = {"path|a.md": "我的备注", "path|b.md": "", "path|c.md": "备" * 2500, "source|信息/X": "来源备注"}
    return build("agent_read", ["Spark/AgentTools.swift", "Spark/OrganizeRules.swift"], READ_MAIN).run({"files": files, "notes": notes})


@needs_swiftc
def test_read_front_字段_截断_无文件头():
    o = _read()
    lines = o["front"].split("\n")
    assert lines[0] == "title: 第一篇" and lines[1] == "source: 某来源" and lines[2] == 'tags: ["x", "y"]'
    assert lines[3].startswith("summary: 长") and lines[3].endswith("…") and len(lines[3]) == len("summary: ") + 300
    assert o["frontNone"] == "（没有文件头）"
    assert o["frontStatus"] == "正在读文件头…"


@needs_swiftc
def test_read_front_读不到_给明确原因():
    o = _o_read = _read()
    assert o["frontMissing"] == "read_front 没成功：这篇读不出来（手机上没有这个文件，或读不了）"
    for k in ("frontVault", "frontDot", "frontDotDot", "frontNotMd"):
        assert o[k] == "read_front 没成功：这篇读不了（不存在、在保险箱里或不是文章）", k
    assert o["frontEmptyPath"] == "read_front 没成功：path 要是文章路径" and o["frontNoPath"] == o["frontEmptyPath"]
    assert o["frontArg"] == "read_front 的参数只能有：path"
    assert o["unwired"].startswith("read_front 没成功：这篇读不出来")
    assert o["safe"] == ["a/b.md", "a/b.md", "a/b.md", "nil", "nil", "nil", "nil", "a/b.md"]


@needs_swiftc
def test_read_section_小节_截断_代码块_一级标题():
    o = _read()
    assert o["sec"] == "《第一篇》「小结」：\n小结的内容。"
    assert o["secHash"] == o["sec"]
    assert o["secStatus"] == "读了《第一篇》的某节"
    assert "## 不是小节" in o["secCode"] and o["secCode"].endswith("代码后的字。")      # 代码块里的井号不开新小节
    assert o["secLong"].endswith("\n（太长，后面没给）") and o["secLong"].count("字") == 1500 and o["secLong"].startswith("《第一篇》「很长」：\n")
    assert o["secTail"] == "《第一篇》「尾巴」：\n尾巴的字。"          # 一级标题结束上一节，它自己不是小节
    assert "没有叫「最后」" in o["secH1End"]
    assert o["secMissing"] == "《第一篇》里没有叫「不存在」的小节（标题要和文章里的二级标题一字不差）"
    assert o["secNoHeading"] == "read_section 没成功：heading 要是小节标题" == o["secNoHeading2"]


@needs_swiftc
def test_read_section_一句话最多5次_失败也算():
    o = _read()
    assert o["secCap"] == ["ok"] * 5 + ["read_section 没成功：一轮最多读 5 节"] * 2
    assert o["secCapFail"] == 1        # 读不到的前 5 次也算次数，第 6 次才报上限


@needs_swiftc
def test_read_note_和_list_articles有备注():
    o = _read()
    assert o["noteFile"] == "我的备注" and o["noteEmpty"] == "（没有备注）" and o["noteSource"] == "来源备注"
    assert o["noteLong"] == 2000
    assert o["noteMissing"] == "read_note 没成功：找不到这一篇，读不了它的备注"
    assert o["noteMissingSource"] == "read_note 没成功：找不到这个来源，读不了它的备注"
    assert o["noteBadKind"] == "read_note 没成功：target.kind 要是 path 或 source"
    assert o["noteBadTarget"] == "read_note 没成功：target 要是 {kind, path}" == o["noteExtra"].replace("target 要是 {kind, path}", "target 要是 {kind, path}")
    assert o["noteDotDot"] == "read_note 没成功：target.path 要是相对 Spark/ 的路径"
    rows = o["articles"].split("\n")
    assert rows[1].endswith("| 有备注") and not rows[2].endswith("有备注") and rows[3].endswith("| 有备注")


def test_读工具_常量同电脑():
    from core.agent_ops import tools as py
    t = swift_src("Spark/AgentTools.swift")
    assert f"frontValueMax = {py.FRONT_VALUE_MAX}" in t and f"sectionMax = {py.SECTION_MAX}" in t
    assert f"sectionCalls = {py.SECTION_CALLS}" in t and f"noteMax = {py.NOTE_MAX}" in t
    for n in py.names():
        assert f'"{n}"' in t, n
    assert t[t.index("static let names"):].split("\n")[0].count('"') == 2 * len(py.names())


# ---------------------------------------------------------------- 合并、相近

MERGE_MAIN = r'''
import Foundation
let input = (try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile())) as! [String: Any]
func entries(_ raw: [[String: Any]]) -> [OrganizeRules.Entry] {
    raw.map { r in
        var e = OrganizeRules.Entry(path: r["path"] as! String, title: "t", source: "s", host: "", type: "clip")
        e.tags = r["tags"] as! [String]; e.fixed = (r["fixed"] as? [String]) ?? []; return e
    }
}
func resolver(_ a: [String: String]) -> (String) -> String {
    { t in var cur = t, seen = Set<String>(); while let n = a[cur], !seen.contains(cur) { seen.insert(cur); cur = n }; return cur }
}
var out: [String: Any] = [:]
// 校验
out["validate"] = (input["validate"] as! [Any]).map { raw -> Any in
    do { return ["ok": try AgentMerge.validate(raw)] } catch let e as OrganizeRules.Failure { return ["err": e.message] } catch { return ["err": "?"] }
}
// 预览
out["preview"] = (input["preview"] as! [[String: Any]]).map { c -> Any in
    let aliases = c["aliases"] as! [String: String]
    do {
        let p = try AgentMerge.preview(c["plan"] as! [String: Any], entries: entries(c["entries"] as! [[String: Any]]), aliases: aliases, resolve: resolver(aliases))
        return ["dst": p.dst, "new": p.newTag, "srcs": p.srcs.map { [$0.tag, $0.count, $0.via] as [Any] }, "dstCount": p.dstCount, "total": p.total,
                "steps": p.steps.map { ["action": $0.action, "paths": $0.paths, "plan": $0.plan] as [String: Any] },
                "affected": p.affected, "suggest": p.suggest.map { [$0.tag, $0.count] as [Any] }, "blocked": p.blocked ?? NSNull(), "text": AgentMerge.describe(p)] as [String: Any]
    } catch let e as OrganizeRules.Failure { return ["err": e.message] } catch { return ["err": "?"] }
}
out["rejected"] = (input["rejected"] as? [String] ?? []).map { AgentMerge.rejectedText($0) }
// 相近
out["similar"] = (input["similar"] as! [[String: Any]]).map { c -> Any in
    let aliases = c["aliases"] as! [String: String], counts = c["counts"] as! [String: Int]
    return AgentMerge.similarTags(c["tag"] as! String, counts: counts, aliases: aliases, resolve: resolver(aliases), model: (c["model"] as? [String]) ?? [])
        .map { [$0.tag, $0.count] as [Any] }
}
out["pairs"] = AgentMerge.similarPairs(input["vocab"] as! [String]).map { [$0.0, $0.1] }
out["close"] = (input["close"] as! [[String]]).map { AgentMerge.close(AgentMerge.squash($0[0]), AgentMerge.squash($0[1])) }
print(String(data: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), encoding: .utf8)!)
'''


def _merge(payload):
    return build("agent_merge", ["Spark/AgentMerge.swift", "Spark/AgentTools.swift", "Spark/OrganizeRules.swift"], MERGE_MAIN).run(
        dict({"validate": [], "rejected": [], "preview": [], "similar": [], "vocab": [], "close": []}, **payload))


ENTRIES = [
    {"path": "clip/1.md", "tags": ["大模型", "产品"]},
    {"path": "clip/2.md", "tags": ["LLM"]},
    {"path": "clip/3.md", "tags": ["大模型", "LLM"]},          # 两个都有：只加不重复、只去 LLM
    {"path": "clip/4.md", "tags": ["产品"]},                   # 不命中：不动
    {"path": "clip/5.md", "tags": ["LLM", "模型"], "fixed": ["LLM"]},   # LLM 来自来源文件夹：去不掉
    {"path": "clip/6.md", "tags": ["GPT"]},
]


@needs_swiftc
def test_合并_校验同电脑():
    from core import tag_organize
    cases = [
        {"action": "merge", "src": ["a1", "a2"], "dst": "b1"},
        {"action": "merge", "src": "a1", "dst": "b1", "suggest": ["x", "x", "y", "z", "w"]},
        {"action": "merge", "src": ["b1"], "dst": "b1"},
        {"action": "merge", "src": [], "dst": "b1"},
        {"action": "merge", "dst": "b1"},
        {"action": "merge", "src": ["a"], "dst": ""},
        {"action": "merge", "src": ["a"], "dst": "AI"},
        {"action": "merge", "src": ["人工智能"], "dst": "b"},
        {"action": "merge", "src": ["a|b"], "dst": "b"},
        {"action": "merge", "src": ["a"], "dst": "b", "tag": "x"},
        {"action": "merge", "src": ["a"], "dst": "b", "where": {"types": ["clip"]}},
        {"action": "merge", "src": ["a"], "dst": "b", "name": "n"},
        {"action": "merge", "src": ["a"], "dst": "b", "bogus": 1},
        {"action": "merge", "src": [f"s{i}" for i in range(21)], "dst": "b"},
        {"action": "merge", "src": ["a"], "dst": "b", "suggest": "x"},
        {"action": "merge", "src": ["a", 3], "dst": "b"},
    ]
    got = _merge({"validate": cases})["validate"]
    for c, g in zip(cases, got):
        try:
            want = {"ok": tag_organize.validate_plan(c)}
        except tag_organize.OrganizeError as e:
            want = {"err": str(e)}
        assert g == want, (c, g, want)


@needs_swiftc
def test_合并_预览只有一步merge_命中篇数_不命中不动():
    o = _merge({"preview": [{"plan": {"action": "merge", "src": ["LLM"], "dst": "大模型", "suggest": []}, "aliases": {}, "entries": ENTRIES}]})["preview"][0]
    assert o["dst"] == "大模型" and o["new"] is False and o["srcs"] == [["LLM", 3, ""]] and o["dstCount"] == 2
    assert o["total"] == 4          # 有 大模型 或 LLM 的：1、2、3、5
    assert o["affected"] == 3       # 有 LLM 的：2、3、5
    assert len(o["steps"]) == 1     # 一次合并就是一步
    st = o["steps"][0]
    assert st["action"] == "merge" and st["plan"] == {"action": "merge", "src": ["LLM"], "dst": "大模型", "suggest": []}
    assert st["paths"] == ["clip/2.md", "clip/3.md", "clip/5.md"]
    assert o["blocked"] is None
    assert "影响 3 篇" in o["text"] and "只改标签别名表，文章不动" in o["text"] and "加「" not in o["text"] and "去掉原标签" not in o["text"]
    assert not any("clip/4.md" in s["paths"] or "clip/6.md" in s["paths"] for s in o["steps"])


@needs_swiftc
def test_合并_几个src也只有一步_plan规范化同电脑():
    """src 有几个也是一条 merge；交出去的 plan 就是电脑 validate_plan 规范化的那份（src 去重去掉 dst、suggest 清空）。"""
    from core import tag_organize
    ent = ENTRIES + [{"path": "clip/7.md", "tags": ["LLM", "GPT"]}]
    raw = {"action": "merge", "src": ["LLM", "GPT", "LLM", "语言模型"], "dst": "语言模型", "suggest": ["x"]}
    planned = _merge({"validate": [raw]})["validate"][0]["ok"]
    assert planned == tag_organize.validate_plan(raw)
    got = _merge({"preview": [{"plan": planned, "aliases": {}, "entries": ent}]})["preview"][0]
    assert got["new"] is True and got["srcs"] == [["LLM", 4, ""], ["GPT", 2, ""]] and got["total"] == 5
    assert len(got["steps"]) == 1 and got["steps"][0]["action"] == "merge"
    plan = got["steps"][0]["plan"]
    assert plan == {"action": "merge", "src": ["LLM", "GPT"], "dst": "语言模型", "suggest": []}
    assert tag_organize.validate_plan(plan) == plan          # 电脑认这份 plan，原样规范化
    assert len(set(got["steps"][0]["paths"])) == len(got["steps"][0]["paths"]) == 5     # clip/7 同时有两个，只算一篇


@needs_swiftc
def test_合并_错误和别名():
    ent = ENTRIES
    cases = [
        {"plan": {"action": "merge", "src": ["没有的"], "dst": "语言模型", "suggest": []}, "aliases": {}, "entries": ent},
        {"plan": {"action": "merge", "src": ["LLM"], "dst": "大模型", "suggest": []}, "aliases": {"LLM": "大模型"}, "entries": ent},
        {"plan": {"action": "merge", "src": ["llm"], "dst": "大模型", "suggest": []}, "aliases": {"llm": "LLM"}, "entries": ent},
    ]
    got = _merge({"preview": cases})["preview"]
    assert got[0] == {"err": "库里没有「没有的」这个标签"}
    assert got[1] == {"err": "「LLM」已经并在「大模型」下面了"}
    assert got[2]["srcs"] == [["llm", 3, "LLM"]]            # 别名写法：算它指向的正式标签


@needs_swiftc
def test_旧版电脑回只收_换成清楚的一句():
    rej = ["手机交来的整理只收 fold、delete_rule、add_tag、remove_tag",
           "手机交来的整理只收 fold、delete_rule、add_tag、remove_tag、merge",
           "文章路径不对"]
    got = _merge({"rejected": rej})["rejected"]
    assert got[0] == "电脑端版本太旧，不支持合并，请更新 Spark"
    assert got[1] == rej[1] and got[2] == rej[2]            # 新版电脑的别的原因照原样


@needs_swiftc
def test_合并_文件结果_交给电脑_只改别名表_文章不动_撤销还原(tmp_path, monkeypatch):
    """手机交的那一步 plan：过电脑 organize_remote 的入口校验，交给 apply_instruction 只改 .tags.json 的别名表；撤销还原。"""
    import hashlib
    import os
    import shutil
    from core import organize_remote, tag_organize, tags
    fixture = os.path.join(os.path.dirname(__file__), "..", "apps", "mobile-ios", "dev", "fixture-vault")
    root = str(tmp_path / "vault")
    shutil.copytree(fixture, root)
    monkeypatch.setenv("SPARK_VAULT", root)
    ents = [{"path": "clip/1.md", "tags": ["志愿者", "产品"]}, {"path": "clip/2.md", "tags": ["社区"]}]
    o = _merge({"preview": [{"plan": {"action": "merge", "src": ["志愿者"], "dst": "社区", "suggest": []}, "aliases": {}, "entries": ents}]})["preview"][0]
    assert len(o["steps"]) == 1
    plan = o["steps"][0]["plan"]
    instr, rid = organize_remote._instruction(plan)         # 电脑入口认这份 plan（旧版没有 merge 会在这里回 400）
    assert instr == plan and rid is None

    def digest():
        h = {}
        for d, _, fs in os.walk(root):
            for f in fs:
                if f != tags.NAME:
                    p = os.path.join(d, f)
                    h[p] = hashlib.sha256(open(p, "rb").read()).hexdigest()
        return h
    before_files, before_alias = digest(), dict(tags.load(root)["aliases"])
    got = tag_organize.apply_instruction(instr, [], root, 1_700_000_000)
    assert tags.load(root)["aliases"].get("志愿者") == "社区"
    assert digest() == before_files                             # 文章一个字节都没动
    undo = tag_organize.undo_op(got["op"], root)
    assert dict(tags.load(root)["aliases"]) == before_alias and undo


@needs_swiftc
def test_相近标签_和电脑逐例对照():
    from core import tag_organize
    counts = {"大模型": 9, "大语言模型": 4, "LLM": 5, "llm": 1, "GPT-4": 3, "gpt4": 2, "机器学习": 6, "机器学习系统": 1,
              "数据": 7, "数据工程": 2, "Data Science": 3, "data-science": 1, "ＡＢＣＤ": 2, "abcd": 1, "a": 4, "ab": 3, "OpenAI": 8, "Open AI": 1}
    aliases = {"LLMs": "LLM", "大型语言模型": "大语言模型", "ml": "机器学习"}
    tags_in = ["大语言", "LLM", "LLMs", "gpt 4", "GPT-4", "机器学习", "ml", "数据", "datascience", "ab", "abc", "ABCD", "openai", "新标签", "大型语言模型", "大模"]
    cases = [{"tag": t, "counts": counts, "aliases": aliases} for t in tags_in]
    cases.append({"tag": "数据库", "counts": counts, "aliases": aliases, "model": ["机器学习", "没有的", "数据库"]})
    got = _merge({"similar": cases})["similar"]
    lib = {"index": {"aliases": aliases}, "counts": counts}
    for c, g in zip(cases, got):
        want = tag_organize.similar_tags(c["tag"], lib, c.get("model", []))
        assert g == [[w["tag"], w["count"]] for w in want], c["tag"]
    vocab = list(counts) + ["数据 工程", "OpenAl", "gpt-5"]
    pairs = _merge({"vocab": vocab})["pairs"]
    assert pairs == [list(p) for p in tag_organize._similar_pairs(vocab)] and pairs
    close = [["abcd", "abce"], ["数据", "数据工程"], ["ab", "abc"], ["abcdefgh", "abcdefxy"], ["abcdefgh", "abcdxyzw"], ["a_b", "A B"], ["", "x"]]
    assert _merge({"close": close})["close"] == [tag_organize._close(tag_organize._squash(a), tag_organize._squash(b)) for a, b in close]


# ---------------------------------------------------------------- 多轮假模型

LOOP_MAIN = r'''
import Foundation
var prompts: [String] = []
var ents: [OrganizeRules.Entry] = []
for (i, t) in [["大模型"], ["LLM"], ["LLM", "产品"], ["LLM"], ["产品"]].enumerated() {
    var e = OrganizeRules.Entry(path: "clip/\(i).md", title: "文章\(i)", source: "s", host: "", type: "clip"); e.tags = t; ents.append(e)
}
let data = AgentToolData(entries: ents, sources: [])
var n = 0
let o = try await AgentLoop.run(prompt: "提示词", budget: 5000, data: data, ask: { p in
    prompts.append(p); n += 1
    if n == 1 { return #"{"reply": "我先看看标签", "tools": [{"name": "list_tags"}]}"# }
    return #"{"reply": "把 LLM 并到 大模型。", "plans": [{"action": "merge", "src": ["LLM"], "dst": "大模型"}]}"#
})
let r = try OrganizePlan.parse(o.answer)
let plan = try AgentMerge.validate(r.plans[0])
let pv = try AgentMerge.preview(plan, entries: ents, aliases: [:], resolve: { $0 })
print(String(data: try! JSONSerialization.data(withJSONObject: ["asks": prompts.count, "rounds": o.rounds, "tagsSeen": prompts[1].contains("LLM | 3 篇"),
    "reply": r.reply, "plan": plan, "srcCount": pv.srcs[0].count, "total": pv.total, "affected": pv.affected, "steps": pv.steps.count,
    "title": "合并标签：「LLM」→「大模型」"] as [String: Any], options: [.sortedKeys]), encoding: .utf8)!)
'''


@needs_swiftc
def test_假模型_先list_tags再merge_卡片有命中篇数():
    o = build("agent_merge_loop", ["Spark/AgentMerge.swift", "Spark/AgentTools.swift", "Spark/OrganizeRules.swift"], LOOP_MAIN).run({})
    assert o["asks"] == 2 and o["rounds"] == 1 and o["tagsSeen"] is True
    assert o["reply"] == "把 LLM 并到 大模型。"       # 「我先看看」那句 reply 没有当最终回复
    assert o["plan"] == {"action": "merge", "src": ["LLM"], "dst": "大模型", "suggest": []}
    assert o["srcCount"] == 3 and o["total"] == 4 and o["affected"] == 3 and o["steps"] == 1


# ---------------------------------------------------------------- 文本检查

def test_合并卡片_一步merge_撤销只撤一条():
    card = swift_src("Spark/AgentMergeCard.swift")
    assert "store.execute(st.plan" in card and "store.undo(id)" in card and "card.opIDs.reversed()" in card
    assert "serverOnly" not in card and "write(" not in card          # 不另开写文件的路
    chat = swift_src("Spark/AgentChat.swift")
    assert "AgentMerge.validate(raw)" in chat and "AgentMergeCardView(" in chat and "var opIDs: [String] = []" in chat
    m = swift_src("Spark/AgentMerge.swift")
    assert "只交一步 merge" in m and "不再拆成 add_tag、remove_tag" in m
    assert "oldMacText" in m and "电脑端版本太旧，不支持合并，请更新 Spark" in m
    for dead in ('"add_tag"', '"remove_tag"', "stuck", "addCount", "removeCount"):
        assert dead not in m.split("enum AgentMerge")[1], dead          # 不再有拆步骤的代码
    assert "AgentMerge.rejectedText(why)" in card
    assert 'case "merge"' in swift_src("Spark/OrganizeStore.swift") and "action != \"merge\"" in swift_src("Spark/OrganizeStore.swift")
    prompt = chat[chat.index("static let template"):chat.index("static let listMax")]
    assert "只改标签别名表" in prompt and "加上 dst、去掉 src" not in prompt
    for bad in ("作者认为", "这篇文章", "播客里"):
        assert bad not in chat[chat.index("static let template"):chat.index("static let listMax")]


def test_电脑端收合并_手机交merge一步():
    """电脑端 organize_plan 收 merge（只改别名表）；手机交一步 merge，不再拆成 add_tag、remove_tag。"""
    from core import organize_remote
    assert {"merge", "add_tag", "remove_tag"} <= set(organize_remote.PLAN_ACTIONS)
    card = swift_src("Spark/AgentMergeCard.swift")
    m = swift_src("Spark/AgentMerge.swift")
    assert "pv.steps" in card and "for st in pv.steps" in card
    assert 'Step(src: srcRaw, dst: dstRaw' in m and 'var action = "merge"' in m
    assert "steps.append" not in m            # 步骤不再逐个 src 往里加
