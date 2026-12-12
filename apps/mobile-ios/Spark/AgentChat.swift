import SwiftUI

/// 跟智能体说一句话整理列表（docs/方案-Spark智能体与折叠综述.md 第 5 节）：「最新」右上角的按钮推出这一页。
/// 提示词、解析、校验、预览都在手机上做（OrganizeRules / OrganizePlan，规则同电脑 core/tag_organize），
/// 模型用手机自己的模型设置（LLM.swift）。动作有 fold、delete_rule、add_tag、remove_tag、query，加上六种（AgentOps）：set_note、edit_front、replace_text 在手机本地执行（AgentFileOpStore，卡片在 AgentLocalOpCard.swift）；rename_source、set_icon、clear_icon 存在电脑的设置目录里，手机同步不到，交给电脑（卡片在 AgentOpCards.swift）。
/// 执行、撤销见 OrganizeStore。对话只在这次打开 App 期间留着，不存盘。

struct AgentRoute: Hashable {}

/// 手机用的提示词（电脑 core/tag_organize.PROMPT 的精简版：条件和规则写法不变；merge 手机直接交 Mac 一步，Mac 改标签别名表（AgentMerge.swift）；取数工具说明在 AgentTools.promptText）
enum AgentPrompt {
    static let template = """
    你是 {name}，帮用户整理 Spark 笔记库。笔记库里有剪藏、论文、播客、演讲、信息文章，每篇有若干标签。你看不到正文，也不能直接改文件：你只把用户的意思翻成指令，手机按指令在本地筛出文章、给用户看预览，用户点了「执行」才生效。

    每次只输出一个 JSON 对象，不写别的字（不写解释，不加代码块）：
    {"reply": "给用户看的一两句话", "plans": [指令, …]}

    reply 必须有。plans 可以是空列表，最多 8 条，每条是一张独立的指令卡片。用户的话说不清要整理什么，就在 reply 里问清楚，plans 留空；也可以看下面的已有标签和写法相近的标签，直接提出几条合并建议。

    指令有十二种（前六种整理列表，后六种改备注、名字、文件、图标）：
    {"action": "fold", "name": "组名", "where": {条件}}
      存一条长期的折叠规则：命中的文章在列表里收成一组，组名就是 name（比如「a16z 投资短讯」）；只改显示，不改文章。以后新进来的文章命中了也自动归进这一组。用户说「折叠」「收起来」「归成一组」「这类短讯别占地方」时用它。fold 的条件只能用 types、domains、source_contains、folder、title_contains。
    {"action": "delete_rule", "rule": "规则 id"}
      删掉下面「已有的规则」里的一条。用户说「不要折叠了」「删掉那条规则」时用它。用户问有哪些规则，就在 reply 里列出来，plans 留空。
    {"action": "add_tag", "tag": "标签", "where": {条件}}
      给筛出来的文章加标签。
    {"action": "remove_tag", "tag": "标签", "where": {条件}}
      从筛出来的文章去掉标签。
    {"action": "merge", "src": ["标签1", "标签2"], "dst": "标签", "suggest": ["已有标签"]}
      把 src 里的已有标签都并到 dst，dst 可以是新标签。merge 不带 where。只改标签别名表（src 之后算 dst），文章不动，用户点了「执行」交给 Mac，Mac 改完同步回来才生效。
    {"action": "query", "where": {条件}}
      只把筛出来的文章列给用户看，不改任何东西。回答「有多少篇」「有哪些」这类问题用它。

    {"action": "set_note", "target": {"kind": "source" 或 "path", "path": "来源 rel 或文章路径"}, "note": "备注"}
      给来源或一篇文章写备注（写自己的话，不是改正文）。note 是空字符串表示清除备注。note 最多 2000 字。手机上执行，点「执行」后马上生效，可以撤销。
    {"action": "rename_source", "rel": "来源 rel", "name": "新名字"}
      只改来源在列表里的显示名（1 到 60 个字，不含 / 和换行），不改文件夹名。显示名存在电脑上，点「执行」后排队交给电脑改，连上电脑才生效。
    {"action": "edit_front", "key": "字段", "value": "新值", "where": {条件}}
      改文章文件头的一个字段：title、source、author、published、tldr、lang，一次最多 50 篇。不能用在播客单集和演讲上。手机上执行，点「执行」后马上生效，可以撤销，改动同步回电脑。
    {"action": "replace_text", "find": "原文", "replace": "新文字", "where": {条件}, "case_sensitive": true 或 false}
      把命中文章正文里的普通文字替换掉（find 最多 200 字，不含换行；不动划线、批注、读后感、代码块）。一次最多 50 篇、500 处。不能用在播客单集和演讲上。手机上执行，点「执行」后马上生效，可以撤销，改动同步回电脑。
    {"action": "set_icon", "rel": "来源 rel"}
      给来源换一个图标。你不用挑图：卡片会向电脑要三张候选，用户点一张再执行。图标存在电脑上，要连上电脑才能选和执行。
    {"action": "clear_icon", "rel": "来源 rel"}
      清除来源自选的图标，回到原来的封面。图标存在电脑上，点「执行」后排队交给电脑，连上电脑才生效。

    {tools}

    做不到的事，reply 写三句话，plans 留空：第一句以「这个我做不了。」开头，说清做不了什么；第二句说缺什么；第三句说能不能换办法，没有就写「暂时没有替代办法。」。不道歉，不绕弯。

    where 里的条件全部同时满足才算命中。add_tag、remove_tag、fold、edit_front、replace_text 至少写一个条件；query 可以不写（表示全部）：
    - types：类型列表，从 clip（剪藏）、paper（论文）、episode（播客）、talk（演讲）、track（信息文章）里选
    - domains：网址域名列表，子域名也算。一个网站有几个域名就都写上，比如 Twitter 写 ["x.com", "twitter.com"]
    - source_contains：来源名里包含的文字
    - folder：文件夹，相对 Spark/，比如 "信息/a16z"
    - has_tag：已经有这个标签
    - lacks_tag：没有这个标签
    - title_contains：标题里包含的文字
    - date_from、date_to：日期范围，写 YYYY-MM-DD，两头都算

    规则：
    1. 标签照用户说的写，可以是新标签，不超过 20 个字，不用「AI」「人工智能」「科技」「技术」这类泛词（这四个词不能当 add_tag、merge 里的标签）。用户要的标签跟已有标签意思相同或写法相近时，照用户的写，把那几个已有标签放进 suggest（只能从下面的已有标签里选，最多 3 个）。
    2. 只能用上面这些动作、字段和条件。按正文内容筛、移动文章、改文件夹名、删除文章都做不了：按上面的三句话说明，plans 留空。
    来源 rel 照「来源 rel」清单写。
    3. 来源名、域名、文件夹尽量照下面清单里的写法。
    4. 用户要改前面的某条指令，就拿「前面给过的指令」里那条改好，作为新的一条放进 plans；没改的不要重复给。
    5. 今天是 {today}。

    已有标签（篇数）：
    {vocab}

    写法相近的已有标签（程序按字面找的，供参考）：
    {similar}

    来源名（篇数）：
    {sources}

    来源 rel（显示名、类型、篇数）：
    {rels}

    网址域名（篇数）：
    {domains}

    文件夹（篇数）：
    {folders}

    已有的规则（id、组名、条件，按先后；一篇命中几条时归第一条）：
    {rules}

    前面给过的指令：
    {plans}

    对话（从早到晚，最后一条是用户刚说的）：
    {history}
    """

    static let listMax = 120
    static let vocabMax = 300
    static let historyMessages = AgentHistory.messages
    static let historyChars = AgentHistory.chars
    static let messageChars = AgentHistory.messageChars

    /// 带进提示词的对话：去掉拒绝话术，给取数结果留 AgentTools.minRoom 字
    static func talkHistory(_ history: [(user: Bool, text: String)]) -> [(user: Bool, text: String)] {
        AgentHistory.trimmed(history, limit: historyChars - AgentTools.minRoom)
    }

    /// 取数结果合计能给多少字（同电脑：对话加数据不超过 historyChars）
    static func dataBudget(_ history: [(user: Bool, text: String)]) -> Int {
        max(0, historyChars - talkHistory(history).reduce(0) { $0 + $1.text.count })
    }

    static func counted(_ c: [String: Int]) -> String {
        let rows = c.sorted { $0.value != $1.value ? $0.value > $1.value : OrganizeRules.less($0.key, $1.key) }.prefix(listMax)
        return rows.isEmpty ? "（没有）" : rows.map { "\(String($0.key.prefix(60)))（\($0.value)）" }.joined(separator: "、")
    }

    @MainActor
    static func build(name: String, store: OrganizeStore, history: [(user: Bool, text: String)], plans: [String]) -> String {
        var sources: [String: Int] = [:], domains: [String: Int] = [:], folders: [String: Int] = [:], tags: [String: Int] = [:]
        for m in store.members where !m.full.type.isEmpty {
            if !m.full.source.isEmpty { sources[m.full.source, default: 0] += 1 }
            let h = m.full.host.hasPrefix("www.") ? String(m.full.host.dropFirst(4)) : m.full.host
            if !h.isEmpty { domains[h, default: 0] += 1 }
            let folder = m.rel.split(separator: "/").dropLast().joined(separator: "/")
            let top = folder.split(separator: "/").prefix(2).joined(separator: "/")
            if !top.isEmpty { folders[top, default: 0] += 1 }
            for t in Set(m.full.tags) { tags[t, default: 0] += 1 }
        }
        let similar = AgentMerge.similarPairs(tags.sorted { $0.value != $1.value ? $0.value > $1.value : OrganizeRules.less($0.key, $1.key) }.map(\.key))
            .map { "\($0.0) / \($0.1)" }.joined(separator: "、")
        let vocab = tags.sorted { $0.value != $1.value ? $0.value > $1.value : OrganizeRules.less($0.key, $1.key) }.prefix(vocabMax)
            .map { "\($0.key)（\($0.value)）" }.joined(separator: "、")
        let rels = store.sources.prefix(listMax).map { "\(String($0.rel.prefix(80)))（\(String($0.name.prefix(40)))，\($0.kind)，\($0.count)）" }.joined(separator: "、")
        let rules = store.rules.map { "- \($0.id)「\(String($0.name.prefix(40)))」：\(OrganizeRules.describe($0.whereJSON))" }.joined(separator: "\n")
        let talk = talkHistory(history).map { "\($0.user ? "用户" : "智能体")：\($0.text)" }.joined(separator: "\n")
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "yyyy-MM-dd"
        let fill = ["{name}": name, "{today}": f.string(from: .now), "{vocab}": vocab.isEmpty ? "（还没有）" : vocab, "{similar}": similar.isEmpty ? "（没有）" : similar,
                    "{sources}": counted(sources), "{rels}": rels.isEmpty ? "（没有）" : rels, "{domains}": counted(domains), "{folders}": counted(folders),
                    "{rules}": rules.isEmpty ? "（还没有）" : rules, "{tools}": AgentTools.promptText, "{plans}": plans.isEmpty ? "（还没有）" : plans.suffix(16).joined(separator: "\n"),
                    "{history}": talk]
        var out = "", rest = Substring(template)
        while let r = rest.range(of: #"\{(name|today|vocab|similar|sources|rels|domains|folders|rules|tools|plans|history)\}"#, options: .regularExpression) {
            out += rest[..<r.lowerBound]
            out += fill[String(rest[r])] ?? ""
            rest = rest[r.upperBound...]
        }
        return out + rest
    }
}

/// 一张卡片
struct AgentCard: Identifiable {
    let id = UUID()
    /// 规范化的指令；没通过校验时是 nil
    var plan: [String: Any]?
    var error: String?
    var dismissed = false
    /// 执行以后记下的操作 id
    var opID: String?
    var runError: String?
    /// 执行那一刻的预览：执行以后规则变了（比如删掉了），卡片照旧显示当时的内容
    var frozen: OrganizePreview?
    /// 卡片第一次生成的说明（删规则：规则删掉以后条件还在这里）
    var descText: String?
    /// 新操作（AgentOps）卡片：执行那一刻记下的一句话（选了哪张图、备注没有变化）
    var summary: String?
    /// 手机本地执行的三种（set_note、edit_front、replace_text）：撤销记录的 id（AgentFileOpStore）；"none" 是没有变化、没有记录
    var localOpID: String?
    /// 合并标签：执行后记下的操作 id（一次合并只有一条 merge，所以只有一个）
    var opIDs: [String] = []
}

struct AgentMessage: Identifiable {
    enum Notice { case noModel, retry }
    let id = UUID()
    let user: Bool
    let text: String
    var cards: [AgentCard] = []
    /// 系统消息（不是模型回的，也不进提示词）：没配模型带「打开设置」，没听懂带「再试一次」
    var notice: Notice?
}

@MainActor
@Observable
final class AgentChat {
    static let shared = AgentChat()
    var messages: [AgentMessage] = []
    var thinking = false
    /// 正在本机取数时的一句（「正在查文章…」），查完是 nil
    var toolStatus: String?
    /// 这一轮是被「停下」中止的
    var stopped = false
    /// 这一轮发出去的时间（等待状态显示已等的秒数）
    var askedAt = Date()
    private var task: Task<Void, Never>?
    private struct NoModel: Error {}

    func send(_ text: String, store: OrganizeStore) {
        let said = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !said.isEmpty, !thinking else { return }
        messages.append(AgentMessage(user: true, text: said))
        stopped = false
        thinking = true
        askedAt = .now
        task = Task { await ask(said, store: store) }
    }

    /// 「再试一次」：去掉那条提示，用同一句话重发（用户那句话还在对话里，不重复添加）
    func retry(store: OrganizeStore) {
        guard !thinking, messages.last?.notice == .retry, let said = messages.last(where: \.user)?.text else { return }
        messages.removeLast()
        stopped = false
        thinking = true
        askedAt = .now
        task = Task { await ask(said, store: store) }
    }

    func stop() { task?.cancel() }

    private func ask(_ said: String, store: OrganizeStore) async {
        defer { thinking = false }
        let history = messages.filter { $0.notice == nil }.map { (user: $0.user, text: $0.text) }
        let earlier = messages.flatMap(\.cards).compactMap { c -> String? in
            guard let p = c.plan else { return nil }
            let local = c.localOpID.map { id in AgentFileOpStore.shared.record(id).map { $0.undone ? "[已撤销]" : "[已执行]" } ?? "[已执行]" }
            let state = local ?? (c.opID ?? c.opIDs.first).flatMap { store.op($0) }.map { $0.undone ? "[已撤销]" : "[已执行]" } ?? (c.dismissed ? "[用户不要这条]" : "[还没执行]")
            return "\(state) \(OrganizeOp.json(p))"
        }
        let prompt = AgentPrompt.build(name: store.agentName, store: store, history: history, plans: earlier)
        let text: String
        defer { toolStatus = nil }
        do {
            let data = AgentToolData(entries: store.members.map(\.full).filter { !$0.type.isEmpty },
                                     sources: store.sources.map { .init(rel: $0.rel, name: $0.name, kind: $0.kind, count: $0.count) },
                                     resolve: { [index = store.tagIndex] in index.resolve($0) },
                                     readFile: { rel in OrganizeStore.onMain { store.agentRead(rel) } },
                                     note: { kind, path in OrganizeStore.onMain { store.agentNote(kind: kind, path: path) } },
                                     hasNote: { e in OrganizeStore.onMain { store.agentHasNote(e) } })
            text = try await AgentLoop.run(prompt: prompt, budget: AgentPrompt.dataBudget(history), data: data,
                                           ask: { try await Self.reply($0, said: said) }, status: { self.toolStatus = $0 }).answer
        } catch is CancellationError {
            stopped = true
            return
        } catch is NoModel {
            messages.append(AgentMessage(user: false, text: "还没设置模型，\(store.agentName) 没法回答。", notice: .noModel))
            return
        } catch {
            // 不给用户看状态码和接口原文
            messages.append(AgentMessage(user: false, text: "模型这次没有正常回复，稍后再试一次。", notice: .retry))
            return
        }
        do {
            let r = try OrganizePlan.parse(text)
            var cards = r.plans.map { raw -> AgentCard in
                do {
                    if let a = (raw as? [String: Any])?["action"] as? String, AgentOps.isAgentOp(a) {
                        return AgentCard(plan: try AgentOps.validate(raw, known: store.agentKnown, draft: a == "set_icon"))
                    }
                    if (raw as? [String: Any])?["action"] as? String == "merge" { return AgentCard(plan: try AgentMerge.validate(raw)) }
                    return AgentCard(plan: try OrganizePlan.validate(raw))
                } catch let e as OrganizeRules.Failure {
                    return AgentCard(plan: nil, error: e.message)
                } catch { return AgentCard(plan: nil, error: "\(error)") }
            }
            if r.dropped > 0 { cards.append(AgentCard(plan: nil, error: "还有 \(r.dropped) 条超出了一次 \(OrganizePlan.maxPlans) 条的上限，没有采用")) }
            // 做不到：模型照拒绝话术回（以「这个我做不了」开头、没给指令），或给了不认识的动作 → 记到本机「做不到的事」
            var reply = r.reply
            if cards.isEmpty, let ref = AgentCannot.refusal(reply: r.reply) {
                AgentCannotStore.shared.note(ask: said, why: ref.why, alt: ref.alt)
                reply += "\n（已记入「做不到的事」）"
            } else if let bad = cards.first(where: { $0.plan == nil && ($0.error ?? "").contains("不认识的动作") }), cards.allSatisfy({ $0.plan == nil }) {
                AgentCannotStore.shared.note(ask: said, why: bad.error ?? "")
            }
            messages.append(AgentMessage(user: false, text: reply, cards: cards))
        } catch {
            messages.append(AgentMessage(user: false, text: "这次没听懂，换个说法再试一次。", notice: .retry))
        }
    }

    private static func reply(_ prompt: String, said: String) async throws -> String {
        #if DEBUG
        if Fixture.isOn {
            if said.lowercased().contains("nomodel") { throw NoModel() }
            return FixtureAgent.reply(said)
        }
        #endif
        guard let cfg = LLM.Config.agent() else { throw NoModel() }
        return try await LLM.complete(prompt, config: cfg, maxTokens: 4000, timeout: 180)
    }

    func card(_ id: UUID) -> AgentCard? { messages.lazy.flatMap(\.cards).first { $0.id == id } }

    func update(_ cardID: UUID, _ change: (inout AgentCard) -> Void) {
        for i in messages.indices {
            if let j = messages[i].cards.firstIndex(where: { $0.id == cardID }) { change(&messages[i].cards[j]); return }
        }
    }
}

#if DEBUG
/// 样例库模式不调模型：按几个关键词（中文或 fold、tag、rule：模拟器里只能逐键打英文）回固定的指令，界面能在模拟器里点
@MainActor
enum FixtureAgent {
    static func reply(_ said: String) -> String {
        let plans: [[String: Any]]
        let reply: String
        if said.lowercased().contains("bad") {
            return "不是 JSON 的乱码"   // 模拟「模型回的格式不对」
        }
        if said.contains("折叠") || said.contains("收起") || said.lowercased().contains("fold") {
            reply = "好，把 Example Lab Blog 的文章收成一组。"
            plans = [["action": "fold", "name": "Example Lab 实验笔记", "where": ["folder": "信息跟进/Example Lab Blog"]]]
        } else if said.contains("改名") || said.lowercased().contains("rename") {
            reply = "把这个来源的显示名改掉。"
            plans = [["action": "rename_source", "rel": OrganizeStore.shared.sources.first?.rel ?? "信息/例子", "name": "新名字"]]
        } else if said.contains("替换") || said.lowercased().contains("replace") {
            reply = "把剪藏正文里的「夜跑」换成「跑步」。"
            plans = [["action": "replace_text", "find": "夜跑", "replace": "跑步", "where": ["types": ["clip"]]]]
        } else if said.contains("合并") || said.lowercased().contains("merge") {
            reply = "把两个标签并到一起。"
            plans = [["action": "merge", "src": ["跑步"], "dst": "运动"]]
        } else if said.contains("标签") || said.lowercased().contains("tag") {
            reply = "给剪藏里讲跑步的加上标签。"
            plans = [["action": "add_tag", "tag": "跑步", "where": ["types": ["clip"], "title_contains": "夜跑"]]]
        } else if said.contains("规则") || said.lowercased().contains("rule") {
            reply = "删掉第一条折叠规则。"
            plans = [["action": "delete_rule", "rule": OrganizeStore.shared.rules.first?.id ?? "000000000000"]]
        } else {
            reply = "这些是剪藏。"
            plans = [["action": "query", "where": ["types": ["clip"]]], ["action": "move", "src": ["a"], "dst": "b"]]
        }
        let d = (try? JSONSerialization.data(withJSONObject: ["reply": reply, "plans": plans])) ?? Data()
        return String(decoding: d, as: UTF8.self)
    }
}
#endif

struct AgentChatView: View {
    @Environment(Vault.self) private var vault
    @Environment(\.palette) private var p
    @State private var chat = AgentChat.shared
    @State private var draft = ""
    @State private var renaming = false
    @State private var newName = ""
    @State private var renameError: String?
    @State private var showSettings = false
    @State private var showRecent = false
    @State private var openRule: String?
    @FocusState private var focused: Bool
    private var store: OrganizeStore { .shared }

    var body: some View {
        ScrollViewReader { proxy in
            List {
                nameRow
                if chat.messages.isEmpty {
                    Text("说一句要怎么整理，比如「把 a16z 的投资短讯折叠起来」「给讲跑步的剪藏加上标签“跑步”」「有哪些折叠规则」。\(store.agentName) 先给出卡片，你点「执行」才生效，执行后能撤销。")
                        .font(.system(size: 14)).foregroundStyle(p.ink2).lineSpacing(3)
                        .listRowBackground(Color.clear).listRowSeparator(.hidden)
                }
                ForEach(chat.messages) { m in
                    message(m).id(m.id)
                        .listRowBackground(Color.clear).listRowSeparator(.hidden)
                }
                if chat.thinking {
                    TimelineView(.periodic(from: chat.askedAt, by: 1)) { ctx in
                        let secs = max(0, Int(ctx.date.timeIntervalSince(chat.askedAt)))
                        VStack(alignment: .leading, spacing: 4) {
                            HStack(spacing: 8) {
                                ProgressView()
                                Text("\(chat.toolStatus ?? "\(store.agentName) 在想…")  \(secs) 秒").foregroundStyle(p.ink2)
                                Button("停下") { chat.stop() }.foregroundStyle(p.accent).buttonStyle(.plain)
                            }
                            if secs > 15 { Text("还在等模型回复").font(.system(size: 12.5)).foregroundStyle(p.ink2) }
                        }
                    }
                    .font(.system(size: 14)).id("thinking")
                    .listRowBackground(Color.clear).listRowSeparator(.hidden)
                }
                if chat.stopped && !chat.thinking {
                    Text("已停下").font(.system(size: 13)).foregroundStyle(p.ink2)
                        .listRowBackground(Color.clear).listRowSeparator(.hidden)
                }
            }
            .readableColumn()
            .listStyle(.plain)
            .pageStyle()
            .onChange(of: chat.messages.count) { _, _ in
                if let last = chat.messages.last { withMotion { proxy.scrollTo(last.id, anchor: .top) } }
            }
        }
        .navigationTitle(store.agentName)
        .navigationBarTitleDisplayMode(.inline)
        .safeAreaInset(edge: .bottom) { inputBar }
        .task { if !store.loaded { await store.reload(vault) } else { store.settle(); store.readFiles() } }
        .alert("给智能体改名", isPresented: $renaming) {
            TextField("名字", text: $newName)
            Button("保存") {
                Task {
                    do { try await store.rename(newName); renameError = nil } catch let e as OrganizeRules.Failure { renameError = e.message }
                    catch { renameError = error.localizedDescription }
                }
            }
            Button("取消", role: .cancel) {}
        } message: {
            Text("1–\(OrganizeStore.nameMax) 个字。所有设备共用一个名字。")
        }
        .sheet(isPresented: $showSettings) { ModelSettingsView() }
        .sheet(isPresented: $showRecent) { AgentRecentOpsView() }
        .toolbar {
            ToolbarItem(placement: .topBarTrailing) {
                Button("最近操作") { showRecent = true }.foregroundStyle(p.accent)
            }
        }
        .navigationDestination(item: $openRule) { FoldDigestView(ruleID: $0) }
    }

    private var nameRow: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 8) {
                Text("和 \(store.agentName) 一起整理").font(.heading(20)).foregroundStyle(p.ink)
                Spacer(minLength: 0)
                Button("改名") { newName = store.agentName; renaming = true }
                    .font(.system(size: 14, weight: .medium)).foregroundStyle(p.accent).buttonStyle(.plain)
            }
            if let renameError { Text(renameError).font(.system(size: 12.5)).foregroundStyle(p.danger) }
            if let n = store.note(OrganizeStore.agentPath) { Text(n).font(.system(size: 12.5)).foregroundStyle(p.ink2) }
        }
        .listRowBackground(Color.clear).listRowSeparator(.hidden)
    }

    private var inputBar: some View {
        HStack(spacing: 10) {
            TextField("跟 \(store.agentName) 说一句", text: $draft, axis: .vertical)
                .lineLimit(1...4)
                .focused($focused)
                .padding(.horizontal, 12).padding(.vertical, 9)
                .background(p.paper2, in: RoundedRectangle(cornerRadius: 18))
                .overlay(RoundedRectangle(cornerRadius: 18).stroke(p.rule))
                .submitLabel(.send)
                .onSubmit(send)
            Button(action: send) {
                Image(systemName: "arrow.up.circle.fill").font(.system(size: 30))
            }
            .foregroundStyle(p.accent)
            .disabled(chat.thinking || draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            .accessibilityLabel("发送")
        }
        .padding(.horizontal, 16).padding(.vertical, 8)
        .background(p.paper)
    }

    private func send() {
        chat.send(draft, store: store)
        draft = ""
    }

    @ViewBuilder
    private func message(_ m: AgentMessage) -> some View {
        if m.user {
            HStack {
                Spacer(minLength: 40)
                Text(m.text).font(.system(size: 15)).foregroundStyle(p.ink)
                    .padding(.horizontal, 12).padding(.vertical, 8)
                    .background(p.chip, in: RoundedRectangle(cornerRadius: 14))
            }
        } else if let notice = m.notice {
            VStack(alignment: .leading, spacing: 8) {
                Text(m.text).font(.system(size: 14)).lineSpacing(3).foregroundStyle(p.ink2)
                switch notice {
                case .noModel:
                    Button("打开设置") { showSettings = true }
                        .font(.system(size: 14, weight: .semibold)).foregroundStyle(p.accent).buttonStyle(.plain)
                case .retry:
                    if m.id == chat.messages.last?.id {
                        Button("再试一次") { chat.retry(store: store) }
                            .font(.system(size: 14, weight: .semibold)).foregroundStyle(p.accent).buttonStyle(.plain)
                    }
                }
            }
            .padding(12).frame(maxWidth: .infinity, alignment: .leading)
            .background(p.paper2, in: RoundedRectangle(cornerRadius: 12))
        } else {
            VStack(alignment: .leading, spacing: 10) {
                if !m.text.isEmpty { Text(m.text).font(.system(size: 15)).lineSpacing(3).foregroundStyle(p.ink) }
                ForEach(m.cards) { c in
                    if let a = c.plan?["action"] as? String, AgentOps.isLocal(a) {
                        AgentLocalOpCardView(card: c, said: lastUserText(before: m))
                    } else if let a = c.plan?["action"] as? String, AgentOps.isAgentOp(a) {
                        AgentOpCardView(card: c, said: lastUserText(before: m))
                    } else if c.plan?["action"] as? String == "merge" {
                        AgentMergeCardView(card: c, said: lastUserText(before: m))
                    } else {
                        AgentCardView(card: c, said: lastUserText(before: m)) { openRule = $0 }
                    }
                }
            }
        }
    }

    private func lastUserText(before m: AgentMessage) -> String {
        guard let i = chat.messages.firstIndex(where: { $0.id == m.id }) else { return "" }
        return chat.messages[..<i].last(where: \.user)?.text ?? ""
    }
}

struct AgentCardView: View {
    let card: AgentCard
    let said: String
    /// 点「打开这一组」：推出这条规则的综述页
    let openGroup: (String) -> Void
    @Environment(\.palette) private var p
    @State private var expanded = false
    private var store: OrganizeStore { .shared }
    private var chat: AgentChat { .shared }
    /// 没展开时最多列几篇（加标签、去标签除外：要逐篇看，全部列出）
    static let shownMax = 6

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if let plan = card.plan {
                let pv = card.frozen ?? OrganizePreview.make(plan, store: store)
                Text(pv.title).font(.system(size: 15, weight: .semibold)).foregroundStyle(p.ink)
                Text(card.descText ?? Self.describe(pv, store: store)).font(.system(size: 13.5)).foregroundStyle(p.ink2)
                    .accessibilityHint("条件：\(pv.conditions)")
                articles(pv)
                if pv.action != "fold" { Text(pv.note).font(.system(size: 12.5)).foregroundStyle(p.ink2) }   // fold 的说明已含 note
                actions(pv)
            } else {
                Text("这条没有采用").font(.system(size: 15, weight: .semibold)).foregroundStyle(p.ink)
                Text(card.error ?? "").font(.system(size: 13.5)).foregroundStyle(p.danger)
            }
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(p.paper2, in: RoundedRectangle(cornerRadius: 12))
        .overlay(RoundedRectangle(cornerRadius: 12).stroke(p.rule))
        .opacity(card.dismissed ? 0.55 : 1)
        .onAppear {
            if card.descText == nil, let plan = card.plan {
                let pv = card.frozen ?? OrganizePreview.make(plan, store: store)
                let t = Self.describe(pv, store: store)
                chat.update(card.id) { $0.descText = t }
            }
        }
    }

    /// 卡片上的一句话（同 Mac spark.js 的 describe）。删规则的条件取规则里存的；规则已删掉时退回工程写法
    static func describe(_ pv: OrganizePreview, store: OrganizeStore) -> String {
        var cond = pv.plan["where"] as? [String: Any] ?? [:]
        if pv.action == "delete_rule" {
            guard let r = (pv.plan["rule"] as? String).flatMap(store.rule) else { return "条件：\(pv.conditions)。" }
            cond = r.whereJSON
        }
        let plain = OrganizeRules.plainWhere(cond, matched: pv.matched)
        switch pv.action {
        case "fold": return "\(plain)。以后新进来的也会自动归进这一组。只改列表显示，不改文章。"
        case "delete_rule": return "\(plain)，现在折叠在这一组里。删掉规则以后，它们在列表里不再折叠。"
        case "query": return "\(plain)。" + (pv.examples.count < pv.matched ? "下面列出前 \(pv.examples.count) 篇。" : "")
        default:
            let counts = [(max(0, pv.matched - pv.unchanged), "要改 %d 篇"), (pv.unchanged, "已经是这样 %d 篇")]
                .filter { $0.0 > 0 }.map { String(format: $0.1, $0.0) }
            return "\(plain)。" + (counts.isEmpty ? "" : counts.joined(separator: "，") + "。")
        }
    }

    @ViewBuilder
    private func articles(_ pv: OrganizePreview) -> some View {
        if !pv.examples.isEmpty {
            let isTag = pv.action == "add_tag" || pv.action == "remove_tag"
            let shown = isTag || expanded ? pv.examples : Array(pv.examples.prefix(Self.shownMax))
            let rest = pv.matched - shown.count
            VStack(alignment: .leading, spacing: 3) {
                ForEach(shown) { m in
                    Text("· \(Markdown.latinQuotes(m.title))").font(.system(size: 13.5)).foregroundStyle(p.ink).lineLimit(1)
                }
                if rest > 0 && pv.examples.count > shown.count {
                    Button("还有 \(rest) 篇 ˅") { expanded = true }
                        .font(.system(size: 12.5)).foregroundStyle(p.accent).buttonStyle(.plain)
                } else if rest > 0 {
                    Text("其余 \(rest) 篇没有列出").font(.system(size: 12.5)).foregroundStyle(p.ink2)
                } else if expanded && !isTag && pv.examples.count > Self.shownMax {
                    Button("收起 ˄") { expanded = false }
                        .font(.system(size: 12.5)).foregroundStyle(p.accent).buttonStyle(.plain)
                }
            }
        }
    }

    private func run(_ pv: OrganizePreview) {
        Task {
            do {
                let op = try await store.execute(pv.plan, said: said, preview: pv)
                chat.update(card.id) { $0.opID = op.id; $0.runError = nil; $0.frozen = pv }
            } catch let e as OrganizeRules.Failure {
                chat.update(card.id) { $0.runError = e.message }
            } catch {
                chat.update(card.id) { $0.runError = error.localizedDescription }
            }
        }
    }

    @ViewBuilder
    private func actions(_ pv: OrganizePreview) -> some View {
        if let opID = card.opID, let op = store.op(opID) {
            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 14) {
                    Text(headline(op, pv)).font(.system(size: 13.5, weight: .semibold)).foregroundStyle(p.ink)
                    Spacer(minLength: 0)
                    if pv.action == "delete_rule" && op.action == "fold" {
                        // 删的是本机刚折、还没落定的规则：store 改成撤销那次折叠，这张卡片没有可再点的
                        EmptyView()
                    } else if op.undone {
                        Button("执行") {
                            let fresh = OrganizePreview.make(pv.plan, store: store)
                            if let why = fresh.blocked { chat.update(card.id) { $0.runError = why } } else { run(fresh) }
                        }
                        .font(.system(size: 14, weight: .semibold)).foregroundStyle(p.accent)
                    } else {
                        if op.action == "fold", let rid = op.ruleID, store.rule(rid) != nil {
                            Button("打开这一组") { openGroup(rid) }
                                .font(.system(size: 14, weight: .medium)).foregroundStyle(p.accent)
                        }
                        Button("撤销") { Task { await store.undo(op.id) } }
                            .font(.system(size: 14, weight: .medium)).foregroundStyle(p.accent)
                    }
                }
                .buttonStyle(.plain)
                if pv.action == "delete_rule" && op.action == "fold" {
                    Text("这条规则还没交给 Mac，直接撤回了那次折叠").font(.system(size: 12.5)).foregroundStyle(p.ink2)
                } else if let d = detail(op) { Text(d).font(.system(size: 12.5)).foregroundStyle(p.ink2) }
                if let e = card.runError { Text(e).font(.system(size: 12.5)).foregroundStyle(p.danger) }
            }
        } else if card.dismissed {
            Text("不要了").font(.system(size: 13)).foregroundStyle(p.ink2)
        } else if pv.action != "query" {
            if let why = pv.blocked { Text(why).font(.system(size: 13)).foregroundStyle(p.danger) }
            if let e = card.runError { Text(e).font(.system(size: 13)).foregroundStyle(p.danger) }
            HStack(spacing: 18) {
                Button("执行") { run(pv) }
                    .font(.system(size: 14, weight: .semibold)).foregroundStyle(pv.executable ? p.accent : p.ink2)
                    .disabled(!pv.executable)
                Button("不要这条") { chat.update(card.id) { $0.dismissed = true } }
                    .font(.system(size: 14)).foregroundStyle(p.ink2)
            }
            .buttonStyle(.plain)
        }
    }

    /// 卡片按钮行左边那句：状态名照设计文档 3.6 节
    private func headline(_ op: OrganizeOp, _ pv: OrganizePreview) -> String {
        if pv.action == "delete_rule" && op.action == "fold" { return "✓ 已删掉规则" }
        if op.undone { return "已撤销" }
        let changed = max(0, pv.matched - pv.unchanged)
        if !op.isRule {
            switch store.delivery(op.queueID) {
            case .waiting: return "待交给 Mac，交了才改文章"
            case .sent: break
            case .localOnly, .failed: return "没改文章"
            }
            if op.rejected != nil { return "没改文章" }
        }
        switch op.action {
        case "fold": return "✓ 已折叠 \(pv.matched) 篇"
        case "delete_rule": return "✓ 已删掉规则"
        case "add_tag": return "✓ 加好了 \(changed) 篇"
        default: return "✓ 去掉了 \(changed) 篇的标签"
        }
    }

    /// 状态名下面的补充说明（规则交给 Mac 的进度、Mac 没收的原因）；没有要说的返回 nil
    private func detail(_ op: OrganizeOp) -> String? {
        let undoing = op.undone
        if op.localOnly {
            return op.isRule ? "解除了配对，没交给 Mac，只在这台手机上" : "解除了配对，没交给 Mac，文章没改"
        }
        if let why = op.rejected, !undoing { return "Mac 没收：\(why)。列表以电脑上的规则为准" }
        if op.noop, !undoing { return op.action == "fold" ? "Mac 上已经有条件一样的规则，用那一条" : "Mac 上已经没有这条规则了" }
        switch store.delivery(undoing ? (op.undoQueueID ?? op.queueID) : op.queueID) {
        case .localOnly: return op.isRule ? "没跟电脑配对，只在这台手机上" : nil
        case .waiting: return undoing ? "撤销待交给 Mac" : op.isRule ? "规则待交给 Mac" : nil
        case .sent: return op.isRule || undoing ? "已交给 Mac" : nil
        case .failed(let why): return "Mac 没收：\(why)"
        }
    }
}
