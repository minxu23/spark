import SwiftUI
import UIKit

/// 云端公共文章上的划线、批注、读后感，和别人公开的批注、「N 人划过」（v0.7 批 7，docs/云端规格/v0.7-社交与数据主权.md 第三节）。
/// 接口在 Shared/CloudClient.swift 的 CloudNotesAPI，定位在 Shared/PublicSkeleton.swift，标记的纯逻辑在 CloudNoteMarkup.swift。
/// 笔记只在内存里，不落盘、不进 Vault。笔记里的原文和文字一律当纯文本显示，不当 Markdown。

// MARK: 文章里的标记样式（记号和 apply 在 CloudNoteSentinel.swift）

extension CloudMark {
    var uiColor: UIColor {
        switch self {
        case .highlight: UIColor.systemYellow.withAlphaComponent(0.35)
        case .note: UIColor.systemBlue.withAlphaComponent(0.22)
        case .people: UIColor.systemOrange.withAlphaComponent(0.16)
        }
    }
}

extension CloudNoteSentinel {
    /// 去掉块里所有文字里的记号
    static func stripAll(_ blocks: [MDBlock]) -> [MDBlock] {
        blocks.map { b in
            switch b {
            case .heading(let l, let t): .heading(level: l, text: strip(t))
            case .paragraph(let t): .paragraph(strip(t))
            case .bullet(let t, let o, let d): .bullet(strip(t), ordered: o, depth: d)
            case .quote(let t): .quote(strip(t))
            case .code(let t): .code(strip(t))
            case .table(let h, let rows): .table(header: h.map(strip), rows: rows.map { $0.map(strip) })
            case .rule: b
            case .image(let alt, let src): .image(alt: strip(alt), src: strip(src))
            case .caption(let t): .caption(strip(t))
            }
        }
    }

    /// 带记号的块里，不走 inline 排版的几种（代码、图的说明）把记号去掉
    static func clean(_ blocks: [MDBlock]) -> [MDBlock] {
        blocks.map { b in
            switch b {
            case .code(let t): .code(strip(t))
            case .image(let alt, let src): .image(alt: strip(alt), src: src)
            default: b
            }
        }
    }
}

/// 文章页交给 MarkdownView 的笔记操作（环境值 mdCloud）。有它，连着的正文放进可选字的文本框，选字后菜单里是「划线」「批注…」
struct MDCloud {
    var highlight: (_ quote: String, _ before: String) -> Void
    var annotate: (_ quote: String, _ before: String) -> Void
    var people: (_ n: Int) -> Void
}

extension EnvironmentValues {
    @Entry var mdCloud: MDCloud? = nil
}

// MARK: 数据

/// 要写的一条：新批注（带选中的字）、读后感、改一条已有的
struct CloudNoteDraft: Identifiable {
    enum Mode { case newNote(quote: String, before: String), reflection(CloudMyNote?), edit(CloudMyNote) }
    let id = UUID()
    let mode: Mode

    var kind: CloudNoteKind {
        switch mode {
        case .newNote: .note
        case .reflection: .reflection
        case .edit(let n): CloudNoteKind(rawValue: n.kind) ?? .note
        }
    }

    var quote: String? {
        switch mode {
        case .newNote(let q, _): return q
        case .edit(let n): return n.quote.isEmpty ? nil : n.quote
        case .reflection: return nil
        }
    }

    var initialText: String {
        switch mode {
        case .newNote: ""
        case .reflection(let n): n?.text ?? ""
        case .edit(let n): n.text
        }
    }

    var limit: Int { kind == .reflection ? CloudNoteRules.reflectionMax : CloudNoteRules.noteMax }
    var title: String {
        switch mode {
        case .newNote: "批注"
        case .reflection(let n): n == nil ? "写读后感" : "改读后感"
        case .edit(let n): n.kind == CloudNoteKind.reflection.rawValue ? "改读后感" : "改批注"
        }
    }
}

/// 一篇公共文章的笔记。只存内存。取不到（离线、404、服务器不支持）就保持 notes == nil，界面不显示笔记
@MainActor @Observable
final class CloudNotesModel {
    let path: String
    private(set) var notes: CloudNotesView?
    private(set) var doc: PublicNoteDoc?
    /// 标记变了：文章页按它重排
    private(set) var version = 0
    private(set) var busy = false
    /// 列表里的操作（删除、公开、昵称重试）的提示
    var message: String?
    /// 在文章里选字划线的提示（文章页弹一下）
    var quickError: String?
    /// 在文章里点「批注…」后要写的那条
    var draft: CloudNoteDraft?
    var askNickname = false
    @ObservationIgnored private var md = ""
    @ObservationIgnored private var retry: (() async throws -> Void)?

    init(path: String) { self.path = path }

    var available: Bool { notes != nil }
    /// 标记用的源文本（原文转 NFC）。没取到笔记时 nil
    var source: String? { doc?.skeleton.source }

    /// md：这一篇的原文（GET /public/file 的正文，没去文件头）。失败不报错
    func load(md: String) async {
        self.md = md
        guard CloudSession.shared.loggedIn, CloudNoteRules.validDocument(path) else { return }
        guard let v = try? await CloudNotesAPI.view(path: path) else { return }
        await adopt(v)
    }

    private func adopt(_ v: CloudNotesView) async {
        let text = md
        let d = await Task.detached(priority: .userInitiated) { v.doc(md: text) }.value
        notes = v
        doc = d
        version += 1
    }

    private func refresh() async {
        guard let v = try? await CloudNotesAPI.view(path: path) else { return }
        await adopt(v)
    }

    // MARK: 标记

    /// 要画在正文里的标记（范围在 doc.skeleton.source 里）。下标不可信时，我的笔记按文字搜，N 人划过不画
    func marks() -> [CloudNoteMarkup.Mark] {
        guard let notes, let doc else { return [] }
        var out: [CloudNoteMarkup.Mark] = []
        for r in notes.people { if let rg = r.range(in: doc) { out.append(.init(range: rg, style: .people(r.people))) } }
        for n in notes.mine {
            guard n.kind != CloudNoteKind.reflection.rawValue, let rg = n.range(in: doc) else { continue }
            out.append(.init(range: rg, style: n.kind == CloudNoteKind.note.rawValue ? .note : .highlight))
        }
        return out
    }

    /// 带记号的源文本；没有可画的标记时 nil
    func markedSource() -> String? {
        guard let doc else { return nil }
        let m = marks()
        return m.isEmpty ? nil : CloudNoteMarkup.markup(doc.skeleton, marks: m)
    }

    // MARK: 操作

    /// 做一件事、刷新。返回给人看的错误（成功 nil）。昵称没设：记下这件事，等设好昵称重试一次
    @discardableResult
    func run(retried: Bool = false, _ op: @escaping () async throws -> Void) async -> String? {
        guard !busy else { return "上一件事还没做完" }
        busy = true
        defer { busy = false }
        do {
            try await op()
            await refresh()
            return nil
        } catch is CancellationError {
            return nil
        } catch let e as CloudFormError where e.text == CloudNoteRules.nicknameText && !retried {
            retry = op
            askNickname = true
            return nil
        } catch {
            await refresh()          // 例如读后感已经有了：刷新后列表里就看得到
            return cloudMessage(error)
        }
    }

    /// 昵称设置收起以后：设好了就重试刚才那件事一次
    func nicknameClosed() async {
        askNickname = false
        guard let op = retry else { return }
        retry = nil
        guard CloudSession.shared.nickname.name != nil else { return }
        message = await run(retried: true, op)
    }

    func highlight(quote: String, before: String) async {
        let b = doc.map { CloudNoteMarkup.exactBefore($0.skeleton, quote: quote, before: before) } ?? before
        quickError = await run { [path] in _ = try await CloudNotesAPI.highlight(path: path, quote: quote, before: b) }
    }

    func save(_ d: CloudNoteDraft, text: String) async -> String? {
        let path = path
        switch d.mode {
        case .newNote(let q, let before):
            let b = doc.map { CloudNoteMarkup.exactBefore($0.skeleton, quote: q, before: before) } ?? before
            return await run { _ = try await CloudNotesAPI.note(path: path, quote: q, before: b, text: text) }
        case .reflection(let existing):
            if let n = existing { return await run { _ = try await CloudNotesAPI.update(id: n.id, kind: .reflection, text: text) } }
            return await run { _ = try await CloudNotesAPI.reflection(path: path, text: text) }
        case .edit(let n):
            return await run { _ = try await CloudNotesAPI.update(id: n.id, kind: d.kind, text: text) }
        }
    }

    func setPublic(_ n: CloudMyNote, _ on: Bool) async {
        guard let kind = CloudNoteKind(rawValue: n.kind), kind != .highlight else { return }
        message = await run { _ = try await CloudNotesAPI.update(id: n.id, kind: kind, visibility: on ? "public" : "private") }
    }

    func delete(_ n: CloudMyNote) async {
        message = await run { try await CloudNotesAPI.delete(id: n.id) }
    }

    // MARK: 列表

    /// 我的：读后感在前，再按文中位置，原文已变的排最后
    var mine: [CloudMyNote] {
        (notes?.mine ?? []).sorted { a, b in
            func rank(_ n: CloudMyNote) -> Int { n.kind == CloudNoteKind.reflection.rawValue ? 0 : (n.stale ? 2 : 1) }
            if rank(a) != rank(b) { return rank(a) < rank(b) }
            if rank(a) == 1 { return (a.start ?? Int.max, b.updatedAt) < (b.start ?? Int.max, a.updatedAt) }
            return a.updatedAt > b.updatedAt
        }
    }

    var others: [CloudOtherNote] { notes?.others ?? [] }
    var reflection: CloudMyNote? { notes?.mine.first { $0.kind == CloudNoteKind.reflection.rawValue } }
}

// MARK: 笔记列表

struct CloudNotesSheet: View {
    let model: CloudNotesModel
    /// 点一条：回到文章里它的位置（文章页收起这个表、滚过去，找不到不处理）
    let jump: (_ quote: String) -> Void
    @Environment(\.dismiss) private var dismiss
    @Environment(\.palette) private var p
    @State private var editing: CloudNoteDraft?
    @State private var confirmDelete: CloudMyNote?

    var body: some View {
        NavigationStack {
            List {
                if let m = model.message { Section { Text(m).foregroundStyle(p.danger) } }
                Section("我的") {
                    if model.reflection == nil {
                        Button { editing = CloudNoteDraft(mode: .reflection(nil)) } label: {
                            Label("写读后感", systemImage: "square.and.pencil").frame(minHeight: 44, alignment: .leading)
                        }
                    }
                    ForEach(model.mine) { n in mineRow(n) }
                    if model.mine.isEmpty {
                        Text("还没有笔记。在文章里选中文字，可以划线、批注。").font(.system(size: 14)).foregroundStyle(p.ink2)
                    }
                }
                Section("别人公开的") {
                    ForEach(model.others) { n in otherRow(n) }
                    if model.others.isEmpty { Text("还没有人公开批注。").font(.system(size: 14)).foregroundStyle(p.ink2) }
                }
            }
            .navigationTitle("笔记").navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("完成") { dismiss() } } }
            .disabled(model.busy)
            .sheet(item: $editing) { CloudNoteEditor(model: model, draft: $0) }
            .sheet(isPresented: Binding(get: { model.askNickname }, set: { if !$0 { model.askNickname = false; Task { await model.nicknameClosed() } } })) { CloudNicknameSheet() }
            .confirmationDialog("删除这条笔记？", isPresented: Binding(get: { confirmDelete != nil }, set: { if !$0 { confirmDelete = nil } }),
                                titleVisibility: .visible, presenting: confirmDelete) { n in
                Button("删除", role: .destructive) { Task { await model.delete(n) } }
                Button("取消", role: .cancel) {}
            } message: { _ in Text("删除后不能恢复。") }
        }
    }

    private func label(_ kind: String) -> String {
        switch kind {
        case CloudNoteKind.highlight.rawValue: "划线"
        case CloudNoteKind.reflection.rawValue: "读后感"
        default: "批注"
        }
    }

    private func mineRow(_ n: CloudMyNote) -> some View {
        let canJump = n.kind != CloudNoteKind.reflection.rawValue && !n.stale && !n.quote.isEmpty
        return HStack(alignment: .top, spacing: 8) {
            Button { if canJump { jump(n.quote) } } label: {
                VStack(alignment: .leading, spacing: 6) {
                    HStack(spacing: 8) {
                        Text(label(n.kind)).font(.system(size: 13, weight: .medium)).foregroundStyle(p.ink2)
                        if n.isPublic { Text("公开").font(.system(size: 12)).foregroundStyle(p.accent) }
                        if n.stale { Text("原文已变").font(.system(size: 12)).foregroundStyle(p.danger) }
                    }
                    if !n.quote.isEmpty { Text(verbatim: n.quote).font(.system(size: 15)).foregroundStyle(p.ink2).lineLimit(4) }
                    if !n.text.isEmpty { Text(verbatim: n.text).font(.system(size: 16)).foregroundStyle(p.ink) }
                }
                .frame(maxWidth: .infinity, alignment: .leading).frame(minHeight: 44)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            Menu {
                if n.kind != CloudNoteKind.highlight.rawValue {
                    Button { editing = CloudNoteDraft(mode: .edit(n)) } label: { Label("修改文字", systemImage: "pencil") }
                    Button { Task { await model.setPublic(n, !n.isPublic) } } label: {
                        Label(n.isPublic ? "改为私有" : "公开", systemImage: n.isPublic ? "lock" : "globe")
                    }
                }
                Button(role: .destructive) { confirmDelete = n } label: { Label("删除", systemImage: "trash") }
            } label: {
                Image(systemName: "ellipsis.circle").font(.system(size: 20)).frame(width: 44, height: 44)
            }
            .accessibilityLabel("更多")
        }
        .swipeActions(edge: .trailing) { Button("删除", role: .destructive) { confirmDelete = n } }
    }

    private func otherRow(_ n: CloudOtherNote) -> some View {
        let canJump = n.kind != CloudNoteKind.reflection.rawValue && !n.quote.isEmpty
        return Button { if canJump { jump(n.quote) } } label: {
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 8) {
                    Text(verbatim: n.nickname).font(.system(size: 14, weight: .medium)).foregroundStyle(p.ink)
                    Text(label(n.kind)).font(.system(size: 12)).foregroundStyle(p.ink2)
                }
                if !n.quote.isEmpty { Text(verbatim: n.quote).font(.system(size: 15)).foregroundStyle(p.ink2).lineLimit(4) }
                if !n.text.isEmpty { Text(verbatim: n.text).font(.system(size: 16)).foregroundStyle(p.ink) }
            }
            .frame(maxWidth: .infinity, alignment: .leading).frame(minHeight: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }
}

// MARK: 写批注、读后感

struct CloudNoteEditor: View {
    let model: CloudNotesModel
    let draft: CloudNoteDraft
    @Environment(\.dismiss) private var dismiss
    @Environment(\.palette) private var p
    @State private var text = ""
    @State private var error: String?
    @State private var saving = false

    private var used: Int { CloudNoteMarkup.count(text) }
    private var problem: String? { CloudNoteRules.textProblem(kind: draft.kind, text: text) }

    var body: some View {
        NavigationStack {
            Form {
                if let q = draft.quote {
                    Section("原文") { Text(verbatim: q).font(.system(size: 15)).foregroundStyle(p.ink2).lineLimit(8) }
                }
                Section {
                    TextEditor(text: $text).frame(minHeight: 160).accessibilityLabel(draft.kind == .reflection ? "读后感" : "批注")
                } footer: {
                    HStack(alignment: .top) {
                        if let error { Text(error).foregroundStyle(p.danger) }
                        Spacer()
                        Text("\(used) / \(draft.limit)").monospacedDigit().foregroundStyle(used > draft.limit ? p.danger : p.ink2)
                    }
                }
            }
            .navigationTitle(draft.title).navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("取消") { dismiss() }.disabled(saving) }
                ToolbarItem(placement: .confirmationAction) {
                    Button(saving ? "请稍等…" : "保存") { Task { await save() } }.disabled(saving || problem != nil)
                }
            }
            .interactiveDismissDisabled(saving)
            .onAppear { if text.isEmpty { text = draft.initialText } }
        }
    }

    private func save() async {
        guard !saving else { return }
        saving = true
        defer { saving = false }
        if let e = await model.save(draft, text: text) { error = e } else { dismiss() }
    }
}

// MARK: 设置：计入「N 人划过」

/// 设置页云端一节里的一行：我的划线算不算进别人看到的「N 人划过」。服务器没有这个接口、取不到时不显示
struct CloudSocialRow: View {
    @Environment(\.palette) private var p
    @State private var session = CloudSession.shared
    @State private var on: Bool?
    @State private var saving = false
    @State private var problem: String?

    var body: some View {
        Group {
            if let on {
                Rectangle().fill(p.rule.opacity(0.7)).frame(height: 0.5)
                Toggle(isOn: Binding(get: { on }, set: { v in Task { await set(v) } })) {
                    Text("计入「N 人划过」").foregroundStyle(p.ink)
                }
                .disabled(saving)
                .frame(minHeight: 48)
                Text(problem ?? "打开后，你的划线会算进别人看到的「N 人划过」，只显示人数，不显示是谁。")
                    .font(.system(size: 12.5)).foregroundStyle(problem == nil ? p.ink2 : p.danger).padding(.bottom, 10)
            }
        }
        .task(id: session.generation) { on = try? await CloudNotesAPI.countHighlights() }
    }

    private func set(_ v: Bool) async {
        guard let old = on, !saving else { return }
        saving = true
        problem = nil
        on = v
        defer { saving = false }
        do { on = try await CloudNotesAPI.setCountHighlights(v) } catch is CancellationError { on = old } catch { on = old; problem = cloudMessage(error) }
    }
}
