import AppKit
import Foundation
import WebKit

/// 保险箱（docs/方案-保险箱.md 第 3 步）：建、解锁、锁上、改密码、列表、阅读、移出、删除、发给模型。
/// 密钥只在服务进程里；App 不存密码。自动锁以服务端为准（10 分钟没有保险箱操作），App 这边：
/// - 侧栏选着「保险箱」时每 15 秒看一次状态（status 不算操作，不续命），发现锁了马上清掉列表和阅读页；
/// - 任何接口回 locked: true 也一样清掉、回到解锁界面；
/// - 退出 App 时请服务锁上（服务可能不是这个 App 起的，退出后还在跑）。
@MainActor
final class VaultModel: ObservableObject {
    struct Status: Decodable, Equatable {
        var exists: Bool
        var locked: Bool
        var count: Int?
        var idle_lock_seconds: Int?
        var locks_in: Int?
        var retry_after: Int?
    }

    struct Entry: Decodable, Identifiable, Hashable {
        let id: String
        var title: String?
        var date: String?
        var source: String?
        var kind: String?
        var path: String?
        var url: String?
        var added_at: String?
        var size: Int?
        var page: String?
        var error: String?
        /// 文件里没有「## 摘要」（服务端 vault_safe.list_items）：菜单叫「写摘要」；旧服务没有这个字段，按有摘要算
        var lacks_summary: Bool?

        var shownTitle: String { (title ?? "").isEmpty ? "（没有标题）" : title! }
    }

    private struct ItemsReply: Decodable { let items: [Entry] }

    @Published private(set) var status: Status?
    @Published private(set) var items: [Entry] = []
    @Published var picked: String? { didSet { if picked != oldValue { openPicked() } } }
    /// 解锁、建保险箱界面上的错误
    @Published var gateError: String?
    /// 列表、阅读页上的错误和结果（移出、删除、发给模型）
    @Published var notice: String?
    @Published private(set) var busy = false
    /// 输错太多时还要等几秒（每秒减一）
    @Published private(set) var retryLeft = 0
    /// 发给模型的任务：进度那句话
    @Published private(set) var jobPhase: String?
    /// 文章「更多」里点了「放进保险箱」、保险箱还锁着：解锁框弹出来，解开后接着放进
    @Published var unlockSheetVisible = false
    private(set) var pendingPut: String?
    /// 放进以后告诉 AppModel 刷新列表、挪到下一篇
    var onPut: ((String) -> Void)?

    /// 保险箱阅读页单独一个 WebView：不落盘的数据存储，打开过的明文不进磁盘缓存（§8.6）
    let pane = WebPane(ephemeral: true)
    private var pollTask: Task<Void, Never>?
    private var retryTask: Task<Void, Never>?

    var pickedEntry: Entry? { items.first { $0.id == picked } }
    var isOpen: Bool { status?.exists == true && status?.locked == false }

    init() {
        NotificationCenter.default.addObserver(forName: NSApplication.willTerminateNotification, object: nil, queue: nil) { _ in
            VaultModel.lockBeforeQuit()
        }
    }

    // MARK: 状态

    /// 侧栏切到「保险箱」时开始看状态，切走时停
    func startWatching() {
        pollTask?.cancel()
        pollTask = Task { [weak self] in
            while !Task.isCancelled {
                await self?.refresh()
                try? await Task.sleep(for: .seconds(15))
            }
        }
    }

    func stopWatching() {
        pollTask?.cancel()
        pollTask = nil
    }

    func refresh() async {
        let (r, body) = await call("read/api/vault/status")
        guard r.ok, let data = try? JSONSerialization.data(withJSONObject: body),
              let s = try? JSONDecoder().decode(Status.self, from: data) else {
            if let e = r.error, status == nil { gateError = e }
            return
        }
        let wasOpen = isOpen
        status = s
        if let wait = s.retry_after, wait > 0 { startRetryCountdown(wait) }
        if s.locked || !s.exists {
            forgetPlaintext()
        } else if !wasOpen || items.count != (s.count ?? items.count) {
            await loadItems()
        }
    }

    /// 锁上了：列表、阅读页里的明文都清掉
    private func forgetPlaintext() {
        items = []
        picked = nil
        jobPhase = nil
        pane.load(URL(string: "about:blank")!)
    }

    private func sawLocked(_ r: VaultLogic.Reply) {
        guard r.locked else { return }
        if var s = status { s.locked = true; status = s }
        forgetPlaintext()
    }

    private func startRetryCountdown(_ seconds: Int) {
        retryLeft = seconds
        retryTask?.cancel()
        retryTask = Task { [weak self] in
            while let self, self.retryLeft > 0, !Task.isCancelled {
                try? await Task.sleep(for: .seconds(1))
                self.retryLeft -= 1
            }
        }
    }

    // MARK: 建、解锁、锁上、改密码

    func create(_ password: String, again: String) async {
        if let e = VaultLogic.checkNewPassword(password, again: again) { gateError = e; return }
        await gate("read/api/vault/create", ["password": password])
    }

    func unlock(_ password: String) async {
        if password.isEmpty { gateError = "密码不能为空"; return }
        await gate("read/api/vault/unlock", ["password": password])
    }

    private func gate(_ path: String, _ body: [String: Any]) async {
        busy = true
        defer { busy = false }
        let (r, _) = await call(path, body)
        if r.ok {
            gateError = nil
            await refresh()
            if let path = pendingPut {
                pendingPut = nil
                unlockSheetVisible = false
                await put(path)
            }
        } else {
            gateError = r.error
            if let wait = r.retryAfter { startRetryCountdown(wait) }
        }
    }

    func lock() async {
        _ = await call("read/api/vault/lock", [:])
        forgetPlaintext()
        await refresh()
    }

    /// 改密码：不用先解锁；旧密码错了也算一次输错（§11.2）。返回出错的说明，成功返回 nil
    func changePassword(old: String, new: String, again: String) async -> String? {
        if old.isEmpty { return "先输入现在的密码" }
        if let e = VaultLogic.checkNewPassword(new, again: again) { return e }
        busy = true
        defer { busy = false }
        let (r, _) = await call("read/api/vault/password", ["old": old, "new": new])
        if let wait = r.retryAfter { startRetryCountdown(wait) }
        return r.ok ? nil : r.error
    }

    // MARK: 列表和阅读

    func loadItems() async {
        let (r, body) = await call("read/api/vault/items")
        sawLocked(r)
        guard r.ok, let data = try? JSONSerialization.data(withJSONObject: body),
              let list = try? JSONDecoder().decode(ItemsReply.self, from: data) else {
            if !r.locked, let e = r.error { notice = e }
            return
        }
        items = list.items
        if picked == nil || !items.contains(where: { $0.id == picked }) {
            picked = items.first { $0.error == nil }?.id
        }
    }

    private func openPicked() {
        notice = nil
        guard let entry = pickedEntry, entry.error == nil,
              let url = URL(string: "read/vault/\(entry.id)/", relativeTo: SparkServer.baseURL) else {
            pane.load(URL(string: "about:blank")!)
            return
        }
        pane.load(url)
    }

    // MARK: 放进、移出、删除

    /// 文章「更多」里点了「放进保险箱」（提示已经弹过）。没建：报错；锁着：弹解锁框，解开后接着放
    func requestPut(_ path: String) async -> String? {
        await refresh()
        guard let s = status else { return gateError ?? "连不上 Spark 服务" }
        if !s.exists { return "还没有建保险箱。先到左边的「保险箱」里建一个。" }
        if s.locked {
            pendingPut = path
            gateError = nil
            unlockSheetVisible = true
            return nil
        }
        return await put(path)
    }

    func cancelPendingPut() {
        pendingPut = nil
        unlockSheetVisible = false
    }

    @discardableResult
    private func put(_ path: String) async -> String? {
        let (r, body) = await call("read/api/vault/put", ["path": path], slow: true)
        sawLocked(r)
        guard r.ok else { return r.error }
        onPut?(path)
        await loadItems()
        let warnings = body["warnings"] as? [String] ?? []
        if !warnings.isEmpty { notice = "放进去了。另外：" + warnings.joined(separator: "；") }
        return nil
    }

    /// 移出：写回原来的文件夹。返回出错的说明，成功返回 nil
    func take(_ entry: Entry) async -> String? {
        let (r, body) = await call("read/api/vault/take", ["id": entry.id], slow: true)
        sawLocked(r)
        guard r.ok else { return r.error }
        let warnings = body["warnings"] as? [String] ?? []
        notice = "「\(entry.shownTitle)」移回了笔记库" + (warnings.isEmpty ? "。" : "。另外：" + warnings.joined(separator: "；"))
        picked = nil
        await loadItems()
        return nil
    }

    /// 删除：密文移进废纸篓
    func delete(_ entry: Entry) async -> String? {
        let (r, _) = await call("read/api/vault/delete", ["id": entry.id], slow: true)
        sawLocked(r)
        guard r.ok else { return r.error }
        picked = nil
        await loadItems()
        return nil
    }

    // MARK: 发给模型（用户已经确认过「这篇的正文会发给你配置的模型」）

    func runModel(_ entry: Entry, action: String) async {
        jobPhase = action == "translate" ? "正在翻译…" : "正在写摘要…"
        let (r, body) = await call("read/api/vault/model", ["id": entry.id, "action": action, "confirm": true])
        sawLocked(r)
        guard r.ok else { jobPhase = nil; notice = r.error; return }
        var job = body
        while job["done"] as? Bool != true, let id = job["id"] as? String {
            jobPhase = job["phase"] as? String ?? jobPhase
            try? await Task.sleep(for: .seconds(1))
            let (r2, next) = await call("read/api/clips/" + id)
            guard r2.ok else { break }
            job = next
        }
        jobPhase = nil
        let error = (job["error"] as? String).flatMap { $0.isEmpty ? nil : $0 }
        let warning = job["warning"] as? String ?? ""
        notice = error ?? ((action == "translate" ? "翻译好了" : "摘要写好了") + (warning.isEmpty ? "。" : "。" + warning))
        if error == nil { pane.webView.reload() }
        await loadItems()
    }

    // MARK: 接口

    /// slow：放进、移出、删除要加密或解密整篇（连图片最大 36 MB），不按服务的默认 10 秒超时
    private func call(_ path: String, _ body: [String: Any]? = nil, slow: Bool = false) async -> (VaultLogic.Reply, [String: Any]) {
        guard let url = URL(string: path, relativeTo: SparkServer.baseURL) else { return VaultLogic.reply(data: nil, status: nil) }
        var req = URLRequest(url: url)
        if slow { req.timeoutInterval = 120 }
        req.cachePolicy = .reloadIgnoringLocalCacheData
        if let body {
            req.httpMethod = "POST"
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        }
        guard let (data, response) = try? await (slow ? Self.slowSession : SparkServer.session).data(for: req) else {
            return VaultLogic.reply(data: nil, status: nil)
        }
        return VaultLogic.reply(data: data, status: (response as? HTTPURLResponse)?.statusCode)
    }

    private static let slowSession: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 120
        return URLSession(configuration: config)
    }()

    /// 退出 App 时请服务锁上：等最多 1 秒，服务没回也照常退出
    nonisolated static func lockBeforeQuit() {
        guard let url = URL(string: "read/api/vault/lock", relativeTo: SparkServer.baseURL) else { return }
        var req = URLRequest(url: url, timeoutInterval: 1)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = Data("{}".utf8)
        let done = DispatchSemaphore(value: 0)
        URLSession.shared.dataTask(with: req) { _, _, _ in done.signal() }.resume()
        _ = done.wait(timeout: .now() + 1)
    }
}
