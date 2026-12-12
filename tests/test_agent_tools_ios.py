"""手机智能体的本地取数、取数循环、历史过滤、智能体模型解析（apps/mobile-ios/Spark/AgentTools.swift、AgentModel.swift）。

swiftc 编 AgentTools.swift + AgentModel.swift + OrganizeRules.swift（都只用 Foundation）：
每个取数工具对一份小夹具的结果与截断；reply+tools 当要数据；历史过滤拒绝话术；
假模型跑「先查再下指令」，复现「把 DeepMind Blog 的新产品发布、新版本上线的帖子折叠起来」；模型设置的解析顺序。
静态检查：智能体对话走 LLM.Config.agent()，设置页有「智能体模型」，别的功能不走它。
"""

from swift_probe import build, needs_swiftc, swift_src

MAIN = r'''
import Foundation

func ent(_ path: String, _ title: String, _ source: String, _ date: String, tags: [String] = [], host: String = "") -> OrganizeRules.Entry {
    var e = OrganizeRules.Entry(path: path, title: title, source: source, host: host, type: "track")
    e.tags = tags; e.date = date
    return e
}
let dm = "DeepMind Blog"
var entries: [OrganizeRules.Entry] = [
    ent("信息/DeepMind Blog/a1.md", "Gemini 新产品发布：更快的模型", dm, "2026-12-10", tags: ["Gemini", "模型"]),
    ent("信息/DeepMind Blog/a2.md", "AlphaFold 新版本上线", dm, "2026-12-09", tags: ["生物"]),
    ent("信息/DeepMind Blog/a3.md", "研究论文：蛋白质结构预测的新方法", dm, "2026-12-08", tags: ["生物", "论文"]),
    ent("信息/DeepMind Blog/a4.md", "Veo 新产品发布，视频生成", dm, "2026-12-07", tags: ["视频"]),
    ent("信息/DeepMind Blog/a5.md", "Genie 新版本上线说明", dm, "2026-12-06", tags: ["模型"]),
    ent("信息/DeepMind Blog/a6.md", "我们怎么做安全评估", dm, "2026-12-05"),
    ent("信息/OpenAI Blog/b1.md", "某某新产品发布", "OpenAI Blog", "2026-12-10", tags: ["模型"]),
    ent("信息/OpenAI Blog/b2.md", "某某新版本上线", "OpenAI Blog", "2026-12-04"),
]
let sources: [AgentToolData.Source] = [
    .init(rel: "信息/DeepMind Blog", name: dm, kind: "信息", count: 6),
    .init(rel: "信息/OpenAI Blog", name: "OpenAI Blog", kind: "信息", count: 2),
]
let small = AgentToolData(entries: entries, sources: sources)
var big = entries
for i in 0..<150 { big.append(ent(String(format: "信息/Big/c%03d.md", i), "批量文章 \(i)   带空白", "Big", "2026-11-\(String(format: "%02d", 1 + i % 28))", tags: ["批量"])) }
let large = AgentToolData(entries: big, sources: sources)

func j(_ o: Any) -> String { String(data: try! JSONSerialization.data(withJSONObject: o, options: [.sortedKeys]), encoding: .utf8)! }
func run(_ name: Any?, _ args: Any?, _ d: AgentToolData = small) -> String { AgentTools.run(name, args, d).text }
let dmWhere: [String: Any] = ["where": ["source_contains": "DeepMind"]]

var out: [String: Any] = [:]
out["sources"] = run("list_sources", nil)
out["sourcesStatus"] = AgentTools.run("list_sources", [:], small).status
out["articles"] = run("list_articles", dmWhere)
out["articlesTitle"] = run("list_articles", ["where": ["title_contains": "新版本上线"]])
out["articlesDate"] = run("list_articles", ["where": ["date_from": "2026-12-09", "date_to": "2026-12-10"]])
out["articlesTag"] = run("list_articles", ["where": ["has_tag": "生物"]])
out["articlesAll"] = run("list_articles", [:])
out["articlesBig"] = run("list_articles", ["where": ["source_contains": "Big"]], large)
out["count"] = run("count", ["where": ["title_contains": "新产品发布"]])
out["countAll"] = run("count", nil)
out["countBig"] = run("count", ["where": ["source_contains": "Big"]], large)
out["tags"] = run("list_tags", nil)
out["unknownTool"] = run("read_bogus", [:])
out["noName"] = run(nil, [:])
out["badArg"] = run("count", ["path": "x"])
out["badArgNone"] = run("list_tags", ["where": [:]])
out["badWhere"] = run("list_articles", ["where": ["bogus": 1]])
out["badWhereType"] = run("count", ["where": "x"])
out["argsNotObject"] = run("count", [1, 2])

// 一轮多个工具、预算
var budget = 100
let rr = AgentTools.runRound([["name": "list_articles", "args": [:]], ["name": "count", "args": [:]], "junk"], small, budget: &budget)
out["roundText"] = rr.text
out["roundStatus"] = rr.status
out["roundBudgetLeft"] = budget
var tiny = 40
let rt = AgentTools.runRound([["name": "list_articles", "args": [:]], ["name": "count", "args": [:]]], small, budget: &tiny)
out["tinyText"] = rt.text
out["tinyLeft"] = tiny
var b9 = 100000
out["callsCap"] = AgentTools.runRound(Array(repeating: ["name": "count", "args": [:]] as [String: Any], count: 12), small, budget: &b9).text.components(separatedBy: "命中").count - 1

// 解析：要数据
let reqs: [String] = [
    #"{"tools": [{"name": "count", "args": {}}]}"#,
    #"{"reply": "好的，我先查一下", "tools": [{"name": "list_articles", "args": {}}]}"#,
    #"{"reply": "好", "plans": [], "tools": [{"name": "count"}]}"#,
    "```json\n{\"tools\": [{\"name\": \"list_tags\"}]}\n```",
    #"{"reply": "好", "plans": [{"action": "query", "where": {}}], "tools": [{"name": "count"}]}"#,
    #"{"reply": "只有回复", "plans": []}"#,
    #"{"tools": []}"#,
    #"{"tools": "count"}"#,
    "我先查一下 {\"tools\": [{\"name\": \"count\"}]}",
    "不是 JSON",
]
out["requests"] = reqs.map { AgentTools.request($0)?.count ?? -1 }

// 历史过滤
let hist: [(user: Bool, text: String)] = [
    (true, "把图标重新设计"), (false, "这个我做不了。没有这个操作。暂时没有替代办法。"), (true, "再试一次"),
    (false, "  \n这个我做不了。又拒了"), (false, "好，给了 3 张卡片"), (true, "这个我做不了其实是用户说的"),
]
let kept = AgentHistory.trimmed(hist)
out["history"] = kept.map { ($0.user ? "u:" : "a:") + $0.text }
out["refusalSkip"] = [AgentHistory.skipsRefusal(user: false, text: "这个我做不了。"), AgentHistory.skipsRefusal(user: true, text: "这个我做不了。"), AgentHistory.skipsRefusal(user: false, text: "好。这个我做不了")]
let longHist: [(user: Bool, text: String)] = (0..<10).map { (user: $0 % 2 == 0, text: String(repeating: "字", count: 900) + "\($0)") }
let lk = AgentHistory.trimmed(longHist, limit: 8000 - AgentTools.minRoom)
out["longHistory"] = ["n": lk.count, "chars": lk.reduce(0) { $0 + $1.text.count }, "last": lk.last!.text.suffix(1).description]
out["capHistory"] = AgentHistory.trimmed((0..<30).map { (user: true, text: "m\($0)") }).count
out["onlyRefusal"] = AgentHistory.trimmed([(user: false, text: "这个我做不了。")]).count

// 多轮循环：用户的例子
actor Counter { var n = 0; var prompts: [String] = []; func hit(_ p: String) { n += 1; prompts.append(p) } }
let counter = Counter()
func fakeDeepMind(_ prompt: String) async throws -> String {
    await counter.hit(prompt)
    guard let data = prompt.components(separatedBy: "你要的数据（只用于这一句，不会存档）：").dropFirst().first else {
        // 没数据：模型看不到标题。reply 带 tools（小模型常见写法）
        return #"{"reply": "好的，我先查一下 DeepMind Blog 的文章", "tools": [{"name": "list_articles", "args": {"where": {"source_contains": "DeepMind"}}}]}"#
    }
    var plans: [[String: Any]] = []
    for kw in ["新产品发布", "新版本上线"] where data.contains(kw) {
        plans.append(["action": "fold", "name": "DeepMind \(kw)", "where": ["source_contains": "DeepMind", "title_contains": kw]])
    }
    return j(["reply": "好，把这两类帖子各折叠成一组。", "plans": plans])
}
var statuses: [String] = []
let o = try await AgentLoop.run(prompt: "提示词", budget: 6000, data: small, ask: fakeDeepMind, status: { statuses.append($0 ?? "nil") })
let parsed = try OrganizePlan.parse(o.answer)
var cards: [[String: Any]] = []
for raw in parsed.plans {
    let plan = try OrganizePlan.validate(raw)
    let hit = entries.filter { OrganizeRules.match($0, plan["where"] as! [String: Any]) }.map(\.title)
    cards.append(["name": plan["name"] as! String, "hits": hit])
}
out["deepmind"] = ["rounds": o.rounds, "asks": await counter.n, "cards": cards, "reply": parsed.reply, "statuses": statuses,
                   "secondPromptHasTitle": (await counter.prompts.last ?? "").contains("AlphaFold 新版本上线"),
                   "secondPromptHasOther": (await counter.prompts.last ?? "").contains("某某新产品发布"),
                   "firstPromptHasData": (await counter.prompts.first ?? "").contains("你要的数据")]

// 没有 tools：一次就返回，行为不变
let c2 = Counter()
let o2 = try await AgentLoop.run(prompt: "p", budget: 100, data: small, ask: { _ in await c2.hit("x"); return #"{"reply": "有 3 篇", "plans": []}"# })
out["noTools"] = ["rounds": o2.rounds, "asks": await c2.n, "answer": o2.answer]

// 一直要数据：最多 3 轮，第 3 轮后提示不能再要
let c3 = Counter()
let o3 = try await AgentLoop.run(prompt: "p", budget: 100000, data: small, ask: { p in await c3.hit(p); return #"{"tools": [{"name": "count"}]}"# })
out["always"] = ["rounds": o3.rounds, "asks": await c3.n, "lastWarn": (await c3.prompts.last!).contains("不能再要数据了。"),
                 "firstWarn": (await c3.prompts[1]).contains("不能再要数据了。"), "answerIsRequest": AgentTools.request(o3.answer) != nil]

// 工具读错：模型能看到原因，下一轮照样问
let c4 = Counter()
let o4 = try await AgentLoop.run(prompt: "p", budget: 1000, data: small, ask: { p in
    await c4.hit(p)
    return p.contains("你要的数据") ? #"{"reply": "条件写错了，换个说法", "plans": []}"# : #"{"tools": [{"name": "list_articles", "args": {"where": {"bogus": 1}}}]}"#
})
out["badTool"] = ["asks": await c4.n, "seen": (await c4.prompts.last!).contains("list_articles 没成功：不认识的条件：bogus"), "answer": o4.answer]

// 取消：ask 抛 CancellationError 原样往外抛，状态收起
var st5: [String] = []
var cancelled = false
do {
    _ = try await AgentLoop.run(prompt: "p", budget: 1000, data: small, ask: { p in
        if p.contains("你要的数据") { throw CancellationError() }
        return #"{"tools": [{"name": "count"}]}"#
    }, status: { st5.append($0 ?? "nil") })
} catch is CancellationError { cancelled = true }
out["cancel"] = ["cancelled": cancelled, "statuses": st5]

// 智能体模型解析顺序
func pick(_ p: String, _ m: String, _ g: String?, _ keys: Set<String>) -> Any {
    guard let c = AgentModel.choose(provider: p, model: m, globalProvider: g, hasKey: { keys.contains($0) }) else { return NSNull() }
    return [c.provider, c.model ?? "<自己的>"]
}
out["model"] = [
    pick("", "", nil, ["openrouter"]),                 // 默认档
    pick("", "", "anthropic", ["anthropic"]),          // 没有 OpenRouter key：退回全局（nil）
    pick("", "", nil, []),                             // 什么 key 都没有
    pick("anthropic", "", "openrouter", ["anthropic", "openrouter"]),   // 只填哪家：用那家自己的模型
    pick("", "qwen/qwen4-max", "openrouter", ["openrouter"]),           // 只填模型：全局那家
    pick("", "x", nil, ["anthropic"]),                 // 只填模型、没有全局：当作 anthropic
    pick("openrouter", " moonshotai/kimi-k2.6 ", "anthropic", ["openrouter", "anthropic"]),
    pick("openrouter", "m", "anthropic", ["anthropic"]),   // 选中的那家没 key：退回全局
    pick("  ", "  ", nil, ["openrouter"]),             // 空白当没填
]
out["modelDefaults"] = [AgentModel.defaultProvider, AgentModel.defaultModel, AgentModel.providerKey, AgentModel.modelKey]
print(j(out))
'''


def _o():
    return build("agent_tools", ["Spark/AgentTools.swift", "Spark/AgentModel.swift", "Spark/OrganizeRules.swift"], MAIN).run({})


def _lines(s):
    return s.split("\n")


@needs_swiftc
def test_list_sources():
    o = _o()
    assert _lines(o["sources"]) == ["共 2 个来源", "信息/DeepMind Blog | DeepMind Blog | 信息 | 6", "信息/OpenAI Blog | OpenAI Blog | 信息 | 2"]
    assert o["sourcesStatus"] == "正在查来源…"


@needs_swiftc
def test_list_articles_新到旧_字段():
    o = _o()
    l = _lines(o["articles"])
    assert l[0] == "共 6 篇"
    assert l[1] == "信息/DeepMind Blog/a1.md | Gemini 新产品发布：更快的模型 | DeepMind Blog | 2026-12-10"
    assert [x.split(" | ")[0].rsplit("/", 1)[1] for x in l[1:]] == ["a1.md", "a2.md", "a3.md", "a4.md", "a5.md", "a6.md"]
    assert _lines(o["articlesTitle"])[0] == "共 3 篇"
    assert "AlphaFold 新版本上线" in o["articlesTitle"] and "某某新版本上线" in o["articlesTitle"]
    # 同一天按路径：a1 和 b1 都是 12-10
    assert [x.split(" | ")[0] for x in _lines(o["articlesDate"])[1:]] == ["信息/DeepMind Blog/a1.md", "信息/OpenAI Blog/b1.md", "信息/DeepMind Blog/a2.md"]
    assert _lines(o["articlesTag"])[0] == "共 2 篇"
    assert _lines(o["articlesAll"])[0] == "共 8 篇"


@needs_swiftc
def test_list_articles_超上限截断():
    o = _o()
    l = _lines(o["articlesBig"])
    assert l[0] == "共 150 篇（已截断，只列前 120）"
    assert len(l) == 121
    assert "批量文章" in l[1] and "  " not in l[1]      # 标题里的连续空白压成一个
    assert o["countBig"] == "命中 150 篇"


@needs_swiftc
def test_count_list_tags():
    o = _o()
    assert o["count"] == "命中 3 篇"
    assert o["countAll"] == "命中 8 篇"
    rows = [x.split(" | ") for x in _lines(o["tags"])[1:]]
    assert rows[0] == ["模型", "3 篇"] and rows[1] == ["生物", "2 篇"]
    assert [r[1] for r in rows] == sorted((r[1] for r in rows), reverse=True)
    assert len(rows) == 5 and _lines(o["tags"])[0] == "共 5 个标签"


@needs_swiftc
def test_参数和条件错_给可读原因():
    o = _o()
    assert o["unknownTool"].startswith("没有「read_bogus」这个工具。可用：count、list_articles、list_sources、list_tags、read_front、read_note、read_section")
    assert o["noName"].startswith("没有「")
    assert o["badArg"] == "count 的参数只能有：where"
    assert o["badArgNone"] == "list_tags 的参数只能有：（没有参数）"
    assert o["badWhere"] == "list_articles 没成功：不认识的条件：bogus"
    assert o["badWhereType"] == "count 没成功：where 要是一个对象"
    assert o["argsNotObject"].startswith("count 的参数只能有")


@needs_swiftc
def test_一轮多个工具_预算_上限():
    o = _o()
    assert o["roundText"].startswith("[1] list_articles：\n共 8 篇")
    assert "[2] count：\n" in o["roundText"] and "[3] " in o["roundText"]
    assert o["roundStatus"] == ["正在查文章…", "正在数篇数…"]
    assert o["tinyText"].startswith("[1] list_articles：\n共 8 篇") and "（数据太多，后面没给）" in o["tinyText"]
    assert o["tinyLeft"] == 0
    assert o["callsCap"] == 8


@needs_swiftc
def test_解析_reply带tools当要数据():
    o = _o()
    assert o["requests"] == [1, 1, 1, 1, -1, -1, -1, -1, -1, -1]


@needs_swiftc
def test_历史过滤拒绝话术():
    o = _o()
    assert o["history"] == ["u:把图标重新设计", "u:再试一次", "a:好，给了 3 张卡片", "u:这个我做不了其实是用户说的"]
    assert o["refusalSkip"] == [True, False, False]
    assert o["longHistory"]["n"] <= 6 and o["longHistory"]["chars"] <= 6000 and o["longHistory"]["last"] == "9"
    assert o["capHistory"] == 20
    assert o["onlyRefusal"] == 0


@needs_swiftc
def test_验收例子_deepmind_先查再折叠():
    d = _o()["deepmind"]
    assert d["rounds"] == 1 and d["asks"] == 2 and d["firstPromptHasData"] is False
    assert d["secondPromptHasTitle"] and not d["secondPromptHasOther"]      # 只给了 DeepMind Blog 的标题
    assert [c["name"] for c in d["cards"]] == ["DeepMind 新产品发布", "DeepMind 新版本上线"]
    assert sorted(d["cards"][0]["hits"]) == ["Gemini 新产品发布：更快的模型", "Veo 新产品发布，视频生成"]
    assert sorted(d["cards"][1]["hits"]) == ["AlphaFold 新版本上线", "Genie 新版本上线说明"]
    assert d["reply"] == "好，把这两类帖子各折叠成一组。"            # 「我先查一下」那句 reply 没有当最终回复
    assert d["statuses"] == ["正在查文章…", "nil", "nil"] or d["statuses"][0] == "正在查文章…" and d["statuses"][-1] == "nil"


@needs_swiftc
def test_循环_没有tools不变_最多三轮_错误可见_取消():
    o = _o()
    assert o["noTools"] == {"rounds": 0, "asks": 1, "answer": '{"reply": "有 3 篇", "plans": []}'}
    a = o["always"]
    assert a["rounds"] == 3 and a["asks"] == 4 and a["lastWarn"] is True and a["firstWarn"] is False and a["answerIsRequest"] is True
    assert o["badTool"]["seen"] is True and o["badTool"]["asks"] == 2
    assert o["cancel"]["cancelled"] is True and o["cancel"]["statuses"][-1] == "nil"


@needs_swiftc
def test_智能体模型_解析顺序():
    o = _o()
    n = None
    assert o["model"] == [
        ["openrouter", "google/gemini-3.8-flash"], n, n,
        ["anthropic", "<自己的>"], ["openrouter", "qwen/qwen4-max"], ["anthropic", "x"],
        ["openrouter", "moonshotai/kimi-k2.6"], n, ["openrouter", "google/gemini-3.8-flash"],
    ]
    assert o["modelDefaults"] == ["openrouter", "google/gemini-3.8-flash", "llm.agent.provider", "llm.agent.model"]


# ---------------------------------------------------------------- 文本检查

def test_默认模型跟电脑一致():
    import re
    from pathlib import Path
    from core import settings
    s = swift_src("Spark/AgentModel.swift")
    assert f'defaultProvider = "{settings.AGENT_DEFAULT_BACKEND}"' in s
    assert f'defaultModel = "{settings.AGENT_DEFAULT_MODEL}"' in s
    assert settings.AGENT_DEFAULT_MODEL in swift_src("Spark/LLM.swift")      # 默认模型在设置页的备选里
    tools = swift_src("Spark/AgentTools.swift")
    from core.agent_ops import tools as py
    assert f"listMax = {py.LIST_MAX}" in tools and f"rounds = {py.TOOL_ROUNDS}" in tools
    assert f"minRoom = {py.TOOL_MIN}" in tools and f"resultMax = {py.RESULT_MAX}" in tools
    # 名字：手机这批有的四个，电脑都有
    for n in re.findall(r'"(\w+)": \[', tools[tools.index("fields:"):][:200]):
        assert n in py.names()


def test_智能体对话走智能体模型_别的功能不变():
    chat = swift_src("Spark/AgentChat.swift")
    assert "LLM.Config.agent()" in chat and "LLM.Config.load()" not in chat
    llm = swift_src("Spark/LLM.swift")
    assert "static func agent() -> Config?" in llm and "AgentModel.choose(" in llm
    # 只有智能体用 agent()，摘要等功能仍然走 load()
    import glob, os
    users = [os.path.basename(f) for f in glob.glob(os.path.join(os.path.dirname(__file__), "..", "apps", "mobile-ios", "**", "*.swift"), recursive=True)
             if "Config.agent()" in open(f, encoding="utf-8").read()]
    assert users == ["AgentChat.swift"]
    settings = swift_src("Spark/ModelSettingsView.swift")
    assert "智能体模型" in settings and "AgentModel.providerKey" in settings and "AgentModel.modelKey" in settings


def test_提示词_取数说明_无套话():
    tools = swift_src("Spark/AgentTools.swift")
    for n in ("list_sources", "list_articles", "count", "list_tags", "最多要 3 轮", "最多 120 篇"):
        assert n in tools
    chat = swift_src("Spark/AgentChat.swift")
    for bad in ("作者认为", "这篇文章", "播客里"):
        assert bad not in tools[tools.index("promptText"):tools.index("struct Result")]
    assert "toolStatus" in chat and "AgentLoop.run(" in chat and "AgentHistory.trimmed(" in chat
