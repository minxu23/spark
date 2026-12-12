import Foundation

/// 智能体的取数工具（手机本地、只读、不联网）：对应电脑 core/agent_ops/tools.py。
/// 模型先要数据（回 {"tools": [...]}），手机在本机算好，把结果接在提示词后面再问一次，直到模型给出指令或回复。
/// 七个，同电脑：list_sources、list_articles、count、list_tags、read_front、read_section、read_note。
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
    /// 读一篇的全文（路径相对 Spark/，已经查过合法）。读不到是 nil。调用方用手机的笔记库（Vault.localText，含还没交给电脑的修改）
    var readFile: (String) -> String? = { _ in nil }
    /// 备注：kind 是 "path" 或 "source"，path 是文章或来源的路径。找不到这个目标是 nil，没有备注是 ""
    var note: (String, String) -> String? = { _, _ in nil }
    /// list_articles 列出的一篇有没有备注
    var hasNote: (OrganizeRules.Entry) -> Bool = { _ in false }
    /// 这一句话里已经读了几节（read_section 一句话最多 5 次，跨轮累计）
    let state = AgentToolState()
}

final class AgentToolState { var sectionCalls = 0 }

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
    static let frontValueMax = 300
    static let sectionMax = 1500
    static let sectionCalls = 5
    static let noteMax = 2000
    static let names = ["count", "list_articles", "list_sources", "list_tags", "read_front", "read_note", "read_section"]
    private static let fields: [String: [String]] = ["list_sources": [], "list_articles": ["where"], "count": ["where"], "list_tags": [],
                                                    "read_front": ["path"], "read_section": ["path", "heading"], "read_note": ["target"]]

    /// 提示词里的取数工具说明（照电脑提示词的写法）
    static let promptText = """
    要先看数据再决定时，这一轮可以只回：{"tools": [{"name": "工具名", "args": {…}}, …]}（不带 reply 和 plans）。手机跑完把结果给你，你再回最终的 JSON。一句话里最多要 3 轮。工具都只读，查的是手机上的笔记库：
      list_sources（来源清单）、list_articles（args: where；最多 120 篇，每篇给路径、标题、来源、日期，有备注的标出来）、count（args: where；只数篇数）、list_tags、
      read_front（args: path；文件头，每项最多 300 字）、read_section（args: path, heading；读文章里一个二级标题下的一节，最多 1500 字，一句话最多 5 次，标题要一字不差，保险箱里的文章读不了）、read_note（args: target，写法同 set_note 的 target）。
      要按标题挑文章（比如「新产品发布」「新版本上线」这类帖子）时，先用 list_articles 看标题，再写条件。要按内容判断时，先读文件头或某一节再决定。
      取回来的原文只用来回答这一句，不会存档，也不要在 reply 里整段照抄。
    """

    struct Result: Equatable {
        var text: String
        /// 取数时对话里显示的一句（查完收起）
        var status: String
    }

    // MARK: 读文件（同电脑 tools._read_file、_sections 等）

    /// 路径合法：相对 Spark/、不含点开头的段、不在保险箱里、是 .md。不合格 nil（同 writer.safe_path 的纯路径部分）
    static func safeRel(_ raw: Any?) -> String? {
        guard let s = raw as? String, !OrganizeRules.strip(s).isEmpty else { return nil }
        let parts = OrganizeRules.strip(s).replacingOccurrences(of: "\\", with: "/").split(separator: "/").map(String.init)
        guard !parts.isEmpty, !parts.contains(where: { $0.hasPrefix(".") }),
              parts[0].precomposedStringWithCanonicalMapping != "保险箱"  /* 同 PathRules.vaultDirName；这个文件要能单独编 */,
              OrganizeRules.hasSuffix(parts.joined(separator: "/"), ".md") else { return nil }
        return parts.joined(separator: "/")
    }

    struct ToolError: Error { let message: String }

    private static func file(_ path: Any?, _ d: AgentToolData) throws -> (rel: String, text: String) {
        guard let p = path as? String, !OrganizeRules.strip(p).isEmpty else { throw ToolError(message: "path 要是文章路径") }
        guard let rel = safeRel(p) else { throw ToolError(message: "这篇读不了（不存在、在保险箱里或不是文章）") }
        guard let text = d.readFile(rel) else { throw ToolError(message: "这篇读不出来（手机上没有这个文件，或读不了）") }
        return (rel, text)
    }

    /// 文件头：按出现顺序的 (键, 值)；值是 JSON 字符串的还原（同 clips.frontmatter）。重复的键留第一次的位置、最后的值
    static func frontmatter(_ text: String) -> [(String, String)] {
        guard text.hasPrefix("---\n"), let end = text.range(of: "\n---\n", range: text.index(text.startIndex, offsetBy: 4)..<text.endIndex) else { return [] }
        var out: [(String, String)] = []
        for line in text[text.index(text.startIndex, offsetBy: 4)..<end.lowerBound].split(whereSeparator: { $0 == "\n" || $0 == "\r" }) {
            guard let c = line.firstIndex(of: ":") else { continue }
            let k = OrganizeRules.strip(String(line[..<c]))
            var v = OrganizeRules.strip(String(line[line.index(after: c)...]))
            if v.hasPrefix("\""), let data = v.data(using: .utf8),
               let s = try? JSONSerialization.jsonObject(with: data, options: .fragmentsAllowed) as? String { v = s }
            if let i = out.firstIndex(where: { $0.0 == k }) { out[i].1 = v } else { out.append((k, v)) }
        }
        return out
    }

    private static func title(_ text: String, _ rel: String) -> String {
        if let t = frontmatter(text).first(where: { $0.0 == "title" })?.1, !OrganizeRules.strip(t).isEmpty { return t }
        return (rel as NSString).lastPathComponent
    }

    /// 只认两个井号的小节，跳过代码块：[(标题, 起行, 止行)]（同 _sections）
    static func sections(_ text: String) -> [(name: String, from: Int, to: Int)] {
        let lines = text.components(separatedBy: "\n")
        var out: [(String, Int, Int)] = [], cur: (String, Int)?, inCode = false
        for (i, ln) in lines.enumerated() {
            if ln.drop(while: { $0 == " " || $0 == "\t" }).hasPrefix("```") { inCode.toggle() }
            if !inCode && (ln.hasPrefix("# ") || ln.hasPrefix("## ")) {
                if let c = cur { out.append((c.0, c.1, i)) }
                cur = ln.hasPrefix("## ") ? (OrganizeRules.strip(String(ln.dropFirst(3))), i + 1) : nil
            }
        }
        if let c = cur { out.append((c.0, c.1, lines.count)) }
        return out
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
                let rows = hits(data, w).enumerated().map { i, e in
                    [e.path, one(e.title, titleMax), one(e.source, sourceMax), e.date, i < listMax && data.hasNote(e) ? "有备注" : ""]
                }
                return Result(text: listing(rows, what: "篇"), status: "正在查文章…")
            case "count":
                return Result(text: "命中 \(hits(data, try whereArg(a)).count) 篇", status: "正在数篇数…")
            case "read_front":
                let f = try file(a["path"], data)
                let lines = frontmatter(f.text).map { "\($0.0): \(one($0.1, frontValueMax))" }
                return Result(text: lines.isEmpty ? "（没有文件头）" : lines.joined(separator: "\n"), status: "正在读文件头…")
            case "read_section":
                guard let h = a["heading"] as? String, !OrganizeRules.strip(h).isEmpty else { throw ToolError(message: "heading 要是小节标题") }
                if data.state.sectionCalls >= sectionCalls { throw ToolError(message: "一轮最多读 \(sectionCalls) 节") }
                data.state.sectionCalls += 1
                let f = try file(a["path"], data)
                let t = title(f.text, f.rel)
                var want = OrganizeRules.strip(h)
                if want.hasPrefix("## ") { want = OrganizeRules.strip(String(want.dropFirst(3))) }
                let status = "读了《\(one(t, 40))》的某节"
                let lines = f.text.components(separatedBy: "\n")
                if let s = sections(f.text).first(where: { $0.name == want }) {
                    let body = OrganizeRules.strip(lines[s.from..<s.to].joined(separator: "\n"))
                    let u = OrganizeRules.scalars(body)
                    return Result(text: "《\(t)》「\(want)」：\n\(OrganizeRules.string(u.prefix(sectionMax)))" + (u.count > sectionMax ? "\n（太长，后面没给）" : ""), status: status)
                }
                return Result(text: "《\(t)》里没有叫「\(want)」的小节（标题要和文章里的二级标题一字不差）", status: status)
            case "read_note":
                guard let t = a["target"] as? [String: Any], Set(t.keys).isSubset(of: ["kind", "path"]) else { throw ToolError(message: "target 要是 {kind, path}") }
                guard let kind = t["kind"] as? String, kind == "path" || kind == "source" else { throw ToolError(message: "target.kind 要是 path 或 source") }
                guard let p = t["path"] as? String, !OrganizeRules.strip(p).isEmpty,
                      !p.replacingOccurrences(of: "\\", with: "/").split(separator: "/").contains(where: { $0 == ".." || $0 == "." }) else {
                    throw ToolError(message: "target.path 要是相对 Spark/ 的路径")
                }
                let path = OrganizeRules.strip(p, chars: "/")
                guard let note = data.note(kind, path) else { throw ToolError(message: "找不到这\(kind == "source" ? "个来源" : "一篇")，读不了它的备注") }
                return Result(text: note.isEmpty ? "（没有备注）" : one(note, noteMax), status: "正在读备注…")
            default:
                var counts: [String: Int] = [:]
                for e in data.entries { for t in Set(e.tags) { counts[t, default: 0] += 1 } }
                let rows = counts.sorted { $0.value != $1.value ? $0.value > $1.value : OrganizeRules.less($0.key, $1.key) }
                    .map { [$0.key, "\($0.value) 篇"] }
                return Result(text: listing(rows, what: "个标签"), status: "正在查标签…")
            }
        } catch let e as ToolError {
            return Result(text: "\(n) 没成功：\(e.message)", status: "")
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
