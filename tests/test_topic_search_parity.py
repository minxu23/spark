"""F0（决定 9）：手机自己跑的「主题检索」，纯函数跟电脑端同名逻辑对照。
手机端：Spark/TopicSearch.swift（TopicSearch）。电脑端：apps/notes2insight/search.py。
比的是：切词、含义行和检索词行的解析、含义的取舍（自动选还是问人）、检索词去重、全文打分（BM25 变体）、片段、
主题词上下文抽样、相关度行的解析、整理稿路径和版本优先级、两份提示词。
模型调用换成固定回复（Swift 里换掉 LLM.complete，Python 里换掉 llm.complete），不联网。笔记读自临时目录。"""

import os
import time

import pytest

from apps.notes2insight import search
from tests.swift_probe import build, decl, needs_swiftc, swift_src, triple

pytestmark = needs_swiftc

SOURCES = []   # TopicSearch 只摘函数，不整份编译（整份依赖笔记库、模型、界面）


def _upto(src, start, end):
    i = src.index(start)
    return src[i:src.index(end, i) + len(end)]


def _main() -> str:
    ts = swift_src("Spark/TopicSearch.swift")
    rx = decl(swift_src("Spark/LocalNotes.swift"), "enum RX")
    day = _upto(swift_src("Shared/Clipper.swift"), "static let day: ISO8601DateFormatter", "}()")
    parts = "\n".join([
        triple(ts, "static let expandPrompt"), triple(ts, "static let screenPrompt"),
        "static let readCap = 200_000", "static let defaultCandidates = 60", "static let bm25K1 = 1.4", "static let bm25B = 0.72",
        "static let contextSnippets = 14", "static let contextWidth = 160", "static let recentNoteDays = 90", "static let recentWeight = 3.0",
        "static let autoShare = 0.8", "static let screenBatch = 15", "static let minGood = 3",
        decl(ts, "struct Candidate: Sendable"), decl(ts, "struct Sense: Sendable"),
        "typealias Progress = @Sendable (String) -> Void",
        decl(ts, "static func topicTokens("), decl(ts, "static func isASCII("), decl(ts, "private static func topicPatterns("),
        decl(ts, "static func noteDay("), "struct Sample { var text: String; var date: String; var folder: String; var recent: Bool }",
        "struct Contexts { var samples: [Sample]; var recentHits: Int; var olderHits: Int }",
        decl(ts, "static func collectContexts("), decl(ts, "private static func takeSenseLines("), decl(ts, "private static func cleanTerms("),
        decl(ts, "private static func decide("), decl(ts, "static func analyze("), decl(ts, "private static func asciiRegex("),
        decl(ts, "private static func snippet("), decl(ts, "private static func count("), decl(ts, "static func scoreNotes("),
        decl(ts, "static func screen("), decl(ts, "static func speechForEpisodeNote("), decl(ts, "static func versionRank("),
    ]).replace("private static", "static")
    return f'''
import Foundation
{rx}
extension ISO8601DateFormatter {{ {day} }}
final class LocalNotes {{
    struct Note: Sendable {{ let path: String; let folder: String; let name: String; let title: String; let date: String; let chars: Int; let mtime: Date }}
    var files: [String: String] = [:]
    func read(_ rel: String, maxChars: Int = 0) -> String? {{
        guard let t = files[rel] else {{ return nil }}
        return maxChars > 0 && t.count > maxChars ? String(t.prefix(maxChars)) : t
    }}
}}
final class PromptLog: @unchecked Sendable {{
    let lock = NSLock(); var prompts: [String] = []; var expandReply = ""; var screenReply = ""
    func add(_ p: String) -> String {{ lock.lock(); defer {{ lock.unlock() }}; prompts.append(p); return p.hasPrefix("你是检索助手") ? expandReply : screenReply }}
}}
let plog = PromptLog()
enum LLM {{
    struct Config: Equatable {{ var model = "" }}
    static func complete(_ prompt: String, images: [Data] = [], config c: Config, maxTokens: Int = 4000, timeout: TimeInterval = 900) async throws -> String {{ plog.add(prompt) }}
}}
enum TopicSearch {{
{parts}
}}
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]
func arr(_ k: String) -> [[String: Any]] {{ (input[k] as? [[String: Any]]) ?? [] }}
func senseJSON(_ s: TopicSearch.Sense) -> [String: Any] {{
    ["key": s.key, "label": s.label, "meaning": s.meaning, "snippets": s.snippets, "estRecent": s.estRecent, "estOlder": s.estOlder,
     "terms": s.terms.map {{ [$0.0, $0.1] as [Any] }}]
}}
func u16(_ s: String) -> [Int] {{ s.utf16.map {{ Int($0) }} }}   // 切到代理对中间时字符串不合法，没法直接写 JSON，按 UTF-16 单位交出去
func note(_ c: [String: Any]) -> LocalNotes.Note {{
    LocalNotes.Note(path: c["path"] as! String, folder: c["folder"] as! String, name: "", title: c["title"] as! String, date: c["date"] as! String,
                    chars: c["chars"] as! Int, mtime: (c["mtime"] as? Double).map {{ $0 > 0 ? Date(timeIntervalSince1970: $0) : .distantPast }} ?? .distantPast)
}}

out["tokens"] = (input["topics"] as? [String] ?? []).map {{ TopicSearch.topicTokens($0) }}
out["ascii"] = (input["terms"] as? [String] ?? []).map {{ TopicSearch.isASCII($0) }}
out["speech"] = (input["paths"] as? [String] ?? []).map {{ TopicSearch.speechForEpisodeNote($0) }}
out["rank"] = (input["paths"] as? [String] ?? []).map {{ TopicSearch.versionRank($0) }}
out["clean"] = arr("clean").map {{ c in TopicSearch.cleanTerms((c["pairs"] as! [[Any]]).map {{ ($0[0] as! String, $0[1] as! Int) }}, c["topic"] as! String).map {{ [$0.0, $0.1] as [Any] }} }}
out["decide"] = arr("decide").map {{ c -> [Any] in
    let senses = (c["senses"] as! [[String: Any]]).map {{ s -> TopicSearch.Sense in
        var x = TopicSearch.Sense(key: s["key"] as! String, label: s["label"] as! String, meaning: "", snippets: [])
        x.estRecent = s["rec"] as! Int; x.estOlder = s["old"] as! Int; return x }}
    let d = TopicSearch.decide(senses, c["pick"] as! String)
    return [d.ask, d.chosen, d.reason] }}
out["takeSense"] = (input["senseRaws"] as? [[String: Any]] ?? []).map {{ c -> [String: Any] in
    var senses: [String: TopicSearch.Sense] = [:]
    let rest = TopicSearch.takeSenseLines(c["raw"] as! String, &senses, c["n"] as! Int)
    return ["rest": rest, "senses": senses.keys.sorted().map {{ senseJSON(senses[$0]!) }}] }}
var analyzed: [[String: Any]] = []
for c in arr("analyze") {{
    plog.prompts = []; plog.expandReply = c["reply"] as! String
    let ctx = c["ctx"] as! [String: Any]
    let samples = (ctx["samples"] as! [[String: Any]]).map {{ TopicSearch.Sample(text: $0["text"] as! String, date: $0["date"] as! String, folder: "", recent: $0["recent"] as! Bool) }}
    let r = try await TopicSearch.analyze(c["topic"] as! String, ctx: TopicSearch.Contexts(samples: samples, recentHits: ctx["recent_hits"] as! Int, olderHits: ctx["older_hits"] as! Int), config: LLM.Config())
    analyzed.append(["senses": r.senses.map {{ senseJSON($0) }}, "ask": r.ask, "chosen": r.chosen, "reason": r.reason, "prompt": plog.prompts[0]])
}}
out["analyze"] = analyzed
out["score"] = arr("score").map {{ c -> [[String: Any]] in
    let lib = LocalNotes(); lib.files = c["files"] as! [String: String]
    let notes = (c["notes"] as! [[String: Any]]).map(note)
    let terms = (c["terms"] as! [[Any]]).map {{ ($0[0] as! String, $0[1] as! Int) }}
    return TopicSearch.scoreNotes(lib, notes, terms, progress: {{ _ in }}).map {{ ["path": $0.path, "score": $0.score, "snippet": u16($0.snippet)] }} }}
out["contexts"] = arr("contexts").map {{ c -> [String: Any] in
    let lib = LocalNotes(); lib.files = c["files"] as! [String: String]
    let r = TopicSearch.collectContexts(lib, c["topic"] as! String, (c["notes"] as! [[String: Any]]).map(note))
    return ["samples": r.samples.map {{ ["text": u16($0.text), "date": $0.date, "folder": $0.folder, "recent": $0.recent] as [String: Any] }},
            "recent": r.recentHits, "older": r.olderHits] }}
var screened: [[String: Any]] = []
for c in arr("screen") {{
    plog.prompts = []; plog.screenReply = c["reply"] as! String
    var cands = (c["cands"] as! [[String: Any]]).map {{ TopicSearch.Candidate(path: $0["path"] as! String, title: $0["title"] as! String, date: $0["date"] as! String, chars: 0, snippet: $0["snippet"] as! String) }}
    try await TopicSearch.screen(c["topic"] as! String, &cands, meaning: c["meaning"] as! String, config: LLM.Config(), progress: {{ _ in }})
    screened.append(["rel": cands.map {{ [$0.relevance, $0.reason] as [Any] }}, "prompts": plog.prompts.sorted()])
}}
out["screen"] = screened
print(String(data: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), encoding: .utf8)!)
'''


TOPICS = ["推理成本", "MoE", "mixture of experts, MoE;GPU / 算力、推理", "  ", "", "a", "AI 芯片", "RSI，相对强弱", "Agent/agents", "中文,English;混合"]
TERMS = ["abc", "中文", "mixed 中", "", "a-b", "é", "emoji🎙️"]
PATHS = ["Spark/硅谷101/notes/20261119 标题.md", "Spark/X/notes/note.md", "notes/20261119 a.md", "a.md", "", "x/notes",
         "Spark/硅谷101/speech/20261119_标题.md", "Spark/a/transcripts/x.md", "Spark/a/_transcripts/x.md", "Spark/a/notes/x/y.md",
         "speech/notes/20261119 b.md", "Spark/x/文章/x.md", "Spark/x/notes/2026111 bad.md",
         "Spark/x/notes/20261119  two spaces.md", "Spark/speech/transcripts/z.md"]
CLEAN = [
    {"pairs": [["GPU", 2], ["gpu", 3], ["推理", 1]], "topic": "推理 GPU"},
    {"pairs": [], "topic": "MoE"},
    {"pairs": [["A", 1]] * 40, "topic": ""},
    {"pairs": [[f"t{i:02d}", 3 - i % 3] for i in range(45)], "topic": "t05, 额外词"},
    {"pairs": [["中文", 2], ["ÉCOLE", 1], ["école", 3]], "topic": "École"},
]
DECIDE = [
    {"senses": [{"key": "A", "label": "甲", "rec": 0, "old": 0}], "pick": ""},
    {"senses": [{"key": "A", "label": "甲", "rec": 5, "old": 1}, {"key": "B", "label": "乙", "rec": 0, "old": 0}], "pick": ""},
    {"senses": [{"key": "A", "label": "甲", "rec": 0, "old": 0}, {"key": "B", "label": "乙", "rec": 0, "old": 0}], "pick": "B"},
    {"senses": [{"key": "A", "label": "甲", "rec": 0, "old": 0}, {"key": "B", "label": "乙", "rec": 0, "old": 0}], "pick": ""},
    {"senses": [{"key": "A", "label": "甲", "rec": 1, "old": 9}, {"key": "B", "label": "乙", "rec": 3, "old": 0}], "pick": "B"},
    {"senses": [{"key": "A", "label": "甲", "rec": 2, "old": 9}, {"key": "B", "label": "乙", "rec": 8, "old": 2}], "pick": ""},
    {"senses": [{"key": "A", "label": "甲", "rec": 10, "old": 10}, {"key": "B", "label": "乙", "rec": 1, "old": 1}], "pick": ""},
    {"senses": [{"key": "A", "label": "甲", "rec": 1, "old": 4}, {"key": "B", "label": "乙", "rec": 1, "old": 4}], "pick": ""},
    {"senses": [{"key": "A", "label": "甲", "rec": 0, "old": 8}, {"key": "B", "label": "乙", "rec": 0, "old": 2}], "pick": "A"},
    {"senses": [{"key": "A", "label": "甲", "rec": 0, "old": 8}, {"key": "B", "label": "乙", "rec": 0, "old": 2}], "pick": "C"},
]
SENSE_RAWS = [
    {"raw": "含义|A|混合专家模型|大模型里的 MoE|1,2,4\n含义|B|人名|片段里人名|3\n近期|A\nA|3|MoE\nA|2|混合专家", "n": 4},
    {"raw": "A|1|名称|说明|1,2,3\nA|3|H100\n", "n": 3},
    {"raw": "A|2|H100|2024\nB|3|term", "n": 5},
    {"raw": "含义｜A｜全角竖线｜说明｜1、2，3\n近期｜-", "n": 3},
    {"raw": "含义|A|名|说明|-\n含义|A|重复|说明|1\n含义|E|不认识|说明|1", "n": 2},
    {"raw": "含义|A|甲|说明|9,0,1,2", "n": 2},
    {"raw": "", "n": 0},
    {"raw": "含义|A|" + "长" * 50 + "|" + "说" * 300 + "|1", "n": 1},
    {"raw": "含义|A|多段|说明|含|竖线|1", "n": 1},
    {"raw": "近期|A|x|y|1\nA|3|word", "n": 1},
    {"raw": "A|1|名称|说明\n", "n": 1},
]
SENSE_XF = [{"raw": "含义|A|一|说明|1", "n": 2}]
ANALYZE_XF = {"topic": "数字", "ctx": {"samples": [], "recent_hits": 0, "older_hits": 0}, "reply": "A|3|二十\nA|3|MoE\nA|2|三四"}
ANALYZE_BASE = {"samples": [{"text": "MoE 是一种架构", "date": "2026-11-01", "recent": True},
                            {"text": "RSI 指相对强弱", "date": "", "recent": False},
                            {"text": "另一段 mixture", "date": "2024-01-01", "recent": False}], "recent_hits": 7, "older_hits": 11}
ANALYZES = [
    {"topic": "MoE", "ctx": ANALYZE_BASE,
     "reply": "含义|A|混合专家|大模型架构|1,3\n含义|B|其他|别的含义|2\n近期|A\nA|3|MoE\nA|3|Mixture of Experts|混合专家\nA|2|`gating`\nB|1|RSI\nB|3|12\n"},
    {"topic": "MoE", "ctx": {"samples": [], "recent_hits": 0, "older_hits": 0}, "reply": "A|3|MoE\nA|2|专家混合"},
    {"topic": "推理成本", "ctx": ANALYZE_BASE, "reply": ""},
    {"topic": "RSI", "ctx": ANALYZE_BASE,
     "reply": "含义|A|金融|相对强弱指标|2\n含义|B|模型|别的|1,3\n近期|B\nA|3|RSI\nB|3|recursive self-improvement\nB|2|x"},
    {"topic": "多义", "ctx": ANALYZE_BASE, "reply": "含义|A|甲|说明|1\n含义|B|乙|说明|2,3\n近期|-\nA|3|甲词\nB|3|乙词"},
    {"topic": "长主题" * 12, "ctx": ANALYZE_BASE, "reply": "A|3|" + "x" * 41 + "\nA|3|y" + "\nA|2|AB|CD/EF、GH,IJ，KL;MN；OP"},
    {"topic": "估算", "ctx": {"samples": [{"text": "t", "date": "", "recent": True}] * 2 + [{"text": "t", "date": "", "recent": False}] * 3,
                           "recent_hits": 5, "older_hits": 5},
     "reply": "含义|A|甲|说明|1\n含义|B|乙|说明|2,3,4\nA|3|甲\nB|3|乙"},
]

EMOJI_TOPIC = "NEEDLEWORD"
NOTE_FILES = {
    "Spark/硅谷101/notes/a.md": "# 标题甲\nMoE 混合专家模型，MoE 很重要。GPU 与 gpus。\n" + "正文" * 50,
    "Spark/硅谷101/speech/b.md": "混合专家 mixture of experts 在 self-improvement 里。 recursive self improvement，recursive-self-improvement。",
    "Spark/Dwarkesh/notes/c.md": "没有命中的内容 🎙️ emoji 前缀，然后 MoE。\n多行\n\n文本",
    "Spark/Dwarkesh/speech/d.md": "AGENT agents agent. Agents! reagent agentic 数据中心 data centers",
    "x/e.md": "",
    "x/f.md": "GPUs GPU gpu: " * 30 + "\n" + "尾部" * 400,
    "x/g.md": "İstanbul İ GPU ǅ ß ẞ straße",
    "x/h.md": "école école ÉCOLE",
    "x/i.md": "标题里有词 推理成本 的笔记正文很短",
    "x/j.md": "😀" * 60 + "中文" * 30 + " NEEDLEWORD " + "后文" * 100,
}
NOTES = [{"path": p, "folder": os.path.dirname(p), "title": t, "date": d, "chars": len(NOTE_FILES[p]), "mtime": m} for p, t, d, m in [
    ("Spark/硅谷101/notes/a.md", "标题甲 MoE", "2026-11-19", 1795000000.0), ("Spark/硅谷101/speech/b.md", "标题乙", "2026-11-01", 0),
    ("Spark/Dwarkesh/notes/c.md", "MoE 在 Dwarkesh", "2999-01-01", 1700000000.0), ("Spark/Dwarkesh/speech/d.md", "Agents", "", 1700000000.0),
    ("x/e.md", "空", "", 0), ("x/f.md", "GPU 深度", "2000-01-01", 0), ("x/g.md", "İstanbul", "", 0), ("x/h.md", "École", "", 0),
    ("x/i.md", "推理成本 的标题", "", 0)]]
EMOJI_NOTES = [{"path": "x/j.md", "folder": "x", "title": "表情", "date": "2999-01-01", "chars": 400, "mtime": 0}]
PATH_XF = ["a\\notes\\20261119 c.md"]
SCORE_CASES = [
    {"terms": [["MoE", 3], ["混合专家", 3], ["GPU", 2], ["gpu", 1]]},
    {"terms": [["recursive self-improvement", 3], ["agent", 2], ["data center", 1], ["数据中心", 1]]},
    {"terms": [["推理成本", 3], ["emoji", 1], ["尾部", 1]]},
    {"terms": [["istanbul", 3], ["straße", 2], ["école", 3], ["ECOLE", 1]]},
    {"terms": []},
    {"terms": [["不存在的词", 3], ["nothing here", 2]]},
    {"terms": [["a.b", 3], ["c++", 2], ["(paren", 1], ["x*y", 1]]},
]
CONTEXT_CASES = [
    {"topic": "MoE"}, {"topic": "GPU"}, {"topic": "agent agents"}, {"topic": "不存在"}, {"topic": "推理成本, 标题"}, {"topic": "  MoE  "},
    {"topic": ""},
]
SCREEN_REPLY = "1|5|核心材料\n[2]|3|相关｜带全角竖线\n3 | 0 | 无关\n16|3|超出这批的编号\n0|3|零号\n4|6|分数超界\n5|2|" + "长" * 80 + "\n6|1|\n 7 | 4 | 前后空白 \n不是行\n8|2|reason|with|bars\n"
SCREEN_CASES = [
    {"topic": "MoE", "meaning": "混合专家模型", "reply": SCREEN_REPLY, "n": 20},
    {"topic": "RSI", "meaning": "", "reply": "", "n": 3},
    {"topic": "x", "meaning": "", "reply": "1|4|ok", "n": 15},
    {"topic": "中英 mixed", "meaning": "含 {brace} 的含义", "reply": "2|3|ok\n1|1|r", "n": 16},
]


def _screen_cands(n):
    return [{"path": f"Spark/s{i}/notes/n{i}.md" if i % 3 else f"n{i}.md", "title": f"标题 {i}", "date": "" if i % 2 else "2026-11-0%d" % (i % 9 + 1),
             "snippet": ("片段" * (i + 1)) if i % 4 else "s" * 300} for i in range(n)]


@pytest.fixture(scope="module")
def got():
    probe = build("topicsearch", SOURCES, _main())
    score = [dict(c, files=NOTE_FILES, notes=NOTES) for c in SCORE_CASES]
    ctxs = [dict(c, files=NOTE_FILES, notes=NOTES) for c in CONTEXT_CASES]
    screen = [dict(c, cands=_screen_cands(c["n"])) for c in SCREEN_CASES]
    return probe.run({"topics": TOPICS, "terms": TERMS, "paths": PATHS + PATH_XF, "clean": CLEAN, "decide": DECIDE, "senseRaws": SENSE_RAWS + SENSE_XF,
                      "analyze": ANALYZES + [ANALYZE_XF], "score": score, "contexts": ctxs, "screen": screen})


@pytest.fixture
def vault_dir(tmp_path):
    for p, text in NOTE_FILES.items():
        f = tmp_path / p
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    return str(tmp_path)


def _s(units):
    """Swift 交来的 UTF-16 单位 → 字符串（切在代理对中间的留着孤立代理）。"""
    return b"".join(u.to_bytes(2, "little") for u in units).decode("utf-16-le", "surrogatepass")


def _py_notes():
    return [dict(n, mtime=n["mtime"] or None) for n in NOTES]


# ---------------------------------------------------------------- 切词、路径、版本

def test_topic_tokens_match(got):
    assert got["tokens"] == [search._topic_tokens(t) for t in TOPICS]


def test_is_ascii_match(got):
    assert got["ascii"] == [search._is_ascii_term(t) for t in TERMS]


def test_speech_path_and_version_rank_match(got):
    assert got["speech"][:len(PATHS)] == [search.speech_for_episode_note(p) for p in PATHS]
    assert got["rank"][:len(PATHS)] == [search.version_rank(p) for p in PATHS]


@pytest.mark.xfail(strict=True, reason="已知差异：电脑先把反斜杠换成斜杠再拆路径，手机不换。笔记库路径在手机上都是斜杠，"
                                       "走不到；留着是为了以后手机收到 Windows 风格路径时发现")
def test_speech_path_backslash(got):
    p = PATH_XF[0]
    assert got["speech"][len(PATHS)] == search.speech_for_episode_note(p)


# ---------------------------------------------------------------- 含义行、含义取舍、检索词

def test_clean_terms_match(got):
    assert got["clean"] == [[list(x) for x in search._clean_terms([tuple(p) for p in c["pairs"]], c["topic"])] for c in CLEAN]


def test_decide_match(got):
    for c, g in zip(DECIDE, got["decide"]):
        senses = [{"key": s["key"], "label": s["label"], "est_recent": s["rec"], "est_older": s["old"]} for s in c["senses"]]
        decision, chosen, reason = search._decide(senses, {}, c["pick"])
        assert g[:2] == [decision == "ask", chosen], c
        # 有一句提示语两边字不同（见下面的 xfail），其余提示语要一样
        assert g[2] == reason.replace("你近期的检索/报告/订阅更像在关注", "你近期更像在关注"), c


@pytest.mark.xfail(strict=True, reason="已知差异：问人时给用户看的那句提示，电脑写「你近期的检索/报告/订阅更像在关注」，"
                                       "手机写「你近期更像在关注」（手机上没有检索、报告、订阅的活动记录这一项，字也没跟着改）。电脑那句是新的")
def test_decide_reason_wording(got):
    c = DECIDE[4]
    senses = [{"key": s["key"], "label": s["label"], "est_recent": s["rec"], "est_older": s["old"]} for s in c["senses"]]
    assert got["decide"][4][2] == search._decide(senses, {}, c["pick"])[2]


def test_take_sense_lines_match(got):
    for c, g in zip(SENSE_RAWS, got["takeSense"]):
        senses = {}
        rest = search._take_sense_lines(c["raw"], senses, c["n"])
        assert g["rest"].rstrip("\n") == rest.rstrip("\n"), c   # 电脑拆行不留末尾空行，手机留；只喂后面的检索词解析，不影响结果
        assert [(s["key"], s["label"], s["meaning"], s["snippets"]) for s in g["senses"]] == \
               [(senses[k]["key"], senses[k]["label"], senses[k]["meaning"], senses[k]["snippets"]) for k in sorted(senses)], c


@pytest.mark.xfail(strict=True, reason="已知差异：Swift 的 Character.isNumber 对汉字数字（一、二十、三四）也是 true，手机把它们当「纯数字」丢掉："
                                       "含义名只有「一」的含义行被当成检索词行，检索词「二十」「三四」被丢。电脑用 str.isdigit()，汉字数字不算。电脑那份是对的参照")
def test_chinese_numerals_not_treated_as_digits(got, monkeypatch):
    c = SENSE_XF[0]
    senses = {}
    rest = search._take_sense_lines(c["raw"], senses, c["n"])
    g = got["takeSense"][len(SENSE_RAWS)]
    assert g["rest"].rstrip("\n") == rest.rstrip("\n")
    # 检索词：电脑留下「二十」「三四」
    a = got["analyze"][len(ANALYZES)]
    want = [t for s in _py_analyze(ANALYZE_XF, monkeypatch)[0]["senses"] for t in s["terms"]]
    assert [tuple(t) for s in a["senses"] for t in s["terms"]] == [tuple(t) for t in want]


def _py_analyze(c, monkeypatch):
    seen = []
    monkeypatch.setattr(search.llm, "complete", lambda prompt, *a, **k: (seen.append(prompt), c["reply"])[1])
    return search.analyze_topic(c["topic"], ctx=c["ctx"]), seen[0]


def test_analyze_topic_match(got, monkeypatch):
    """同一份模型回复：含义、检索词、近期 / 较早的估数、自动选还是问人、发给模型的提示词，两边一样。"""
    for c, g in zip(ANALYZES, got["analyze"]):
        want, prompt = _py_analyze(c, monkeypatch)
        assert g["prompt"] == prompt, c["topic"]
        assert [(s["key"], s["label"], s["meaning"], s["snippets"], s["estRecent"], s["estOlder"], s["terms"]) for s in g["senses"]] == \
               [(s["key"], s["label"], s["meaning"], s["snippets"], s["est_recent"], s["est_older"], [list(t) for t in s["terms"]])
                for s in want["senses"]], c["topic"]
        assert (g["ask"], g["chosen"], g["reason"]) == (want["decision"] == "ask", want["chosen"], want["reason"]), c["topic"]


# ---------------------------------------------------------------- 全文打分、片段、上下文

# 篇幅里有表情、带组合符的字的笔记：手机数「字符」、电脑数码点，BM25 的篇幅归一化不同，分数差一点点
LENGTH_DIFFERS = {"Spark/Dwarkesh/notes/c.md", "x/g.md", "x/h.md"}


def test_score_notes_match(got, vault_dir):
    for c, g in zip(SCORE_CASES, got["score"]):
        want = search.score_notes(vault_dir, _py_notes(), [tuple(t) for t in c["terms"]])
        assert sorted(x["path"] for x in g) == sorted(w.path for w in want), c
        py = {w.path: w for w in want}
        for x in g:
            assert _s(x["snippet"]) == py[x["path"]].snippet, (c, x["path"])
            if x["path"] not in LENGTH_DIFFERS:
                assert x["score"] == pytest.approx(py[x["path"]].score, abs=0.0015), (c, x["path"])
        # 分数不同的先后一样（分数相同的先后两边都没有约定，不比）
        if not LENGTH_DIFFERS & set(py):
            assert [round(x["score"], 2) for x in g] == [round(w.score, 2) for w in want], c


@pytest.mark.xfail(strict=True, reason="已知差异：篇幅（BM25 里的 length）手机用 String.count（字符，一个表情或带组合符的字算 1），"
                                       "电脑用 len（码点）。笔记里有表情、组合符时分数差零点几，排序极少受影响；电脑那份是参照")
def test_score_notes_length_unit(got, vault_dir):
    for c, g in zip(SCORE_CASES, got["score"]):
        want = {w.path: w.score for w in search.score_notes(vault_dir, _py_notes(), [tuple(t) for t in c["terms"]])}
        for x in g:
            if x["path"] in LENGTH_DIFFERS:
                assert x["score"] == pytest.approx(want[x["path"]], abs=0.0015), (c, x["path"])


@pytest.fixture
def zone():
    old = os.environ.get("TZ")

    def use(name):
        os.environ["TZ"] = name
        time.tzset()
    yield use
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


@pytest.mark.parametrize("tz", ["Asia/Shanghai", "America/Los_Angeles"])
def test_collect_contexts_match(zone, tz, vault_dir):
    """没写日期的笔记用文件修改时间那天，按本机时区（两边都是）。"""
    zone(tz)
    probe = build("topicsearch", SOURCES, _main())
    ctxs = [dict(c, files=NOTE_FILES, notes=NOTES) for c in CONTEXT_CASES]
    got = probe.run({"contexts": ctxs}, tz=tz)["contexts"]
    for c, g in zip(ctxs, got):
        want = search.collect_contexts(vault_dir, c["topic"], _py_notes())
        assert g["recent"] == want["recent_hits"] and g["older"] == want["older_hits"], c
        assert [dict(s, text=_s(s["text"])) for s in g["samples"]] == [{k: s[k] for k in ("text", "date", "folder", "recent")} for s in want["samples"]], c


@pytest.mark.xfail(strict=True, reason="已知差异：取命中处前后的片段时，手机按 UTF-16 单位算偏移和长度（NSString），电脑按码点算。"
                                       "命中词附近有表情（每个占 2 个 UTF-16 单位）时，手机取的片段更短、起点不同，"
                                       "切在表情中间还会留下孤立的半个字符（不是合法字符串）；两边给模型看的片段不同")
def test_collect_contexts_offset_with_emoji(zone, vault_dir):
    zone("Asia/Shanghai")
    probe = build("topicsearch", SOURCES, _main())
    c = dict(topic=EMOJI_TOPIC, files=NOTE_FILES, notes=EMOJI_NOTES)
    g = probe.run({"contexts": [c]})["contexts"][0]
    want = search.collect_contexts(vault_dir, EMOJI_TOPIC, [dict(n, mtime=None) for n in EMOJI_NOTES])
    assert [_s(s["text"]) for s in g["samples"]] == [s["text"] for s in want["samples"]]


@pytest.mark.xfail(strict=True, reason="已知差异：打分用的片段也按 UTF-16 单位算偏移和长度，命中词附近有表情时跟电脑切出来的不一样（同上）")
def test_score_snippet_with_emoji(vault_dir):
    probe = build("topicsearch", SOURCES, _main())
    c = dict(files=NOTE_FILES, notes=EMOJI_NOTES, terms=[["needleword", 3]])
    g = probe.run({"score": [c]})["score"][0]
    want = search.score_notes(vault_dir, [dict(n, mtime=None) for n in EMOJI_NOTES], [("needleword", 3)])
    assert [_s(x["snippet"]) for x in g] == [w.snippet for w in want]


# ---------------------------------------------------------------- 相关度筛选

def test_screen_match(got, monkeypatch):
    for c, g in zip(SCREEN_CASES, got["screen"]):
        cands = [search.Candidate(path=x["path"], title=x["title"], date=x["date"], chars=0, snippet=x["snippet"]) for x in _screen_cands(c["n"])]
        seen = []
        monkeypatch.setattr(search.llm, "complete", lambda prompt, *a, **k: (seen.append(prompt), c["reply"])[1])
        search.screen(c["topic"], cands, meaning=c["meaning"])
        assert g["rel"] == [[x.relevance, x.reason] for x in cands], c
        assert g["prompts"] == sorted(seen), c
