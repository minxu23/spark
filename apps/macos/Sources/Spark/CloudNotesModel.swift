import Foundation

/// 公共文章笔记的联网接口。真实的是 CloudNotesAPI（共用层）；测试换成假的
@MainActor
protocol CloudNotesBackend {
    func view(path: String) async throws -> CloudNotesView
    func highlight(path: String, quote: String, before: String) async throws -> CloudMyNote
    func note(path: String, quote: String, before: String, text: String) async throws -> CloudMyNote
    func reflection(path: String, text: String) async throws -> CloudMyNote
    func update(id: String, kind: CloudNoteKind, text: String?, visibility: String?) async throws -> CloudMyNote
    func delete(id: String) async throws
    func countHighlights() async throws -> Bool
    func setCountHighlights(_ on: Bool) async throws -> Bool
}

struct LiveCloudNotesBackend: CloudNotesBackend {
    func view(path: String) async throws -> CloudNotesView { try await CloudNotesAPI.view(path: path) }
    func highlight(path: String, quote: String, before: String) async throws -> CloudMyNote {
        try await CloudNotesAPI.highlight(path: path, quote: quote, before: before)
    }
    func note(path: String, quote: String, before: String, text: String) async throws -> CloudMyNote {
        try await CloudNotesAPI.note(path: path, quote: quote, before: before, text: text)
    }
    func reflection(path: String, text: String) async throws -> CloudMyNote { try await CloudNotesAPI.reflection(path: path, text: text) }
    func update(id: String, kind: CloudNoteKind, text: String?, visibility: String?) async throws -> CloudMyNote {
        try await CloudNotesAPI.update(id: id, kind: kind, text: text, visibility: visibility)
    }
    func delete(id: String) async throws { try await CloudNotesAPI.delete(id: id) }
    func countHighlights() async throws -> Bool { try await CloudNotesAPI.countHighlights() }
    func setCountHighlights(_ on: Bool) async throws -> Bool { try await CloudNotesAPI.setCountHighlights(on) }
}

/// 阅读页：跑页面脚本、等页面加载完。真实的是 CloudReaderPane；测试换成假的
@MainActor
protocol CloudNotesPage: AnyObject {
    /// 页面加载完就执行；已经加载完就马上执行
    func afterLoad(_ work: @escaping @MainActor () -> Void)
    /// 跑脚本，返回字符串结果（脚本返回 JSON 文本）。页面没加载好、脚本出错：nil
    func run(_ script: String) async -> String?
}

/// 一篇公共文章上的笔记：取、标、新建、改、删。只管公共库的条目（「我的」里的文件不调）。
/// 取不到（离线、404、服务器还不支持）静默：phase 是 .off，界面不显示笔记区、不弹错误。
/// 日志不写笔记原文
@MainActor
final class CloudNotesModel: ObservableObject {
    enum Phase: Equatable { case off, loading, ready }

    struct Editor: Identifiable, Equatable {
        enum Target: Equatable {
            case newNote(CloudNotesLogic.Selection)
            case note(id: String)
            case reflection(id: String?)
        }
        let id = UUID()
        let target: Target
        let kind: CloudNoteKind
        var text: String
    }

    @Published private(set) var phase: Phase = .off
    @Published private(set) var groups = CloudNotesLogic.Groups.empty
    /// 页面能不能标（CSS Custom Highlight API）。不能：列表照常，只是文里没有标记
    @Published private(set) var paintSupported = true
    @Published private(set) var hasSelection = false
    @Published private(set) var busy = false
    @Published var hint: String?
    @Published var panelOpen = false
    @Published var editor: Editor?

    /// 要昵称：打开昵称表单（CloudModel 接上）
    var askNickname: () -> Void = {}
    var hasNickname: () -> Bool = { false }

    private let backend: CloudNotesBackend
    private weak var page: CloudNotesPage?
    private var path: String?
    private var markdown = ""
    private var data: CloudNotesView?
    private var doc: PublicNoteDoc?
    /// 换文章、清空时加一：旧请求回来后丢掉
    private var epoch = 0
    private var pendingRetry: (() async -> Void)?

    init(backend: CloudNotesBackend, page: CloudNotesPage?) {
        self.backend = backend
        self.page = page
    }

    var available: Bool { phase == .ready }
    var buttons: CloudNotesLogic.Buttons { CloudNotesLogic.buttons(available: available, hasSelection: hasSelection, busy: busy) }

    // MARK: 取

    /// 公共文章 ready 之后调。markdown 是服务端那份文章的源文本（算骨架用）
    func begin(path: String, markdown: String) {
        reset()
        guard CloudNoteRules.validDocument(path) else { return }
        self.path = path
        self.markdown = markdown
        phase = .loading
        let t = epoch
        Task { [weak self] in
            guard let self else { return }
            do {
                let v = try await backend.view(path: path)
                guard t == epoch else { return }
                apply(v)
                phase = .ready
            } catch {
                guard t == epoch else { return }
                phase = .off          // 静默：不弹错误
            }
        }
    }

    /// 「我的」里的文件、换栏、退出登录：清掉，不显示笔记区
    func reset() {
        epoch += 1
        path = nil; markdown = ""; data = nil; doc = nil
        groups = .empty; hint = nil; hasSelection = false; busy = false
        panelOpen = false; editor = nil; pendingRetry = nil
        phase = .off
    }

    private func apply(_ v: CloudNotesView) {
        let d = v.doc(md: markdown)
        data = v; doc = d
        groups = CloudNotesLogic.groups(v, doc: d)
        paint()
    }

    private func paint() {
        guard let data, let page else { return }
        let spec = CloudNotesLogic.paintSpec(data, doc: doc)
        let t = epoch
        page.afterLoad { [weak self] in
            guard let self, t == self.epoch, let js = CloudNotesScript.call("apply", spec) else { return }
            Task { @MainActor [weak self] in
                guard let self else { return }
                let r = CloudNotesLogic.parseApply(await page.run(js))
                guard t == self.epoch else { return }
                self.paintSupported = r?.supported ?? false
            }
        }
    }

    /// 改完重新取一遍，再标
    private func refetch(_ t: Int) async {
        guard let path, t == epoch, let v = try? await backend.view(path: path), t == epoch else { return }
        apply(v)
    }

    func selectionChanged(_ has: Bool) { if hasSelection != has { hasSelection = has } }

    // MARK: 新建

    private func readSelection() async -> CloudNotesLogic.Selection? {
        guard let page, let js = CloudNotesScript.call("selection") else { return nil }
        return CloudNotesLogic.parseSelection(await page.run(js))
    }

    func highlightSelection() async {
        guard buttons.highlight, let path else { return }
        guard let sel = await readSelection() else { hint = CloudNotesLogic.noSelection; return }
        if let p = CloudNoteRules.quoteProblem(sel.text) { hint = p; return }
        let backend = backend
        if await mutate({ _ = try await backend.highlight(path: path, quote: sel.text, before: sel.before) }) { await clearSelection() }
    }

    func startNote() async {
        guard buttons.note else { return }
        guard let sel = await readSelection() else { hint = CloudNotesLogic.noSelection; return }
        if let p = CloudNoteRules.quoteProblem(sel.text) { hint = p; return }
        hint = nil
        editor = Editor(target: .newNote(sel), kind: .note, text: "")
    }

    func startReflection() {
        guard buttons.reflection else { return }
        hint = nil
        editor = Editor(target: .reflection(id: groups.reflection?.id), kind: .reflection, text: groups.reflection?.text ?? "")
    }

    func edit(_ row: CloudNotesLogic.Row) {
        guard row.mine, !busy, row.kind != .highlight else { return }
        hint = nil
        editor = Editor(target: row.kind == .reflection ? .reflection(id: row.id) : .note(id: row.id), kind: row.kind, text: row.text)
    }

    func cancelEditor() { editor = nil; hint = nil }

    /// 保存输入框里的字。成功关掉输入框；失败留着，提示在输入框里
    func saveEditor() async {
        guard let e = editor, let path, CloudNotesLogic.canSave(e.text, kind: e.kind, busy: busy) else { return }
        let backend = backend
        let ok: Bool
        switch e.target {
        case .newNote(let sel):
            ok = await mutate({ _ = try await backend.note(path: path, quote: sel.text, before: sel.before, text: e.text) })
            if ok { await clearSelection() }
        case .note(let id):
            ok = await mutate({ _ = try await backend.update(id: id, kind: .note, text: e.text, visibility: nil) })
        case .reflection(let id):
            if let id { ok = await mutate({ _ = try await backend.update(id: id, kind: .reflection, text: e.text, visibility: nil) }) }
            else { ok = await mutate({ _ = try await backend.reflection(path: path, text: e.text) }) }
        }
        if ok { editor = nil; panelOpen = true }
    }

    // MARK: 改、删、公开

    func delete(_ row: CloudNotesLogic.Row) async {
        guard row.mine, !busy else { return }
        let backend = backend
        _ = await mutate({ try await backend.delete(id: row.id) })
    }

    /// 批注、读后感公开或改回私有。划线没有公开开关。公开要先有昵称：没有就打开昵称表单，设好后自动再试一次
    func setPublic(_ row: CloudNotesLogic.Row, _ on: Bool) async {
        guard row.mine, row.kind != .highlight, !busy else { return }
        let backend = backend
        _ = await mutate({ _ = try await backend.update(id: row.id, kind: row.kind, text: nil, visibility: on ? "public" : "private") })
    }

    func jump(_ row: CloudNotesLogic.Row) {
        guard row.located, let page, let js = CloudNotesScript.call("scrollTo", row.id) else { return }
        Task { _ = await page.run(js) }
    }

    private func clearSelection() async {
        hasSelection = false
        if let page, let js = CloudNotesScript.call("clearSelection") { _ = await page.run(js) }
    }

    // MARK: 昵称

    /// 昵称表单关了：设好了就把刚才失败的那一步再做一次（只一次）；没设好就放弃
    func nicknameSheetClosed() {
        guard let retry = pendingRetry else { return }
        pendingRetry = nil
        guard hasNickname() else { return }
        Task { await retry() }
    }

    // MARK: 做一步

    /// 联网改一步，成功后重取。返回成不成功。403 要昵称：记下这一步，打开昵称表单，设好后再试一次
    @discardableResult
    private func mutate(_ op: @escaping () async throws -> Void, retryOnNickname: Bool = true) async -> Bool {
        let t = epoch
        busy = true; hint = nil
        defer { if t == epoch { busy = false } }
        do {
            try await op()
            await refetch(t)
            return t == epoch
        } catch is CancellationError {
            return false
        } catch {
            guard t == epoch else { return false }
            if retryOnNickname, CloudNotesLogic.needsNickname(error) {
                pendingRetry = { [weak self] in _ = await self?.mutate(op, retryOnNickname: false) }
                askNickname()
            } else {
                hint = CloudNotesLogic.message(error)
            }
            return false
        }
    }
}

/// 「计入「N 人划过」」开关的状态：GET/PUT /account/social。默认开（服务端给的值为准）；
/// 拨失败回滚并提示；服务器没有这个接口就不显示
@MainActor
final class CloudSocialSetting: ObservableObject {
    enum State: Equatable { case unknown, unsupported, known(Bool) }

    @Published private(set) var state: State = .unknown
    @Published private(set) var busy = false
    @Published var note: String?
    private let backend: CloudNotesBackend

    init(backend: CloudNotesBackend) { self.backend = backend }

    var isOn: Bool { if case .known(let on) = state { return on } else { return true } }
    var visible: Bool { if case .known = state { return true } else { return false } }

    /// 登录会话的代号（换账号、换服务器会变）：变了就当没问过
    private var session = -1

    func reset() { state = .unknown; note = nil; session = -1 }

    func load(session now: Int) async {
        if session != now { state = .unknown; note = nil; session = now }
        guard state == .unknown else { return }
        do {
            let on = try await backend.countHighlights()
            if session == now, state == .unknown { state = .known(on) }
        } catch CloudError.api(404, _, _, _) {
            if session == now { state = .unsupported }
        } catch {}                    // 离线等：先不显示，下次再问
    }

    func set(_ on: Bool) async {
        guard case .known(let old) = state, !busy, old != on else { return }
        busy = true; note = nil
        state = .known(on)
        defer { busy = false }
        do { state = .known(try await backend.setCountHighlights(on)) }
        catch is CancellationError { state = .known(old) }
        catch { state = .known(old); note = "没能保存「\(CloudNotesLogic.socialTitle)」：" + CloudNotesLogic.message(error) }
    }
}
