import SwiftUI

/// 跟智能体说一句话整理列表（docs/方案-Spark智能体与折叠综述.md 第 5 节）：「最新」右上角的按钮推出这一页。
/// 提示词、解析、校验、预览都在手机上做（OrganizeRules / OrganizePlan，规则同电脑 core/tag_organize），
/// 模型用手机自己的模型设置（LLM.swift）。动作只有 fold、delete_rule、add_tag、remove_tag、query。
/// 执行、撤销见 OrganizeStore。对话只在这次打开 App 期间留着，不存盘。

struct AgentRoute: Hashable {}

/// 手机用的提示词（电脑 core/tag_organize.PROMPT 的精简版：去掉 merge、相近标签，条件和规则写法不变）
enum AgentPrompt {
    static let template = """
    你是 {name}，帮用户整理 Spark 笔记库。笔记库里有剪藏、论文、播客、演讲、信息文章，每篇有若干标签。你看不到正文，也不能直接改文件：你只把用户的意思翻成指令，手机按指令在本地筛出文章、给用户看预览，用户点了「执行」才生效。

    每次只输出一个 JSON 对象，不写别的字（不写解释，不加代码块）：
    {"reply": "给用户看的一两句话", "plans": [指令, …]}

    reply 必须有。plans 可以是空列表，最多 8 条，每条是一张独立的指令卡片。用户的话说不清要整理什么，就在 reply 里问清楚，plans 留空。

    指令有五种：
    {"action": "fold", "name": "组名", "where": {条件}}
      存一条长期的折叠规则：命中的文章在列表里收成一组，组名就是 name（比如「a16z 投资短讯」）；只改显示，不改文章。以后新进来的文章命中了也自动归进这一组。用户说「折叠」「收起来」「归成一组」「这类短讯别占地方」时用它。fold 的条件只能用 types、domains、source_contains、folder、title_contains。
    {"action": "delete_rule", "rule": "规则 id"}
      删掉下面「已有的规则」里的一条。用户说「不要折叠了」「删掉那条规则」时用它。用户问有哪些规则，就在 reply 里列出来，plans 留空。
    {"action": "add_tag", "tag": "标签", "where": {条件}}
      给筛出来的文章加标签。
    {"action": "remove_tag", "tag": "标签", "where": {条件}}
      从筛出来的文章去掉标签。
    {"action": "query", "where": {条件}}
      只把筛出来的文章列给用户看，不改任何东西。回答「有多少篇」「有哪些」这类问题用它。

    where 里的条件全部同时满足才算命中。add_tag、remove_tag、fold 至少写一个条件；query 可以不写（表示全部）：
    - types：类型列表，从 clip（剪藏）、paper（论文）、episode（播客）、talk（演讲）、track（信息文章）里选
    - domains：网址域名列表，子域名也算。一个网站有几个域名就都写上，比如 Twitter 写 ["x.com", "twitter.com"]
    - source_contains：来源名里包含的文字
    - folder：文件夹，相对 Spark/，比如 "信息/a16z"
    - has_tag：已经有这个标签
    - lacks_tag：没有这个标签
    - title_contains：标题里包含的文字
    - date_from、date_to：日期范围，写 YYYY-MM-DD，两头都算

    规则：
    1. 标签照用户说的写，可以是新标签，不超过 20 个字，不用「AI」「人工智能」「科技」「技术」这类泛词。
    2. 只能用上面这些动作、字段和条件。合并标签在手机上做不了，请用户到 Mac 上说。按正文内容筛、移动、改名、删除文章都做不了：在 reply 里说明，plans 留空。
    3. 来源名、域名、文件夹尽量照下面清单里的写法。
    4. 用户要改前面的某条指令，就拿「前面给过的指令」里那条改好，作为新的一条放进 plans；没改的不要重复给。
    5. 今天是 {today}。

    已有标签（篇数）：
    {vocab}

    来源名（篇数）：
    {sources}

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
    static let historyMessages = 20
    static let historyChars = 8000
    static let messageChars = 2000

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
        let vocab = tags.sorted { $0.value != $1.value ? $0.value > $1.value : OrganizeRules.less($0.key, $1.key) }.prefix(vocabMax)
            .map { "\($0.key)（\($0.value)）" }.joined(separator: "、")
        let rules = store.rules.map { "- \($0.id)「\(String($0.name.prefix(40)))」：\(OrganizeRules.describe($0.whereJSON))" }.joined(separator: "\n")
        var msgs = history.suffix(historyMessages).map { ($0.user, String($0.text.prefix(messageChars))) }
        while msgs.count > 1 && msgs.reduce(0, { $0 + $1.1.count }) > historyChars { msgs.removeFirst() }
        let talk = msgs.map { "\($0.0 ? "用户" : "智能体")：\($0.1)" }.joined(separator: "\n")
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "yyyy-MM-dd"
        let fill = ["{name}": name, "{today}": f.string(from: .now), "{vocab}": vocab.isEmpty ? "（还没有）" : vocab,
                    "{sources}": counted(sources), "{domains}": counted(domains), "{folders}": counted(folders),
                    "{rules}": rules.isEmpty ? "（还没有）" : rules, "{plans}": plans.isEmpty ? "（还没有）" : plans.suffix(16).joined(separator: "\n"),
                    "{history}": talk]
        var out = "", rest = Substring(template)
        while let r = rest.range(of: #"\{(name|today|vocab|sources|domains|folders|rules|plans|history)\}"#, options: .regularExpression) {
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
}

struct AgentMessage: Identifiable {
    let id = UUID()
    let user: Bool
    let text: String
    var cards: [AgentCard] = []
}

@MainActor
@Observable
final class AgentChat {
    static let shared = AgentChat()
    var messages: [AgentMessage] = []
    var thinking = false
    var error: String?
    private var task: Task<Void, Never>?

    func send(_ text: String, store: OrganizeStore) {
        let said = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !said.isEmpty, !thinking else { return }
        messages.append(AgentMessage(user: true, text: said))
        error = nil
        thinking = true
        task = Task { await ask(said, store: store) }
    }

    func stop() { task?.cancel() }

    private func ask(_ said: String, store: OrganizeStore) async {
        defer { thinking = false }
        let history = messages.map { (user: $0.user, text: $0.text) }
        let earlier = messages.flatMap(\.cards).compactMap { c -> String? in
            guard let p = c.plan else { return nil }
            let state = c.opID.flatMap { store.op($0) }.map { $0.undone ? "[已撤销]" : "[已执行]" } ?? (c.dismissed ? "[用户不要这条]" : "[还没执行]")
            return "\(state) \(OrganizeOp.json(p))"
        }
        let prompt = AgentPrompt.build(name: store.agentName, store: store, history: history, plans: earlier)
        do {
            let text: String
            #if DEBUG
            if Fixture.isOn { text = FixtureAgent.reply(said) } else { text = try await Self.complete(prompt) }
            #else
            text = try await Self.complete(prompt)
            #endif
            let r = try OrganizePlan.parse(text)
            var cards = r.plans.map { raw -> AgentCard in
                do { return AgentCard(plan: try OrganizePlan.validate(raw)) } catch let e as OrganizeRules.Failure {
                    return AgentCard(plan: nil, error: e.message)
                } catch { return AgentCard(plan: nil, error: "\(error)") }
            }
            if r.dropped > 0 { cards.append(AgentCard(plan: nil, error: "还有 \(r.dropped) 条超出了一次 \(OrganizePlan.maxPlans) 条的上限，没有采用")) }
            messages.append(AgentMessage(user: false, text: r.reply, cards: cards))
        } catch is CancellationError {
            error = "停下了"
        } catch let e as OrganizeRules.Failure {
            error = e.message
        } catch {
            self.error = error.localizedDescription
        }
    }

    private static func complete(_ prompt: String) async throws -> String {
        guard let cfg = LLM.Config.load() else { throw OrganizeRules.Failure(message: "还没设好模型：在「设置」的模型设置里填好再试") }
        return try await LLM.complete(prompt, config: cfg, maxTokens: 4000, timeout: 180)
    }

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
        if said.contains("折叠") || said.contains("收起") || said.lowercased().contains("fold") {
            reply = "好，把 Example Lab Blog 的文章收成一组。"
            plans = [["action": "fold", "name": "Example Lab 实验笔记", "where": ["folder": "信息跟进/Example Lab Blog"]]]
        } else if said.contains("标签") || said.lowercased().contains("tag") {
            reply = "给剪藏里讲跑步的加上标签。"
            plans = [["action": "add_tag", "tag": "跑步", "where": ["types": ["clip"], "title_contains": "夜跑"]]]
        } else if said.contains("规则") || said.lowercased().contains("rule") {
            reply = "删掉第一条折叠规则。"
            plans = [["action": "delete_rule", "rule": OrganizeStore.shared.rules.first?.id ?? "000000000000"]]
        } else {
            reply = "这些是剪藏。"
            plans = [["action": "query", "where": ["types": ["clip"]]], ["action": "merge", "src": ["a"], "dst": "b"]]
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
                    HStack(spacing: 8) {
                        ProgressView()
                        Text("\(store.agentName) 在想…").foregroundStyle(p.ink2)
                        Button("停下") { chat.stop() }.foregroundStyle(p.accent).buttonStyle(.plain)
                    }
                    .font(.system(size: 14)).id("thinking")
                    .listRowBackground(Color.clear).listRowSeparator(.hidden)
                }
                if let e = chat.error {
                    Text(e).font(.system(size: 14)).foregroundStyle(p.danger)
                        .listRowBackground(Color.clear).listRowSeparator(.hidden)
                }
            }
            .readableColumn()
            .listStyle(.plain)
            .pageStyle()
            .onChange(of: chat.messages.count) { _, _ in
                if let last = chat.messages.last { withAnimation { proxy.scrollTo(last.id, anchor: .top) } }
            }
        }
        .navigationTitle(store.agentName)
        .navigationBarTitleDisplayMode(.inline)
        .safeAreaInset(edge: .bottom) { inputBar }
        .task { if !store.loaded { await store.reload(vault) } else { store.settle(); store.readFiles() } }
        .alert("给智能体改名", isPresented: $renaming) {
            TextField("名字", text: $newName)
            Button("改") {
                Task {
                    do { try await store.rename(newName); renameError = nil } catch let e as OrganizeRules.Failure { renameError = e.message }
                    catch { renameError = error.localizedDescription }
                }
            }
            Button("取消", role: .cancel) {}
        } message: {
            Text("1–\(OrganizeStore.nameMax) 个字。所有设备共用一个名字。")
        }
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
        } else {
            VStack(alignment: .leading, spacing: 10) {
                if !m.text.isEmpty { Text(m.text).font(.system(size: 15)).lineSpacing(3).foregroundStyle(p.ink) }
                ForEach(m.cards) { c in AgentCardView(card: c, said: lastUserText(before: m)) }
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
    @Environment(\.palette) private var p
    private var store: OrganizeStore { .shared }
    private var chat: AgentChat { .shared }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if let plan = card.plan {
                let pv = card.frozen ?? OrganizePreview.make(plan, store: store)
                Text(pv.title).font(.system(size: 15, weight: .semibold)).foregroundStyle(p.ink)
                Text("条件：\(pv.conditions)").font(.system(size: 13.5)).foregroundStyle(p.ink2)
                Text("命中 \(pv.matched) 篇").font(.system(size: 13.5)).foregroundStyle(p.ink2)
                if !pv.examples.isEmpty {
                    VStack(alignment: .leading, spacing: 3) {
                        ForEach(pv.examples) { m in
                            Text("· \(Markdown.latinQuotes(m.title))").font(.system(size: 13.5)).foregroundStyle(p.ink).lineLimit(1)
                        }
                        if pv.matched > pv.examples.count {
                            Text("还有 \(pv.matched - pv.examples.count) 篇").font(.system(size: 12.5)).foregroundStyle(p.ink2)
                        }
                    }
                }
                Text(pv.note).font(.system(size: 12.5)).foregroundStyle(p.ink2)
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
    }

    @ViewBuilder
    private func actions(_ pv: OrganizePreview) -> some View {
        if let opID = card.opID, let op = store.op(opID) {
            HStack(spacing: 14) {
                Text(status(op)).font(.system(size: 13)).foregroundStyle(p.ink2)
                Spacer(minLength: 0)
                if !op.undone {
                    Button("撤销") { Task { await store.undo(op.id) } }
                        .font(.system(size: 14, weight: .medium)).foregroundStyle(p.accent).buttonStyle(.plain)
                }
            }
        } else if card.dismissed {
            Text("不要这条了").font(.system(size: 13)).foregroundStyle(p.ink2)
        } else if pv.action != "query" {
            if let why = pv.blocked { Text(why).font(.system(size: 13)).foregroundStyle(p.danger) }
            if let e = card.runError { Text(e).font(.system(size: 13)).foregroundStyle(p.danger) }
            HStack(spacing: 18) {
                Button("执行") {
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
                .font(.system(size: 14, weight: .semibold)).foregroundStyle(pv.executable ? p.accent : p.ink2)
                .disabled(!pv.executable)
                Button("不要这条") { chat.update(card.id) { $0.dismissed = true } }
                    .font(.system(size: 14)).foregroundStyle(p.ink2)
            }
            .buttonStyle(.plain)
        }
    }

    private func status(_ op: OrganizeOp) -> String {
        let undoing = op.undone
        let head = undoing ? "已撤销" : op.isRule ? "已在手机上生效" : "已执行"
        if op.localOnly {
            return op.isRule ? "\(head)（解除了配对，没交给 Mac，只在这台手机上）" : "\(head)：解除了配对，没交给 Mac，文章没改"
        }
        if let why = op.rejected, !undoing { return "Mac 没收：\(why)。列表以电脑上的规则为准" }
        if op.noop, !undoing { return op.action == "fold" ? "Mac 上已经有条件一样的规则，用那一条" : "Mac 上已经没有这条规则了" }
        let d = store.delivery(undoing ? (op.undoQueueID ?? op.queueID) : op.queueID)
        switch d {
        case .localOnly: return op.isRule ? "\(head)（没跟电脑配对，只在这台手机上）" : head
        case .waiting: return "\(head)，待交给 Mac"
        case .sent: return "\(head)，已交给 Mac"
        case .failed(let why): return "\(head)，Mac 没收：\(why)"
        }
    }
}
