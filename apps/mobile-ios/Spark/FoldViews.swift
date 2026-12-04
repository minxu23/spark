import SwiftUI

/// 列表里的折叠组（A 样式）和点进去的综述页（docs/方案-Spark智能体与折叠综述.md 第 5 节）。
/// 归不归组由 OrganizeStore.foldOf 定（按本机的 Spark/.organize-rules.json，规则同电脑 core/organize_rules）。

struct FoldRoute: Hashable { let ruleID: String }

/// 一组：列表里折起来的几篇，新到旧
struct FoldGroup: Identifiable, Hashable {
    let ruleID: String
    let name: String
    let items: [FeedItem]
    var id: String { "fold:\(ruleID)" }
    var date: String { items.first?.date ?? "" }
}

enum FoldList {
    enum Row: Identifiable, Hashable {
        case item(FeedItem)
        case fold(FoldGroup)
        var id: String {
            switch self {
            case .item(let i): i.id
            case .fold(let g): g.id
            }
        }
        var date: String {
            switch self {
            case .item(let i): i.date
            case .fold(let g): g.date
            }
        }
    }

    /// items 已经新到旧排好：同一组的收成一行，放在组里最新那篇的位置
    static func fold(_ items: [FeedItem], by map: [String: OrganizeRules.Rule]) -> [Row] {
        guard !map.isEmpty else { return items.map(Row.item) }
        var members: [String: [FeedItem]] = [:]
        for it in items { if let r = map[it.id] { members[r.id, default: []].append(it) } }
        var out: [Row] = [], placed = Set<String>()
        for it in items {
            guard let r = map[it.id] else { out.append(.item(it)); continue }
            if placed.insert(r.id).inserted { out.append(.fold(FoldGroup(ruleID: r.id, name: r.name, items: members[r.id] ?? []))) }
        }
        return out
    }

    /// 「11月20日—12月3日」，同一天只写一个
    static func span(_ days: [String]) -> String {
        let d = days.filter { $0.count == 8 }.sorted()
        guard let lo = d.first, let hi = d.last else { return "" }
        return lo == hi ? Dates.label(lo) : "\(Dates.label(lo))—\(Dates.label(hi))"
    }
}

/// 列表里的一行折叠组：组名、篇数、最新一篇标题、几篇未读和日期跨度
struct FoldGroupRow: View {
    let group: FoldGroup
    @Environment(ReadState.self) private var readState
    @Environment(\.palette) private var p

    var body: some View {
        let unread = group.items.filter { !readState.isRead($0.id) }.count
        PlainLink(value: FoldRoute(ruleID: group.ruleID)) {
            VStack(alignment: .leading, spacing: 5) {
                HStack(spacing: 7) {
                    Image(systemName: "square.stack.3d.up").font(.system(size: 11)).foregroundStyle(p.accent).accessibilityHidden(true)
                    Text("折叠的一组").lineLimit(1)
                    Spacer()
                    Text("\(group.items.count) 篇")
                }
                .font(.system(size: 12.5)).foregroundStyle(p.ink2)
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    if unread > 0 { Circle().fill(p.accent).frame(width: 7, height: 7).accessibilityHidden(true) }
                    Text(group.name).font(.heading(17)).foregroundStyle(p.ink)
                }
                if let first = group.items.first {
                    Text("最新：\(Markdown.latinQuotes(Self.title(first)))").font(.system(size: 14)).foregroundStyle(p.ink2).lineLimit(1)
                }
                Text([unread > 0 ? "\(unread) 篇没读" : "都读过了", FoldList.span(group.items.map(\.date))].filter { !$0.isEmpty }.joined(separator: " · "))
                    .font(.system(size: 12.5)).foregroundStyle(p.ink2)
            }
            .padding(.vertical, 2)
            .accessibilityElement(children: .combine)
            .accessibilityHint("打开这一组的综述")
        }
    }

    static func title(_ item: FeedItem) -> String {
        switch item {
        case .episode(let e): e.title
        case .doc(let d): d.title
        }
    }
}

// MARK: 综述页

/// 生成、重写综述（手机自己的模型设置）。一次只跑一件
@MainActor
@Observable
final class FoldDigestRunner {
    var running = false
    var error: String?
    private(set) var file: FoldDigest.File?
    private(set) var stale = false

    func load(_ ruleID: String, members: [String]) {
        let path = FoldDigest.path(ruleID)
        let got = FoldDigest.parse(OrganizeStore.shared.pendingData(path) ?? (try? Data(contentsOf: OrganizeStore.url(path))), ruleID: ruleID)
        file = got
        stale = FoldDigest.isStale(got, members: members)
    }

    static var device: String { UIDevice.current.userInterfaceIdiom == .pad ? "ipad" : "iphone" }

    /// 一篇的综述材料：标题、日期、摘要（读主文件开头 16384 字，按 core/fold_digest.tldr_of 取）
    nonisolated static func member(_ m: OrganizeMember, root: URL) -> FoldDigest.Member {
        var head = ""
        if let h = try? FileHandle(forReadingFrom: root.appending(path: "Spark/" + m.rel)) {
            head = String(String(decoding: h.readData(ofLength: 65536), as: UTF8.self).prefix(16384))
            try? h.close()
        }
        return FoldDigest.Member(id: m.key, title: m.title, date: FoldDigest.day(m.full.date), tldr: FoldDigest.tldrOf(head))
    }

    func generate(rule: OrganizeRules.Rule, members ms: [OrganizeMember]) async {
        guard !running else { return }
        running = true
        error = nil
        defer { running = false }
        do {
            guard !Fixture.isOn else { throw FoldDigest.Failure(message: "样例库模式不调模型") }
            guard let cfg = LLM.Config.load() else { throw FoldDigest.Failure(message: "还没设好模型：在「设置」的模型设置里填好再试") }
            let root = Vault.root
            let ordered = FoldDigest.ordered(await Task.detached { ms.map { Self.member($0, root: root) } }.value)
            let (prompt, shown) = FoldDigest.buildPrompt(group: rule.name, ordered: ordered)
            let reply = try await LLM.complete(prompt, config: cfg, maxTokens: 6000, timeout: 300)
            let parsed = try FoldDigest.parseReply(reply, shown: shown, ordered: ordered)
            let f = FoldDigest.File(ruleID: rule.id, ruleName: FoldDigest.flat(rule.name, 80), members: ordered.map(\.id).sorted(by: OrganizeRules.less),
                                    summary: parsed.summary, themes: parsed.themes, blurbs: parsed.blurbs,
                                    writtenAt: Int(Date().timeIntervalSince1970), writtenBy: Self.device)
            let data = FoldDigest.encode(f)
            file = f
            stale = false
            // 不写笔记库里的文件：存待交副本，排在规则后面交 fold_digest（Mac 写好后同步带回来；电脑那份更新时不覆盖）
            OrganizeStore.shared.submitDigest(FoldDigest.path(rule.id), data, title: "折叠组综述：\(rule.name)")
        } catch is CancellationError {
            error = "停下了"
        } catch let e as FoldDigest.Failure {
            error = e.message
        } catch {
            self.error = error.localizedDescription
        }
    }
}

struct FoldDigestView: View {
    let ruleID: String
    @Environment(Vault.self) private var vault
    @Environment(ReadState.self) private var readState
    @Environment(\.palette) private var p
    @State private var runner = FoldDigestRunner()
    @State private var byTheme = true
    /// 这一组标题共同的开头（成员变了时重算）
    @State private var prefix = ""
    private var store: OrganizeStore { .shared }

    private var rule: OrganizeRules.Rule? { store.rule(ruleID) }
    private var members: [OrganizeMember] { store.members(of: ruleID) }

    var body: some View {
        let ms = members
        List {
            if let rule {
                header(rule, ms)
                digestSection(rule, ms)
                unreadSection(ms)
                listSection(ms)
            } else {
                Text("这条折叠规则已经删掉了。").font(.system(size: 14)).foregroundStyle(p.ink2)
                    .listRowBackground(Color.clear).listRowSeparator(.hidden)
            }
        }
        .readableColumn()
        .listStyle(.plain)
        .pageStyle()
        .navigationBarTitleDisplayMode(.inline)
        .task(id: "\(ruleID)|\(ms.count)|\(store.loaded)") {
            guard store.loaded, let rule else { return }
            prefix = FoldDigest.sharedPrefix(ms.map(\.title))
            runner.load(ruleID, members: ms.map(\.key))
            // 第一次打开、成员变了：现在写（不在后台自动跑）
            if runner.stale && runner.error == nil && !ms.isEmpty { await runner.generate(rule: rule, members: ms) }
        }
    }

    private func header(_ rule: OrganizeRules.Rule, _ ms: [OrganizeMember]) -> some View {
        let unread = ms.filter { !readState.isRead($0.id) }.count
        return VStack(alignment: .leading, spacing: 6) {
            Text(rule.name).font(.heading(26)).foregroundStyle(p.ink)
            Text(["\(ms.count) 篇", unread > 0 ? "\(unread) 篇没读" : "都读过了", FoldList.span(ms.map(\.day))].filter { !$0.isEmpty }.joined(separator: " · "))
                .font(.system(size: 13.5)).foregroundStyle(p.ink2)
        }
        .listRowBackground(Color.clear).listRowSeparator(.hidden)
    }

    @ViewBuilder
    private func digestSection(_ rule: OrganizeRules.Rule, _ ms: [OrganizeMember]) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            if runner.running {
                HStack(spacing: 8) { ProgressView(); Text("\(store.agentName) 正在写这一组的综述…").foregroundStyle(p.ink2) }
                    .font(.system(size: 14))
            } else if let e = runner.error, runner.file == nil || runner.stale {
                Text("综述没写成：\(e)").font(.system(size: 14)).foregroundStyle(p.danger)
                Button("再试一次") { Task { runner.error = nil; await runner.generate(rule: rule, members: ms) } }
                    .font(.system(size: 14, weight: .medium)).foregroundStyle(p.accent).buttonStyle(.plain)
            }
            if let f = runner.file, !runner.running {
                ForEach(Array(f.summary.enumerated()), id: \.offset) { _, para in
                    Text(para).font(.system(size: 15.5)).lineSpacing(5).foregroundStyle(p.ink)
                }
                if runner.stale {
                    Text("这一组有了新文章，上面是之前写的。").font(.system(size: 12.5)).foregroundStyle(p.ink2)
                }
                HStack(alignment: .firstTextBaseline, spacing: 10) {
                    Text("\(store.agentName) 在 \(Self.when(f.writtenAt)) 写的。有新文章进这一组时重写。")
                        .font(.system(size: 12.5)).foregroundStyle(p.ink2)
                    Spacer(minLength: 0)
                    Button("现在重写") { Task { runner.error = nil; await runner.generate(rule: rule, members: ms) } }
                        .font(.system(size: 13, weight: .medium)).foregroundStyle(p.accent).buttonStyle(.plain)
                }
                if let e = runner.error, !runner.stale {
                    Text("重写没成功：\(e)").font(.system(size: 12.5)).foregroundStyle(p.danger)
                }
                if let n = store.note(FoldDigest.path(rule.id)) {
                    Text(n).font(.system(size: 12.5)).foregroundStyle(p.ink2)
                }
            }
        }
        .padding(16)
        .background(p.paper2, in: RoundedRectangle(cornerRadius: 12))
        .overlay(RoundedRectangle(cornerRadius: 12).stroke(p.rule))
        .listRowBackground(Color.clear).listRowSeparator(.hidden)
        .listRowInsets(EdgeInsets(top: 4, leading: 20, bottom: 8, trailing: 20))
    }

    @ViewBuilder
    private func unreadSection(_ ms: [OrganizeMember]) -> some View {
        let unread = ms.filter { !readState.isRead($0.id) }
        if !unread.isEmpty {
            VStack(alignment: .leading, spacing: 8) {
                Text("还没读的").font(.heading(14)).foregroundStyle(p.ink)
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 8) {
                        ForEach(unread.prefix(8)) { m in
                            link(m) {
                                Text(Markdown.latinQuotes(shortTitle(m))).font(.system(size: 13.5)).foregroundStyle(p.ink).lineLimit(1)
                                    .accessibilityLabel(m.title)
                                    .padding(.horizontal, 12).frame(minHeight: 36)
                                    .background(p.paper2, in: Capsule()).overlay(Capsule().stroke(p.rule))
                                    .frame(maxWidth: 260)
                            }
                        }
                    }
                }
                .contentMargins(.horizontal, 0, for: .scrollContent)
            }
            .listRowBackground(Color.clear).listRowSeparator(.hidden)
        }
    }

    @ViewBuilder
    private func listSection(_ ms: [OrganizeMember]) -> some View {
        let themes = runner.file?.themes ?? []
        Picker("怎么排", selection: $byTheme) {
            Text("按主题").tag(true)
            Text("按时间").tag(false)
        }
        .pickerStyle(.segmented)
        .disabled(themes.isEmpty)
        .listRowBackground(Color.clear).listRowSeparator(.hidden)
        if byTheme, !themes.isEmpty {
            let byPath = Dictionary(ms.map { ($0.key, $0) }, uniquingKeysWith: { a, _ in a })
            let shown = Set(themes.flatMap(\.paths))
            ForEach(Array(themes.enumerated()), id: \.offset) { _, t in
                let rows = t.paths.compactMap { byPath[$0] }
                if !rows.isEmpty {
                    Section {
                        ForEach(rows) { row($0) }
                    } header: { sectionHeader("\(t.name) · \(rows.count)") }
                }
            }
            // 综述写好以后才进来的：放在最后（成员变了时会重写）
            let fresh = ms.filter { !shown.contains($0.key) }
            if !fresh.isEmpty {
                Section { ForEach(fresh) { row($0) } } header: { sectionHeader("新进来的 · \(fresh.count)") }
            }
        } else {
            Section { ForEach(ms) { row($0) } } header: { sectionHeader("全部 · \(ms.count)") }
        }
    }

    private func sectionHeader(_ s: String) -> some View {
        Text(s).font(.system(size: 13, weight: .semibold)).foregroundStyle(p.ink2).textCase(nil)
    }

    /// 一行：名字只出现一次，下面一句说明（综述里的 blurb，没有就用一句话摘要）
    private func row(_ m: OrganizeMember) -> some View {
        let blurb = runner.file?.blurbs[m.key] ?? m.tldr
        return link(m) {
            VStack(alignment: .leading, spacing: 4) {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    if !readState.isRead(m.id) {
                        Circle().fill(p.accent).frame(width: 7, height: 7).accessibilityLabel("未读")
                    }
                    Text(Markdown.latinQuotes(shortTitle(m))).font(.heading(16)).foregroundStyle(p.ink).lineSpacing(3)
                        .accessibilityLabel(m.title)
                }
                if !blurb.isEmpty {
                    Text(blurb).font(.system(size: 13.5)).foregroundStyle(p.ink2).lineSpacing(2).lineLimit(2)
                }
                Text(Dates.label(m.day)).font(.system(size: 12.5)).foregroundStyle(p.ink2)
            }
        }
        .listRowBackground(Color.clear).listRowSeparatorTint(p.rule)
    }

    @ViewBuilder
    private func link<L: View>(_ m: OrganizeMember, @ViewBuilder label: @escaping () -> L) -> some View {
        switch m.item {
        case .episode(let e): PlainLink(value: e, label: label)
        case .doc(let d): PlainLink(value: d, label: label)
        }
    }

    /// 行标题去掉这一组标题共同的开头（比如 a16z 的「Investing in 」，规则同电脑 shared_prefix）；无障碍标签用完整标题
    private func shortTitle(_ m: OrganizeMember) -> String {
        FoldDigest.strip(prefix: prefix, from: m.title)
    }

    static func when(_ t: Int) -> String {
        guard t > 0 else { return "之前" }
        let d = Date(timeIntervalSince1970: TimeInterval(t))
        let f = DateFormatter()
        f.locale = Locale(identifier: "zh_CN")
        f.dateFormat = Calendar.current.isDate(d, equalTo: .now, toGranularity: .year) ? "M月d日 HH:mm" : "yyyy年M月d日 HH:mm"
        return f.string(from: d)
    }
}
