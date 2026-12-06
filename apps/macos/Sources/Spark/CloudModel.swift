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

    func webView(_ webView: WKWebView, start urlSchemeTask: WKURLSchemeTask) {
        let id = ObjectIdentifier(urlSchemeTask)
        guard let url = urlSchemeTask.request.url, let req = CloudLogic.imageRequest(url) else {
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
final class CloudReaderPane: NSObject, WKNavigationDelegate, WKUIDelegate {
    let webView: WKWebView
    private let images = CloudImageSchemeHandler()
    private var gate = CloudLogic.NavGate(base: SparkServer.baseURL)

    override init() {
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()       // 云端文章不落盘
        config.setURLSchemeHandler(images, forURLScheme: CloudLogic.imageScheme)
        webView = WKWebView(frame: .zero, configuration: config)
        webView.setValue(false, forKey: "drawsBackground")
        super.init()
        webView.navigationDelegate = self
        webView.uiDelegate = self
    }

    func show(html: String) {
        gate.arm()
        webView.loadHTMLString(html, baseURL: SparkServer.baseURL)
    }

    func clear() {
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
    enum Part: Hashable { case latest, follow }
    enum ReadState: Equatable { case idle, loading, ready(fromCache: Bool), failed(String) }
    struct Meta: Equatable {
        let path: String
        let title: String
        let subName: String
        let date: String
    }

    @Published var part: Part = .latest
    @Published var picked: String?
    @Published private(set) var state: ReadState = .idle
    @Published private(set) var meta: Meta?
    @Published private(set) var sourceURL: URL?
    let reader = CloudReaderPane()
    private var loadTask: Task<Void, Never>?
    private var refreshTask: Task<Void, Never>?

    /// 选中一篇：取正文、交给本机服务渲染、显示
    func open(_ item: CloudLatestItem) {
        loadTask?.cancel()
        lastItem = item
        meta = Meta(path: item.path, title: item.title, subName: item.subName, date: item.date)
        sourceURL = nil
        state = .loading
        let gen = CloudSession.shared.generation
        loadTask = Task { [weak self] in
            do {
                let r = try await CloudStore.shared.article(item.path)
                let html = try await CloudRender.render(markdown: r.text, path: item.path)
                guard let self, !Task.isCancelled, self.meta?.path == item.path, CloudSession.shared.generation == gen else { return }
                self.reader.show(html: html)
                self.sourceURL = CloudLogic.sourceURL(markdown: r.text)
                self.state = .ready(fromCache: r.fromCache)
            } catch is CancellationError {
            } catch {
                guard let self, !Task.isCancelled, self.meta?.path == item.path else { return }
                self.state = .failed((error as? CloudRenderError)?.text ?? cloudMessage(error))
            }
        }
    }

    /// 最近一次 open 的那篇（加载失败后「重试」、⌘R 用）
    private var lastItem: CloudLatestItem?
    /// reset 时的会话代号：CloudView 出现时比一下，不同说明不在云端页时换过服务器或重新登录
    private var seenGeneration = CloudSession.shared.generation

    /// 加载失败后重试同一篇（picked 没变，onChange 不会再触发）
    func retry() {
        if let lastItem { open(lastItem) }
    }

    func resetIfStale() {
        if seenGeneration != CloudSession.shared.generation { reset() }
    }

    /// 退出登录、换服务器、登录过期：丢掉当前文章
    func reset() {
        loadTask?.cancel(); loadTask = nil
        seenGeneration = CloudSession.shared.generation
        lastItem = nil
        picked = nil; meta = nil; sourceURL = nil; state = .idle
        reader.clear()
    }

    /// ⌘R：刷新当前这一页的列表
    func refresh() {
        guard CloudSession.shared.loggedIn else { return }
        if case .failed = state { retry() }   // 正文没打开：⌘R 也重试这一篇
        refreshTask?.cancel()
        refreshTask = Task {
            if part == .latest { await CloudStore.shared.reloadLatest() } else { await CloudStore.shared.reloadCatalog() }
        }
    }

    /// 上一篇、下一篇（菜单「前往」）
    func step(_ delta: Int) {
        guard part == .latest else { return }
        let list = CloudStore.shared.latest
        guard let at = list.firstIndex(where: { $0.path == picked }), list.indices.contains(at + delta) else { return }
        picked = list[at + delta].path
    }
}
