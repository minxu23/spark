import AppKit
import SwiftUI
import WebKit

/// 「云端」阅读页：独立的不落盘数据存储，只放行第一次加载和页内 # 跳转，图片走 spark-cloud-img: 协议。
/// 云端内容不进「最新」、搜索、笔记库，不写本机文件（缓存由 CloudCache 管）。

// MARK: 渲染（本机服务，只收 Markdown、回 HTML，看不到令牌）

struct CloudRenderError: Error {
    let text: String
}

enum CloudRender {
    static func render(markdown: String, path: String) async throws -> String {
        try NetGate.check()
        guard let body = CloudLogic.renderBody(markdown: markdown, path: path) else {
            throw CloudRenderError(text: "这一篇太长，没法显示")
        }
        var req = URLRequest(url: SparkServer.baseURL.appendingPathComponent(CloudLogic.renderPath))
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = body
        req.timeoutInterval = 30
        let data: Data, resp: URLResponse
        do { (data, resp) = try await SparkServer.session.data(for: req) } catch is CancellationError { throw CancellationError() } catch {
            if (error as? URLError)?.code == .cancelled { throw CancellationError() }
            throw CloudRenderError(text: "连不上本机的 Spark 服务，窗口底部的状态里可以重新启动")
        }
        guard (resp as? HTTPURLResponse)?.statusCode == 200, let html = String(data: data, encoding: .utf8) else {
            throw CloudRenderError(text: "本机服务没能显示这一篇")
        }
        return html
    }
}

// MARK: spark-cloud-img 协议处理器

/// 按路径取公共库里的图片（带令牌、走缓存）。失败一律回 404，不抛到界面。
/// WebKit 取消任务（stop）后不能再调 didReceive / didFinish，否则崩溃：stop 时从 active 里删掉，回来时先看还在不在
@MainActor
final class CloudImageSchemeHandler: NSObject, WKURLSchemeHandler {
    private var active: [ObjectIdentifier: Task<Void, Never>] = [:]
    /// 「我的」里的文章不取图：关掉后一律回 404
    var enabled = true

    func webView(_ webView: WKWebView, start urlSchemeTask: WKURLSchemeTask) {
        let id = ObjectIdentifier(urlSchemeTask)
        guard enabled, let url = urlSchemeTask.request.url, let req = CloudLogic.imageRequest(url) else {
            finish(urlSchemeTask, url: urlSchemeTask.request.url, status: 404, mime: "text/plain", data: Data())
            return
        }
        active[id] = Task { [weak self] in
            let data = await CloudStore.shared.image(req.path)
            guard let self, !Task.isCancelled, self.active[id] != nil else { return }     // 已被 stop：什么都不再调
            self.active[id] = nil
            if let data { self.finish(urlSchemeTask, url: url, status: 200, mime: req.mime, data: data) }
            else { self.finish(urlSchemeTask, url: url, status: 404, mime: "text/plain", data: Data()) }
        }
    }

    func webView(_ webView: WKWebView, stop urlSchemeTask: WKURLSchemeTask) {
        let id = ObjectIdentifier(urlSchemeTask)
        active[id]?.cancel()
        active[id] = nil
    }

    private func finish(_ task: WKURLSchemeTask, url: URL?, status: Int, mime: String, data: Data) {
        let u = url ?? URL(string: "\(CloudLogic.imageScheme):///")!
        let headers = ["Content-Type": mime, "Content-Length": String(data.count), "Cache-Control": "no-store"]
        guard let resp = HTTPURLResponse(url: u, statusCode: status, httpVersion: "HTTP/1.1", headerFields: headers) else { return }
        task.didReceive(resp)
        task.didReceive(data)
        task.didFinish()
    }
}

// MARK: 网页

@MainActor
final class CloudReaderPane: NSObject, WKNavigationDelegate, WKUIDelegate, CloudNotesPage {
    let webView: WKWebView
    private let images = CloudImageSchemeHandler()
    private var gate = CloudLogic.NavGate(base: SparkServer.baseURL)
    /// 页面加载完了没有（笔记的标记要等它）。show、clear 时置 false，didFinish 置 true
    private var loaded = false
    private var waiting: [@MainActor () -> Void] = []
    /// 正文里有没有选中的字（页面脚本通知）
    var onSelection: (Bool) -> Void = { _ in }

    override init() {
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()       // 云端文章不落盘
        config.setURLSchemeHandler(images, forURLScheme: CloudLogic.imageScheme)
        // 划线标记脚本：随应用打包的固定文字，不含文章内容；通知只带一个布尔值
        config.userContentController.addUserScript(WKUserScript(source: CloudNotesScript.library, injectionTime: .atDocumentEnd, forMainFrameOnly: true))
        webView = WKWebView(frame: .zero, configuration: config)
        webView.setValue(false, forKey: "drawsBackground")
        super.init()
        config.userContentController.add(SelectionRelay(self), name: CloudNotesScript.handlerName)
        webView.navigationDelegate = self
        webView.uiDelegate = self
    }

    private final class SelectionRelay: NSObject, WKScriptMessageHandler {
        weak var pane: CloudReaderPane?
        init(_ pane: CloudReaderPane) { self.pane = pane }
        func userContentController(_ c: WKUserContentController, didReceive message: WKScriptMessage) {
            guard let has = message.body as? Bool else { return }
            Task { @MainActor [weak pane] in pane?.onSelection(has) }
        }
    }

    func afterLoad(_ work: @escaping @MainActor () -> Void) {
        if loaded { work() } else { waiting.append(work) }
    }

    func run(_ script: String) async -> String? {
        guard loaded else { return nil }
        return try? await webView.evaluateJavaScript(script) as? String
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        loaded = true
        let work = waiting
        waiting = []
        for w in work { w() }
    }

    /// 公共文章取图，「我的」里的不取
    func show(html: String, images imagesOn: Bool) {
        images.enabled = imagesOn
        loaded = false; waiting = []
        onSelection(false)
        gate.arm()
        webView.loadHTMLString(html, baseURL: SparkServer.baseURL)
    }

    func clear() {
        loaded = false; waiting = []
        onSelection(false)
        webView.loadHTMLString("", baseURL: nil)         // about:blank
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let decision = gate.decide(url: action.request.url, mainFrame: action.targetFrame?.isMainFrame ?? true,
                                   linkActivated: action.navigationType == .linkActivated, current: webView.url)
        switch decision {
        case .allow: decisionHandler(.allow)
        case .drop: decisionHandler(.cancel)
        case .openExternally:
            if let url = action.request.url { NSWorkspace.shared.open(url) }
            decisionHandler(.cancel)
        }
    }

    // target=_blank 的链接：不开新窗口（上面的策略已经取消了导航）
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? { nil }
}

struct CloudWebHost: NSViewRepresentable {
    let pane: CloudReaderPane
    func makeNSView(context: Context) -> WKWebView { pane.webView }
    func updateNSView(_ view: WKWebView, context: Context) {}
}

// MARK: 状态

@MainActor
final class CloudModel: ObservableObject {
    enum ReadState: Equatable { case idle, loading, ready(fromCache: Bool), failed(String), unsupported(name: String) }
    struct Meta: Equatable {
        let path: String
        let title: String
        let subName: String
        let date: String
        /// 公共库的条目（能推荐）；「我的」里的文件是 false
        var pub = true
        var episodeFiles: [CloudEpisodeFile] = []
        var episodeFilePath: String?
        var readingPath: String { episodeFilePath ?? path }
    }
    /// 读哪一篇：公共库里的一条，或「我的」里的一个文件
    private enum Target {
        case pub(CloudLatestItem, readingPath: String)
        case mine(path: String, title: String)
    }

    @Published var picked: String?
    @Published private(set) var state: ReadState = .idle
    @Published private(set) var meta: Meta?
    @Published private(set) var sourceURL: URL?
    /// 「···」菜单打开的表单和确认框（挂在侧栏上）
    @Published var showFollows = false
    @Published var showNickname = false
    @Published var confirmChange = false
    /// ⌘R 在「我的」里加一，清单重取
    @Published private(set) var mineReload = 0
    let reader: CloudReaderPane
    /// 公共文章上的划线、批注、读后感、「N 人划过」；「计入「N 人划过」」开关
    let notes: CloudNotesModel
    let social = CloudSocialSetting(backend: LiveCloudNotesBackend())
    /// 导出我的数据、注销账号、取消注销（v0.7 批 7b、7c）
    let accountFlow = CloudAccountModel(backend: LiveCloudAccountBackend(), destination: LiveExportDestination())
    private var loadTask: Task<Void, Never>?
    private var refreshTask: Task<Void, Never>?
    private var shownTab: String?

    // MARK: 侧栏

    /// 侧栏「云端」一节的行（没填地址只有一行「连接 Spark Cloud…」）。读会话和目录，界面会跟着变
    func rows() -> [CloudLogic.Row] {
        CloudLogic.sidebarRows(hasEndpoint: CloudSession.shared.endpoint != nil, catalog: CloudStore.shared.catalog)
    }

    init() {
        let pane = CloudReaderPane()
        reader = pane
        notes = CloudNotesModel(backend: LiveCloudNotesBackend(), page: pane)
        pane.onSelection = { [weak notes] in notes?.selectionChanged($0) }
        notes.hasNickname = { CloudSession.shared.nickname.name != nil }
        notes.askNickname = { [weak self] in self?.showNickname = true }
    }

    var account: CloudLogic.Account {
        let s = CloudSession.shared
        return CloudLogic.Account(hasEndpoint: s.endpoint != nil, loggedIn: s.loggedIn, email: s.email,
                                  expires: s.expiresAt, host: s.endpoint?.id ?? "", nickname: s.nickname)
    }

    /// 存着的栏现在没有了：按目录回落（只用来显示和高亮，不写回，存着的「其他」在目录还没取到时不丢）
    func shownTab(_ tab: String) -> String { CloudKinds.shown(tab, catalog: CloudStore.shared.catalog) }

    func logout() {
        accountFlow.sessionChanged()
        CloudSession.shared.logout()
    }

    /// 问过 GET /account 的会话代号（切到别的页再回来不重问）。没问过 CloudView 不显示内容
    @Published var accountCheckedGeneration = -1

    /// 账号在注销中（会话里记着）：云端页换成注销中页
    var closing: CloudClosing? { CloudSession.shared.closing }

    // MARK: 读一篇

    /// 选中公共库里的一条：取正文、交给本机服务渲染、显示
    func open(_ item: CloudLatestItem) { load(.pub(item, readingPath: item.path)) }

    func openEpisodeFile(_ path: String) {
        guard case let .pub(item, current)? = lastTarget, current != path,
              item.episodeFiles.contains(where: { $0.path == path }) else { return }
        load(.pub(item, readingPath: path))
    }

    /// 选中「我的」里的一个文件：GET /private/file，不缓存、不取图
    func openMine(path: String) {
        // 不是 .md：不取、不渲染、不下载、不写盘，右边只写一句话和文件名
        if case .unsupported(let name) = CloudLogic.mineOpen(path) {
            loadTask?.cancel(); loadTask = nil
            notes.reset()
            lastTarget = nil
            meta = nil; sourceURL = nil
            reader.clear()
            state = .unsupported(name: name)
            return
        }
        load(.mine(path: path, title: ((path as NSString).lastPathComponent as NSString).deletingPathExtension))
    }

    private func load(_ target: Target) {
        loadTask?.cancel()
        notes.reset()
        lastTarget = target
        let path: String
        switch target {
        case .pub(let item, let readingPath):
            path = readingPath
            meta = Meta(path: item.path, title: item.title, subName: item.subName, date: item.date,
                        episodeFiles: item.episodeFiles, episodeFilePath: readingPath)
        case .mine(let p, let title):
            path = p
            meta = Meta(path: p, title: title, subName: "我的", date: "", pub: false)
        }
        sourceURL = nil
        state = .loading
        let gen = CloudSession.shared.generation
        loadTask = Task { [weak self] in
            do {
                let text: String, fromCache: Bool, renderPath: String, images: Bool
                switch target {
                case .pub:
                    let r = try await CloudStore.shared.article(path)
                    (text, fromCache, renderPath, images) = (r.text, r.fromCache, path, true)
                case .mine:
                    (text, fromCache, renderPath, images) = (try await CloudPrivate.file(path), false, "", false)
                }
                let shown = { if case .pub = target { return CloudLogic.trimEpisodeFooter(markdown: text) } else { return text } }()
                let html = try await CloudRender.render(markdown: shown, path: renderPath)
                guard let self, !Task.isCancelled, self.meta?.readingPath == path, CloudSession.shared.generation == gen else { return }
                self.reader.show(html: html, images: images)
                self.sourceURL = CloudLogic.sourceURL(markdown: text)
                self.state = .ready(fromCache: fromCache)
                // 公共库的条目取笔记；「我的」里的文件不调
                if case .pub = target { self.notes.begin(path: path, markdown: text) }
            } catch is CancellationError {
            } catch {
                guard let self, !Task.isCancelled, self.meta?.readingPath == path, CloudSession.shared.generation == gen else { return }
                self.state = .failed((error as? CloudRenderError)?.text ?? cloudMessage(error))
            }
        }
    }

    /// 最近一次打开的那篇（加载失败后「重试」、⌘R 用）
    private var lastTarget: Target?
    /// reset 时的会话代号：CloudView 出现时比一下，不同说明不在云端页时换过服务器或重新登录
    private var seenGeneration = CloudSession.shared.generation

    /// 加载失败后重试同一篇（picked 没变，onChange 不会再触发）
    func retry() {
        if let lastTarget { load(lastTarget) }
    }

    func resetIfStale() {
        if seenGeneration != CloudSession.shared.generation { reset() }
    }

    /// 换了一栏：丢掉上一栏打开的那篇
    func tabChanged(_ tab: String) {
        guard shownTab != tab else { return }
        let first = shownTab == nil
        shownTab = tab
        if !first { reset() }
    }

    /// 退出登录、换服务器、登录过期、换栏：丢掉当前文章
    /// 「我的」里这个文件移到回收区了：右边正开着它就关掉，不再重试读它
    func forget(path: String) {
        if meta?.path == path || picked == path { reset() }
    }

    func reset() {
        loadTask?.cancel(); loadTask = nil
        notes.reset()
        seenGeneration = CloudSession.shared.generation
        lastTarget = nil
        picked = nil; meta = nil; sourceURL = nil; state = .idle
        reader.clear()
    }

    /// ⌘R：刷新当前这一栏。「我的」重取清单；种类栏重取最新和目录；「…还在做」的栏没有东西可刷
    func refresh(tab: String) {
        guard CloudSession.shared.loggedIn else { return }
        if case .failed = state { retry() }   // 正文没打开：⌘R 也重试这一篇
        refreshTask?.cancel()
        // 上次没问到昵称、广场（网络错、503）：⌘R 时再问，「推荐」和「设置昵称…」才会出来
        Task {
            await CloudSession.shared.refreshAccount()
            await CloudStore.shared.probeSquareIfUnknown()
        }
        switch CloudLogic.tabBody(tab, catalog: CloudStore.shared.catalog, squareSupported: CloudStore.shared.squareSupported) {
        case .soon: break
        case .mine: mineReload += 1
        case .square: refreshTask = Task { await CloudStore.shared.reloadSquare() }
        case .kind:
            refreshTask = Task {
                await CloudStore.shared.reloadLatest()
                await CloudStore.shared.reloadCatalog()
            }
        }
    }

    /// 上一篇、下一篇（菜单「前往」）：种类栏和广场
    func step(_ delta: Int, tab: String) {
        let store = CloudStore.shared
        let list: [CloudLatestItem]
        switch CloudLogic.tabBody(tab, catalog: store.catalog, squareSupported: store.squareSupported) {
        case .kind(let kind): list = CloudKinds.items(store.latest, kind: kind, catalog: store.catalog)
        case .square: list = store.square.map(\.asLatest)
        default: return
        }
        guard let at = list.firstIndex(where: { $0.path == picked }), list.indices.contains(at + delta) else { return }
        picked = list[at + delta].path
    }
}
