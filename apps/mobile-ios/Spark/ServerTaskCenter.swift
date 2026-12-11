import Foundation
import Observation

/// 主 App 这边的服务端任务（阶段 E3）：联网交队里的任务、读任务列表和进度、暂停续跑取消。
/// 规则和纯函数在 Shared/ServerTasks.swift；这里只管联网（ServerClient）和给界面的状态。
///
/// - 发队时机：任务页出现时、回到前台时（SparkApp）、任务页轮询时队里还有东西（最多 30 秒一次）。不挂在 Vault.sync() 上。
/// - 轮询只在任务页可见时做（TasksView 的 .task），间隔不短于 3 秒：手机交的有没结束的 3 秒，没有 10 秒。
///   每轮 GET /api/v1/tasks 一次，再给手机交的、没结束的任务（最多 maxDetails 个）各查一次详情。
///   ServerClient 每个请求新建一个会话、重新握手 TLS，所以每轮最多 1 + maxDetails 个请求。
/// - 连不上：显示「不在家或电脑没开」，列表保留上次的内容。
/// - 没配对：队里的任务交回原来的路（GitHub 或发件箱），见 handBack。
/// 令牌只在 ServerClient 的请求头里：这里不打印、不写进 CrashLog。
struct AppServerTransport: ServerTaskTransport {
    func send(method: String, path: String, body: Data?, idempotencyKey: String?) async -> ServerTasks.Reply {
        guard let link = ServerPairing.load() else { return .init(.offline) }
        let client = ServerClient(link, preferred: ServerPairing.lastHost)
        var headers: [String: String] = ["Accept": "application/json"]
        if let idempotencyKey { headers["Idempotency-Key"] = idempotencyKey }
        if body != nil { headers["Content-Type"] = "application/json" }
        do {
            // 任务接口的请求都很小、服务端马上回：用短超时（不在家时每个地址最多等 3 秒），不用同步那套 30 秒
            let resp = try await client.send(method, path, headers: headers, body: body,
                                             idle: ServerLinkCore.connectTimeout, total: ServerLinkCore.requestTimeout)
            if let host = client.lastHost { ServerPairing.lastHost = host }
            let code = ((try? JSONSerialization.jsonObject(with: resp.body) as? [String: Any])?["error"] as? [String: Any])?["code"] as? String
            return .init(.http(status: resp.status, code: code), body: resp.body)
        } catch ServerAPIError.certMismatch {
            return .init(.certMismatch)
        } catch {
            return .init(.offline)
        }
    }
}

@MainActor
@Observable
final class ServerTaskCenter {
    static let shared = ServerTaskCenter()

    /// 任务页服务端那一块
    private(set) var rows: [ServerTasks.Row] = []
    /// 连不上、配对出了问题时的一句话；连上了是 nil
    private(set) var problem: String?
    /// 等转写的条数（「N 条等转写，共 X 小时」）；没查过、没有是 nil
    private(set) var transcribeText: String?
    private(set) var transcribeCount = 0
    private(set) var paired = false
    /// 上次读到列表的时刻（进度卡片按它显示「这是 N 分钟前的进度」）
    private(set) var lastOK: Date?

    static let maxDetails = 4
    static let drainEvery: TimeInterval = 30

    private var serverJobs: [ServerTasks.ServerJob] = []
    private var details: [String: [String: Any]] = [:]
    private var draining = false
    private var lastDrain = Date.distantPast

    private init() {}

    /// App 启动时调：装上联网的实现，配对标记跟钥匙串对一下
    func install() {
        ServerTasks.transport = AppServerTransport()
        syncPaired()
    }

    @discardableResult
    func syncPaired() -> Bool {
        paired = ServerPairing.load() != nil
        ServerTasks.setPaired(paired)
        return paired
    }

    // MARK: 发队

    /// 交队里的任务。没配对：交回原来的路
    func drain(vault: Vault) async {
        guard !draining else { return }
        draining = true
        defer { draining = false }
        lastDrain = .now
        if !syncPaired() {
            await handBack(vault: vault)
            OrganizeStore.shared.settle()   // 整理任务不交回旧路，记成只在本机
            RemarkStore.shared.settle()     // 备注同样
            return
        }
        switch await ServerTasks.drain() {
        case .none: break
        case .offline: problem = ServerTasks.offlineNote
        case .halt(let why): problem = why
        }
        OrganizeStore.shared.settle()   // 整理任务交上去的结果（noop、Mac 没收）
        RemarkStore.shared.settle()     // 备注交上去的结果（applied、same、conflict、电脑没收）
        rebuild()
    }

    /// 没配对（忘记了这台电脑、或分享扩展按旧的标记排进来的）：队里的任务交回 GitHub 或发件箱，然后出队。
    /// 状态文件里已经记着交成功的不交回（ServerTasks.toHandBack）
    private func handBack(vault: Vault) async {
        for item in ServerTasks.toHandBack() {   // 已经交成功的直接出队，不交回
            guard let title = item.payload["title"] as? String, let task = item.payload["task"] as? [String: Any] else { continue }
            if (try? await vault.submitTask((title: title, task: task))) != nil {
                ServerTasks.dequeue(item.id)
            }
        }
        rebuild()
    }

    // MARK: 列表

    /// 读一次列表和没结束任务的进度。连不上就留着上次的
    func refresh() async {
        guard syncPaired(), let transport = ServerTasks.transport else {
            problem = nil
            rebuild()
            return
        }
        let reply = await transport.send(method: "GET", path: "/api/v1/tasks", body: nil, idempotencyKey: nil)
        guard case .http(let status, _) = reply.attempt, (200..<300).contains(status),
              let list = ServerTasks.parseList(reply.body) else {
            problem = ServerTasks.note(reply.attempt, message: ServerTasks.errorMessage(reply.body))
            rebuild()
            return
        }
        problem = nil
        lastOK = .now
        serverJobs = list
        let records = ServerTasks.loadRecords()
        let mine = Set(records.filter { !$0.id.isEmpty }.map { "\($0.kind)/\($0.id)" })
        let unsettled = Set(records.filter { !$0.id.isEmpty && !["done", "failed", "stopped"].contains($0.state ?? "") }
            .map { "\($0.kind)/\($0.id)" })
        // 要查详情的：手机交的（和组合任务）里没结束的、刚结束还没看到最后那句话的。
        // 电脑上别处起的只看列表里的摘要，不逐个查：每个请求都要重新握一次 TLS
        let want = list.filter { !$0.done || unsettled.contains("\($0.kind)/\($0.id)") }
            .filter { mine.contains("\($0.kind)/\($0.id)") || $0.kind == "remote" }
            .prefix(Self.maxDetails)
        var next: [String: [String: Any]] = [:]
        let keep = Set(list.map { "\($0.kind)/\($0.id)" })
        for (k, v) in details where keep.contains(k) { next[k] = v }
        for job in want {
            let r = await transport.send(method: "GET", path: "/api/v1/tasks/\(job.kind)/\(job.id)", body: nil, idempotencyKey: nil)
            if case .http(let s, _) = r.attempt, (200..<300).contains(s), let data = r.body,
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let progress = obj["progress"] as? [String: Any] {
                next["\(job.kind)/\(job.id)"] = progress
            }
        }
        details = next
        rebuild()
        ServerTasks.saveRecords(ServerTasks.noteStates(ServerTasks.loadRecords(), rows: rows))
    }

    /// 等转写的条数。每次现扫电脑上的处理记录：只在任务页出现时查一次，不轮询
    func refreshTranscribeQueue() async {
        guard paired, let transport = ServerTasks.transport else { return }
        let r = await transport.send(method: "GET", path: "/api/v1/transcribe-queue", body: nil, idempotencyKey: nil)
        guard case .http(let s, _) = r.attempt, (200..<300).contains(s), let data = r.body,
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
        transcribeCount = obj["count"] as? Int ?? 0
        transcribeText = transcribeCount > 0 ? obj["text"] as? String : nil
    }

    private func rebuild() {
        let next = ServerTasks.merge(server: serverJobs, details: details, records: ServerTasks.loadRecords(),
                                     queued: ServerTasks.queued(), notes: ServerTasks.Notes.shared.all)
        if next != rows { rows = next }
    }

    /// 手机交的还有没结束的：轮询 3 秒一次；没有就 10 秒一次
    var hasLive: Bool { rows.contains { $0.mine && ["queued", "waiting", "running", "paused"].contains($0.state) } }

    /// 任务页可见时一直轮询（.task 取消时停）。队里还有东西就隔 drainEvery 秒发一次队
    func poll(vault: Vault) async {
        await drain(vault: vault)
        await refreshTranscribeQueue()
        while !Task.isCancelled {
            await refresh()
            if !ServerTasks.queued().isEmpty, Date.now.timeIntervalSince(lastDrain) >= Self.drainEvery {
                await drain(vault: vault)
            }
            try? await Task.sleep(for: .seconds(hasLive ? 3 : 10))
        }
    }

    // MARK: 操作

    /// 暂停、续跑、取消（action：pause / resume / cancel）。每次一个新的幂等键
    func control(_ row: ServerTasks.Row, _ action: String) async -> String? {
        guard row.source == .server, let transport = ServerTasks.transport else { return nil }
        let r = await transport.send(method: "POST", path: "/api/v1/tasks/\(row.kind)/\(row.jobID)/\(action)",
                                     body: Data("{}".utf8), idempotencyKey: UUID().uuidString.lowercased())
        await refresh()
        if case .http(let s, _) = r.attempt, (200..<300).contains(s) { return nil }
        return ServerTasks.note(r.attempt, message: ServerTasks.errorMessage(r.body))
    }

    /// 让电脑开始转写没有字幕的节目（排进队里，跟别的任务一样交）
    func startTranscribe(vault: Vault) async -> String {
        guard ServerTasks.enqueue((title: "转写没有字幕的节目", task: ["type": "transcribe"])) != nil else {
            return "还没跟电脑配对，转写要交给电脑服务端"
        }
        await drain(vault: vault)
        await refresh()
        return "已排队，交给电脑转写"
    }

    /// 清掉一行：没交上的记录删掉；队里没交的出队（不交了）
    func remove(_ row: ServerTasks.Row) {
        switch row.source {
        case .failed:
            let qid = String(row.id.dropFirst(2))
            ServerTasks.saveRecords(ServerTasks.loadRecords().filter { $0.queueID != qid })
        case .queued:
            ServerTasks.dequeue(String(row.id.dropFirst(2)))
        case .server:
            return
        }
        rebuild()
    }

    /// 最新、书架上的进度卡片用：服务端正在跑的。进度是任务页轮询时拿到的，可能已经旧了
    func runningCards() -> [RunningTask] {
        guard let updated = lastOK else { return [] }
        return rows.filter { $0.source == .server && ($0.state == "running" || $0.state == "paused") && $0.mine }.map {
            RunningTask(id: $0.id, onPhone: false, title: $0.title, step: $0.step.isEmpty ? $0.text : $0.step, item: $0.item,
                        current: $0.current, total: $0.total, part: $0.part, parts: $0.parts, updated: updated, server: true)
        }
    }

    /// 复盘页「等电脑」那几行：队里还没交的复盘、交了还没结束的复盘
    func pendingReviews() -> [(String, String)] {
        var out: [(String, String)] = []
        for item in ServerTasks.queued() where (item.payload["task"] as? [String: Any])?["type"] as? String == "review" {
            out.append((item.payload["title"] as? String ?? "复盘", ServerTasks.Notes.shared.get(item.id) ?? "等着交给电脑"))
        }
        for r in ServerTasks.loadRecords() where r.type == "review" && !r.id.isEmpty
            && !["done", "failed", "stopped"].contains(r.state ?? "") {
            out.append((r.title, r.state == "running" ? "电脑正在生成" : "已交给电脑，去「任务」里看进度"))
        }
        return out
    }
}
