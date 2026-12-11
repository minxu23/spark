import SwiftUI

/// 备注的界面：写备注的面板（RemarkSheet）、阅读页和节目页上显示备注的卡片（RemarkCard）、列表行上的小标记（RemarkMark），
/// 以及存手机写的、还没交给电脑的备注的 RemarkStore（要用 Vault、任务队列，所以不放进只用 Foundation 的 RemarkOps.swift）。
/// 规则（键怎么算、冲突、副本什么时候删）在 RemarkOps.swift、RemarkIndex.swift；规格 docs/规格-备注与智能助手.md。
///
/// 剪藏、论文、剪藏写法的信息文章的备注在文件里（DocEdit.noted + Vault.saveEdited，不要求配对）；
/// 播客单集、演讲、来源文件夹的备注在电脑的 Spark/.remarks.json 里，手机读它（RemarkIndex），写走任务 remark_set。
@MainActor
@Observable
final class RemarkStore {
    static let shared = RemarkStore()

    private(set) var index = RemarkIndex()
    /// 手机写了、还没落定的备注（键是 Target.key）
    private(set) var overlays: [String: RemarkOps.Overlay] = [:]
    /// 电脑没接受时给人看的一句（键是 Target.key），下次写或点掉就没了
    private(set) var notices: [String: String] = [:]

    @ObservationIgnored private var stamp: String?
    @ObservationIgnored private var lastSync: Double?
    @ObservationIgnored private weak var vault: Vault?

    init() { overlays = Self.load() }

    // MARK: 读

    /// 同步完、打开页面时调：索引文件没变就不重读。顺带把能落定的副本落定
    func refresh(_ vault: Vault) {
        self.vault = vault
        lastSync = vault.lastSync?.timeIntervalSince1970
        let s = vault.libraryStamp(RemarkIndex.filePath)
        if s != stamp {
            stamp = s
            let fresh = RemarkIndex(json: vault.localText(RemarkIndex.filePath))
            if fresh != index { index = fresh }
        }
        settle()
    }

    private func folderExists(_ rel: String) -> Bool {
        guard let vault else { return false }
        let prefix = "Spark/" + rel + "/"
        return vault.tree.keys.contains { $0.hasPrefix(prefix) }
    }

    /// 笔记库里（电脑那份，同步来的）这个目标现在的备注，不含手机上还没交的
    func syncedNote(_ t: RemarkOps.Target) -> String {
        if t.kind == "item" { return index.itemNote(folder: t.folder, id: t.id, exists: folderExists) }
        return index.sourceNote(rel: t.rel, exists: folderExists, existing: { [weak self] in self?.vault?.library.shows.map(\.rel) ?? [] })
    }

    /// 界面上显示的备注：手机上还没落定的写的优先
    func note(_ t: RemarkOps.Target) -> String { RemarkOps.displayed(synced: syncedNote(t), overlay: overlays[t.key]) }

    /// 一期节目、演讲的备注
    func itemNote(of e: Episode) -> String { note(Self.target(e)) }
    func sourceNote(of show: Show) -> String { note(.source(rel: show.rel)) }

    static func target(_ e: Episode) -> RemarkOps.Target {
        .item(folder: PathRules.sparkRel(e.showID) ?? e.showID, id: e.entryID)
    }

    /// 列表行有没有备注：剪藏写法的信息文章看文件头（Episode.headerNote），别的看电脑的备注索引和手机上的副本
    func hasNote(_ e: Episode) -> Bool {
        if !e.headerNote.isEmpty { return true }
        return !itemNote(of: e).isEmpty
    }

    enum Status: Equatable {
        case none
        case waiting                         // 在队列里、或交上去了等同步带回来
        case local                           // 没交给电脑（解除了配对）
        case conflict(mine: String, cur: String)
        case notice(String)                  // 电脑没接受
    }

    func status(_ t: RemarkOps.Target) -> Status {
        if let o = overlays[t.key] {
            if let c = o.conflict { return .conflict(mine: o.note, cur: c) }
            if o.local == true || o.queueID == nil { return .local }
            return .waiting
        }
        if let n = notices[t.key] { return .notice(n) }
        return .none
    }

    // MARK: 写

    enum Outcome: Equatable {
        case saved
        case notPaired
        case tooLong(Int)
        case failed(String)

        /// 面板里给人看的一句；存好了是 nil
        var message: String? {
            switch self {
            case .saved: nil
            case .notPaired: "先在设置里和电脑配对，备注才能交给电脑"
            case .tooLong(let n): "备注 \(n) 字，最多 \(RemarkOps.maxLen) 字，电脑不收更长的"
            case .failed(let why): why
            }
        }
    }

    /// 写（或清除：raw 是空串）播客单集、演讲、来源文件夹的备注。先记副本让界面马上显示，再排任务交给电脑。
    /// base_note 是写的时候界面上看到的备注（连着改两次，第二次的基准是第一次写的），电脑按它判断有没有人在别处改过。
    /// 没配对：什么都不记，返回 notPaired，面板里的字留着
    func save(_ t: RemarkOps.Target, raw: String, what: String) -> Outcome {
        let n: String
        switch RemarkOps.check(raw) {
        case .tooLong(let c): return .tooLong(c)
        case .ok(let v): n = v
        }
        let shown = note(t)
        let o = overlays[t.key]
        if RemarkOps.same(n, shown), o?.conflict == nil { notices[t.key] = nil; return .saved }   // 没改
        guard ServerTasks.isPaired else { return .notPaired }
        return enqueue(t, note: n, base: o?.conflict ?? shown, what: what)
    }

    private func enqueue(_ t: RemarkOps.Target, note n: String, base: String, what: String) -> Outcome {
        let op = RemarkOps.newOpID()
        let task = RemarkOps.task(opID: op, target: t, note: n, base: base)
        guard let q = ServerTasks.enqueue((title: RemarkOps.title(String(what.prefix(24)), clear: n.isEmpty), task: task), path: RemarkOps.queuePath) else {
            return ServerTasks.isPaired ? .failed("没排进队列，再试一次") : .notPaired
        }
        overlays[t.key] = RemarkOps.Overlay(target: t, note: n, base: base, opID: op, queueID: q, at: Date().timeIntervalSince1970)
        notices[t.key] = nil
        persist()
        if ServerTasks.transport != nil { Task { await ServerTasks.drain(); self.settle() } }
        return .saved
    }

    /// 电脑上改过、点「用我的」：带电脑现在的备注当新的基准重交一次
    @discardableResult
    func useMine(_ t: RemarkOps.Target, what: String) -> Outcome {
        guard let o = overlays[t.key], let cur = o.conflict else { return .saved }
        guard ServerTasks.isPaired else { return .notPaired }
        return enqueue(t, note: o.note, base: cur, what: what)
    }

    /// 点「用电脑的」、「不要这条」：副本删掉，以笔记库里的为准（电脑的新值同步来之前先显示旧的）
    func dropOverlay(_ t: RemarkOps.Target) {
        guard overlays[t.key] != nil || notices[t.key] != nil else { return }
        overlays[t.key] = nil
        notices[t.key] = nil
        persist()
    }

    // MARK: 落定

    /// 按队列、终结记录、同步来的索引把能落定的副本落定（规则见 RemarkOps.settle）
    func settle() {
        guard !overlays.isEmpty else { return }
        let queued = ServerSync.queuedIDs()
        let recs = Self.records()
        var changed = false
        for (k, o) in overlays {
            let r = o.queueID.flatMap { recs[$0] }
            switch RemarkOps.settle(o, synced: syncedNote(o.target), queued: queued, record: r, lastSync: lastSync) {
            case .keep:
                break
            case .local:
                if o.local != true { overlays[k]?.local = true; changed = true }
            case .drop:
                overlays[k] = nil; notices[k] = nil; changed = true
            case .conflict(let cur):
                if o.conflict != cur { overlays[k]?.conflict = cur; changed = true }
            case .rejected(let why):
                overlays[k] = nil; notices[k] = "没交成：电脑没接受（\(why)）"; changed = true
            }
        }
        if changed { persist() }
    }

    /// 任务的终结记录（ServerTasks 状态文件）→ RemarkOps.Record
    nonisolated static func records() -> [String: RemarkOps.Record] {
        var out: [String: RemarkOps.Record] = [:]
        for r in ServerTasks.loadRecords() where r.type == RemarkOps.taskType {
            let res = r.result.flatMap { try? JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any] }
            let local = r.state == ServerTasks.localState
            out[r.queueID] = RemarkOps.Record(accepted: !r.id.isEmpty, failed: local ? nil : r.failed, local: local,
                                              status: res?["status"] as? String, cur: res?["cur"] as? String, at: r.at)
        }
        return out
    }

    // MARK: 存盘（App 自己的存储，不在笔记库里）

    nonisolated static var fileURL: URL { Fixture.support(URL.applicationSupportDirectory).appending(path: "remark-overlays.json") }

    nonisolated static func load() -> [String: RemarkOps.Overlay] {
        guard let data = try? Data(contentsOf: fileURL), let list = try? JSONDecoder().decode([RemarkOps.Overlay].self, from: data) else { return [:] }
        return Dictionary(list.map { ($0.key, $0) }, uniquingKeysWith: { a, b in a.at >= b.at ? a : b })
    }

    private func persist() {
        try? FileManager.default.createDirectory(at: Self.fileURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        if let data = try? JSONEncoder().encode(Array(overlays.values)) { try? data.write(to: Self.fileURL, options: .atomic) }
    }
}

/// 列表行上有备注的小标记
struct RemarkMark: View {
    @Environment(\.palette) private var p
    var body: some View {
        Image(systemName: "note.text").font(.caption2).foregroundStyle(p.ink2).accessibilityLabel("有备注")
    }
}

/// 阅读页标题下面、节目页头上显示备注的卡片：点一下改；电脑那边的状态（等着交、没交给电脑、冲突、没接受）写在下面。
/// 剪藏、论文这类备注在文件里，没有状态（target 是 nil）
struct RemarkCard: View {
    let note: String
    var target: RemarkOps.Target?
    /// 「这篇」「这个来源」：冲突提示里用
    var noun = "这篇"
    var what = ""
    let onEdit: () -> Void
    @Environment(\.palette) private var p
    @State private var store = RemarkStore.shared

    private var status: RemarkStore.Status { target.map { store.status($0) } ?? .none }

    var body: some View {
        if !note.isEmpty || status != .none {
            VStack(alignment: .leading, spacing: 8) {
                if !note.isEmpty {
                    Button(action: onEdit) {
                        HStack(alignment: .firstTextBaseline, spacing: 8) {
                            Image(systemName: "note.text").foregroundStyle(p.ink2).accessibilityHidden(true)
                            Text(note).font(.subheadline).foregroundStyle(p.ink).multilineTextAlignment(.leading)
                            Spacer(minLength: 0)
                        }
                        .tapTarget()
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("备注：\(note)")
                    .accessibilityHint("点两下编辑")
                }
                statusView
            }
            .padding(.horizontal, 14).padding(.vertical, 8)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(p.chip, in: RoundedRectangle(cornerRadius: 10))
            .padding(.bottom, 10)
        }
    }

    @ViewBuilder
    private var statusView: some View {
        switch status {
        case .none:
            EmptyView()
        case .waiting:
            line("等着交给电脑")
        case .local:
            line("只在这台手机上，没交给电脑")
            if let t = target { action("不要这条") { store.dropOverlay(t) } }
        case .conflict(_, let cur):
            line("电脑上改过\(noun)的备注，你写的这版没交上。电脑上现在是：\(cur.isEmpty ? "（没有备注）" : cur)")
            if let t = target {
                HStack(spacing: 16) {
                    action("用我的") { store.useMine(t, what: what) }
                    action("用电脑的") { store.dropOverlay(t) }
                }
            }
        case .notice(let text):
            line(text)
            if let t = target { action("知道了") { store.dropOverlay(t) } }
        }
    }

    private func line(_ text: String) -> some View {
        Text(text).font(.footnote).foregroundStyle(p.ink2).fixedSize(horizontal: false, vertical: true)
    }

    private func action(_ title: String, _ run: @escaping () -> Void) -> some View {
        Button(action: run) { Text(title).font(.subheadline.weight(.medium)).tapTarget() }
            .buttonStyle(.plain).foregroundStyle(p.accent)
    }
}

/// 写备注的面板：多行输入，保存、清除备注、取消。从底部弹出，iPhone 和 iPad 同一个视图。
/// onSave 返回 nil 是存好了（面板关掉），返回一句话是没存上（面板留着、字不丢，把原因写在输入框下面）
struct RemarkSheet: View {
    let what: String
    let current: String
    /// 面板里多写的一句（比如冲突时电脑上现在的备注）
    var hint: String?
    let onSave: (String) -> String?
    @State private var text: String
    @State private var error: String?
    @FocusState private var focused: Bool
    @Environment(\.palette) private var p
    @Environment(\.dismiss) private var dismiss

    init(what: String, current: String, hint: String? = nil, onSave: @escaping (String) -> String?) {
        self.what = what
        self.current = current
        self.hint = hint
        self.onSave = onSave
        _text = State(initialValue: current)
    }

    private var count: Int { RemarkOps.length(RemarkOps.normalize(text)) }
    private var tooLong: Bool { count > RemarkOps.maxLen }
    private var canSave: Bool { !tooLong && !RemarkOps.same(text, current) }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 10) {
                    TextField("写一条备注", text: $text, axis: .vertical)
                        .lineLimit(4...12)
                        .font(.body)
                        .foregroundStyle(p.ink)
                        .focused($focused)
                        .padding(.horizontal, 12).padding(.vertical, 10)
                        .background(p.paper2, in: RoundedRectangle(cornerRadius: 10))
                        .overlay(RoundedRectangle(cornerRadius: 10).stroke(p.rule))
                        .accessibilityLabel("备注")
                    HStack(alignment: .firstTextBaseline) {
                        Text("换行会变成空格。分享到云端时备注不会带上。").font(.footnote).foregroundStyle(p.ink2)
                        Spacer(minLength: 8)
                        Text("\(count) / \(RemarkOps.maxLen)").font(.footnote.monospacedDigit())
                            .foregroundStyle(tooLong ? Color.red : p.ink2)
                            .accessibilityLabel("已写 \(count) 字，最多 \(RemarkOps.maxLen) 字")
                    }
                    if tooLong {
                        Text("超过 \(RemarkOps.maxLen) 字，电脑不收，请删减。").font(.footnote).foregroundStyle(.red)
                    }
                    if let hint { Text(hint).font(.footnote).foregroundStyle(p.ink2) }
                    if let error { Text(error).font(.footnote).foregroundStyle(.red).accessibilityAddTraits(.isStaticText) }
                    if !current.isEmpty {
                        Button(role: .destructive) { run("") } label: {
                            Text("清除备注").frame(maxWidth: .infinity, alignment: .leading).tapTarget()
                        }
                    }
                }
                .padding(.horizontal, 20).padding(.top, 8).padding(.bottom, 16)
            }
            .background(p.paper.ignoresSafeArea())
            .navigationTitle("\(what)的备注").navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("取消") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) { Button("保存") { run(text) }.disabled(!canSave) }
            }
        }
        .presentationDetents([.medium, .large])
        .presentationDragIndicator(.visible)
        .onAppear { focused = true }
    }

    private func run(_ value: String) {
        if let why = onSave(value) { error = why } else { dismiss() }
    }
}
