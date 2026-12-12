import Foundation

/// 智能体的取数工具（手机本地、只读、不联网）：对应电脑 core/agent_ops/tools.py。
/// 模型先要数据（回 {"tools": [...]}），手机在本机算好，把结果接在提示词后面再问一次，直到模型给出指令或回复。
/// 这一批有四个：list_sources、list_articles、count、list_tags。电脑还有读文件头、读小节、读备注三个，这一批没做。
/// 取数工具不写任何东西，写入动作（fold、add_tag 等）在 AgentOps / OrganizePlan，两边分开。
/// 只用 Foundation 和 OrganizeRules.swift，tests/test_agent_tools_ios.py 用 swiftc 单独编出来跑。

/// 取数用的本机数据（调用方从 OrganizeStore 拷一份）
struct AgentToolData {
    struct Source { let rel: String; let name: String; let kind: String; let count: Int }
    /// 整理用的完整条目（带标签、日期）；类型空的（随手记、报告、简报）调用方先去掉
    var entries: [OrganizeRules.Entry] = []
    var sources: [Source] = []
    /// 标签别名 → 正式标签（has_tag、lacks_tag 用）
    var resolve: (String) -> String = { OrganizeRules.strip($0) }
}

enum AgentTools {
    /// 列表最多几条（同电脑 LIST_MAX）
    static let listMax = 120
    static let titleMax = 60
    static let sourceMax = 30
    /// 一句话最多要几轮数据（同电脑 TOOL_ROUNDS）
    static let rounds = 3
    /// 一轮最多处理几个工具调用（同电脑 calls[:8]）
    static let callsMax = 8
    /// 给取数结果至少留的字数（同电脑 TOOL_MIN）
    static let minRoom = 2000
    /// 没有预算时的默认总量（同电脑 RESULT_MAX）
    static let resultMax = 6000
    static let names = ["count", "list_articles", "list_sources", "list_tags"]
    private static let fields: [String: [String]] = ["list_sources": [], "list_articles": ["where"], "count": ["where"], "list_tags": []]

    /// 提示词里的取数工具说明（照电脑提示词的写法；read_* 三个这一批没有，不写）
    static let promptText = """
    要先看数据再决定时，这一轮可以只回：{"tools": [{"name": "工具名", "args": {…}}, …]}（不带 reply 和 plans）。手机跑完把结果给你，你再回最终的 JSON。一句话里最多要 3 轮。工具都只读，查的是手机上的文章清单：
      list_sources（来源清单）、list_articles（args: where；最多 120 篇，每篇给路径、标题、来源、日期）、count（args: where；只数篇数）、list_tags（标签清单）。
      要按标题挑文章（比如「新产品发布」「新版本上线」这类帖子）时，先用 list_articles 看标题，再写条件。没有读正文的工具：按正文内容筛的事做不了。
    """

    struct Result: Equatable {
        var text: String
        /// 取数时对话里显示的一句（查完收起）
        var status: String
    }

    // MARK: 工具

    private static func one(_ s: String, _ n: Int) -> String {
        let t = OrganizeRules.strip(OrganizeRules.squashSpace(s))
        let u = OrganizeRules.scalars(t)
        return u.count <= n ? t : OrganizeRules.string(u.prefix(n - 1)) + "…"
    }

    /// 同电脑 _listing：第一行写总数，超过 listMax 写明已截断
    static func listing(_ rows: [[String]], what: String) -> String {
        var out = ["共 \(rows.count) \(what)" + (rows.count > listMax ? "（已截断，只列前 \(listMax)）" : "")]
        for r in rows.prefix(listMax) { out.append(r.filter { !$0.isEmpty }.joined(separator: " | ")) }
        return out.joined(separator: "\n")
    }

    /// 筛出命中的文章：新到旧，同一天按路径（同电脑 _hits）
    static func hits(_ data: AgentToolData, _ w: [String: Any]) -> [OrganizeRules.Entry] {
        data.entries.filter { OrganizeRules.match($0, w, resolve: data.resolve) }
            .sorted { a, b in
                let da = OrganizeRules.string(OrganizeRules.scalars(a.date).prefix(10)), db = OrganizeRules.string(OrganizeRules.scalars(b.date).prefix(10))
                if !OrganizeRules.same(da, db) { return OrganizeRules.less(db, da) }
                return OrganizeRules.less(a.path, b.path)
            }
    }

    private static func whereArg(_ args: [String: Any]) throws -> [String: Any] {
        try OrganizeRules.normalizedWhere(args["where"], action: "query")
    }

    /// 跑一个工具。参数不对、条件写错：text 里写原因（不抛错，模型能看到，手机上也能读）
    static func run(_ name: Any?, _ args: Any?, _ data: AgentToolData) -> Result {
        guard let n = name as? String, let allowed = fields[n] else {
            return Result(text: "没有「\(one(name as? String ?? OrganizeRules.pyStr(name), 40))」这个工具。可用：\(names.joined(separator: "、"))", status: "")
        }
        let a = args == nil || args is NSNull ? [:] : (args as? [String: Any])
        guard let a, a.keys.allSatisfy({ allowed.contains($0) }) else {
            return Result(text: "\(n) 的参数只能有：\(allowed.isEmpty ? "（没有参数）" : allowed.joined(separator: "、"))", status: "")
        }
        do {
            switch n {
            case "list_sources":
                let rows = data.sources.map { [$0.rel, $0.name, $0.kind, String($0.count)] }
                return Result(text: listing(rows, what: "个来源"), status: "正在查来源…")
            case "list_articles":
                let w = try whereArg(a)
                let rows = hits(data, w).map { [$0.path, one($0.title, titleMax), one($0.source, sourceMax), $0.date] }
                return Result(text: listing(rows, what: "篇"), status: "正在查文章…")
            case "count":
                return Result(text: "命中 \(hits(data, try whereArg(a)).count) 篇", status: "正在数篇数…")
            default:
                var counts: [String: Int] = [:]
                for e in data.entries { for t in Set(e.tags) { counts[t, default: 0] += 1 } }
                let rows = counts.sorted { $0.value != $1.value ? $0.value > $1.value : OrganizeRules.less($0.key, $1.key) }
                    .map { [$0.key, "\($0.value) 篇"] }
                return Result(text: listing(rows, what: "个标签"), status: "正在查标签…")
            }
        } catch let e as OrganizeRules.Failure {
            return Result(text: "\(n) 没成功：\(e.message)", status: "")
        } catch {
            return Result(text: "\(n) 没成功：\(error)", status: "")
        }
    }

    /// 一轮里模型要的几个工具：(合并文字, 要显示的状态句)。budget 是这一句话所有轮合计还能给多少字，用一点扣一点
    static func runRound(_ calls: [Any], _ data: AgentToolData, budget: inout Int) -> (text: String, status: [String]) {
        var parts: [String] = [], status: [String] = []
        for (i, c) in calls.prefix(callsMax).enumerated() {
            let d = c as? [String: Any] ?? [:]
            let r = run(d["name"], d["args"], data)
            var text = String(r.text.prefix(max(0, budget)))
            if text.count < r.text.count { text += "\n（数据太多，后面没给）" }
            budget = max(0, budget - text.count)
            parts.append("[\(i + 1)] \(OrganizeRules.pyStr(d["name"]))：\n\(text)")
            if !r.status.isEmpty && !status.contains(r.status) { status.append(r.status) }
        }
        return (parts.joined(separator: "\n\n"), status)
    }

    // MARK: 模型回复里的取数请求

    /// 模型这一轮是不是在要数据（同电脑 _tool_request）：回复是 JSON 对象，有非空的 tools、没有 plans 就是。
    /// reply 和 tools 写在一起（「好的，我先查一下」）也算，reply 丢掉。不是返回 nil（走正常解析）
    static func request(_ answer: String) -> [Any]? {
        var s = OrganizeRules.strip(answer)
        if let re = try? NSRegularExpression(pattern: "\\A```(?:json)?[ \\t]*\\n(.*)\\n[ \\t]*```\\z", options: [.dotMatchesLineSeparators]),
           let m = re.firstMatch(in: s, range: NSRange(s.startIndex..., in: s)), let r = Range(m.range(at: 1), in: s) {
            s = OrganizeRules.strip(String(s[r]))
        }
        guard OrganizeRules.hasPrefix(s, "{"), OrganizeRules.hasSuffix(s, "}"), OrganizePlan.strictJSON(s),
              let obj = (try? JSONSerialization.jsonObject(with: Data(s.utf8))) as? [String: Any],
              let tools = obj["tools"] as? [Any], !tools.isEmpty, OrganizePlan.empty(obj["plans"]) else { return nil }
        return tools
    }
}

/// 对话历史带进提示词前的整理
enum AgentHistory {
    static let messages = 20
    static let chars = 8000
    static let messageChars = 2000

    /// 以「这个我做不了」开头的智能体回复不带进提示词（同电脑 d2827b8）：小模型会照着自己上一句拒绝再拒一次。用户的话照旧
    static func skipsRefusal(user: Bool, text: String) -> Bool {
        !user && OrganizeRules.hasPrefix(OrganizeRules.strip(text), "这个我做不了")
    }

    /// 过滤拒绝话术，每条最多 messageChars 字，最多 messages 条、合计 limit 字（超出截掉最早的，至少留最后一条）
    static func trimmed(_ history: [(user: Bool, text: String)], limit: Int = chars) -> [(user: Bool, text: String)] {
        var msgs = history.filter { !skipsRefusal(user: $0.user, text: $0.text) }.suffix(messages)
            .map { (user: $0.user, text: String($0.text.prefix(messageChars))) }
        while msgs.count > 1 && msgs.reduce(0, { $0 + $1.text.count }) > limit { msgs.removeFirst() }
        return msgs
    }
}

/// 先查再下指令的多轮循环（同电脑 tag_organize.chat 里的取数轮）
enum AgentLoop {
    struct Outcome { var answer: String; var rounds: Int }

    /// prompt 是不带数据的提示词，budget 是数据合计能给的字数。每轮：模型回的是取数请求就本机跑、接在提示词后面再问；
    /// 不是就返回。ask 抛的错（含取消）原样往外抛。status 在取数时给一句话，取完传 nil
    static func run(prompt: String, budget: Int, data: AgentToolData, ask: (String) async throws -> String,
                    status: (String?) -> Void = { _ in }) async throws -> Outcome {
        var prompt = prompt, budget = budget
        var answer = try await ask(prompt)
        var used = 0
        for round in 0..<AgentTools.rounds {
            guard let calls = AgentTools.request(answer) else { break }
            used += 1
            let r = AgentTools.runRound(calls, data, budget: &budget)
            status(r.status.joined(separator: "、").isEmpty ? "正在查数据…" : r.status.joined(separator: "、"))
            prompt += "\n\n你要的数据（只用于这一句，不会存档）：\n" + r.text +
                "\n\n请据此回最终的 JSON（带 reply 和 plans）。" + (round + 1 < AgentTools.rounds ? "" : "不能再要数据了。")
            defer { status(nil) }
            answer = try await ask(prompt)
        }
        status(nil)
        return Outcome(answer: answer, rounds: used)
    }
}
