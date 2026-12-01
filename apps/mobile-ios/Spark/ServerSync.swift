import Foundation

/// 同步改走电脑服务端（阶段 E2）。拼请求、认结果、交队列的规则在 ServerSyncCore.swift；这里是跟 App 打交道的那层。
///
/// - 配对以后（ServerPairing.load() 不为 nil），新的同步类改动（ServerSyncCore.types：存、删、彻底删除的图片、
///   手机下好的图、写好的信息跟进和节目）只写进服务端离线队列（ServerQueue），不再进 GitHub 或发件箱。
///   配对前已经交出去的 gh: 任务和发件箱任务照旧由原来的路走完。
/// - 只在家里局域网直连电脑：连不上时队列留着、不拉文件树、不删任何文件，回家连上后按顺序交。
/// - 交完的结果写进 App 自己的 server-results.json（ServerResults），待确认修改、删除、图片任务按队列 id 来查。
/// 待确认修改、论文外发、回收站、ElsewhereDeleted 的状态机不变，只换结果的来源。
enum ServerSync {
    /// 正在交队列（防重入：交队列要 await，挂起时再来的一次不会同时交同一件）
    @MainActor static var draining = false
    /// 这次进程里已经传上去的论文 PDF（库内路径）：电脑的文件树里有了以后 keepGenerated 放手，不用再传
    @MainActor static var pdfSent: Set<String> = []

    /// 交一件同步类的改动：已配对就写进服务端离线队列，返回队列 id（兼作幂等键，结果按它对上）；
    /// 没配对、不是同步类、写不进队列：nil，调用方走原来的路
    @MainActor
    static func send(_ spec: (title: String, task: [String: Any])) async -> String? {
        let task = spec.task
        guard let type = task["type"] as? String, ServerSyncCore.types.contains(type),
              ServerPairing.load() != nil, let dir = ServerQueue.appGroupDir else { return nil }
        let edited = (task["edited_at"] as? NSNumber).map { Date(timeIntervalSince1970: $0.doubleValue / 1000) }
        // 写不进队列（磁盘满……）：落回原来的路（GitHub 或发件箱），改动不丢
        return try? ServerQueue.enqueue(kind: .sync, path: ServerSyncCore.queuePath(task),
                                        payload: ["title": spec.title, "task": task], editedAt: edited, in: dir).id
    }

    /// 队列里还没交完的那几件的 id（只看文件名，不读内容：剪藏正文可能很长）
    static func queuedIDs() -> Set<String> {
        guard let dir = ServerQueue.appGroupDir,
              let names = try? FileManager.default.contentsOfDirectory(atPath: dir.path) else { return [] }
        return Set(names.filter { $0.hasSuffix(".json") && !$0.hasPrefix(".") }.map { String($0.dropLast(5)) }
            .filter(ServerQueue.validID))
    }

    /// 队列里同步类改动的路径（同步时这些不当成「电脑上删了」）
    static func queuedPaths() -> Set<String> {
        guard let dir = ServerQueue.appGroupDir else { return [] }
        return Set(ServerQueue.load(from: dir).filter { $0.kind == .sync }.compactMap(\.path))
    }

    /// 队列里这篇还没交的存（删掉这篇时一起作废，同发件箱）
    static func queuedSaves(_ path: String) -> [ServerQueue.Item] {
        guard let dir = ServerQueue.appGroupDir else { return [] }
        return ServerQueue.load(from: dir).filter {
            $0.kind == .sync && $0.path == path && ($0.payload["task"] as? [String: Any])?["type"] as? String == "save"
        }
    }

    /// 笔记库搬家（别名表）后：队列里还没试着交过（attempts 为 0）的存、删、图片，路径换成新的。
    /// 试过的不动：幂等键已经交出去了，改了内容会被电脑认成别的请求；电脑那边认别名表，旧路径也落在新路径上。
    /// 同一路径串行排队用的 path 也一起换
    @MainActor
    static func retarget(_ map: [String: String]) {
        guard !map.isEmpty, let dir = ServerQueue.appGroupDir else { return }
        for item in ServerQueue.load(from: dir) where item.kind == .sync && item.attempts == 0 {
            guard var task = item.payload["task"] as? [String: Any],
                  ["save", "delete", "purge_images", "images"].contains(task["type"] as? String ?? ""),
                  let path = task["path"] as? String, let new = map[path] else { continue }
            task["path"] = new
            var payload = item.payload
            payload["task"] = task
            let next = ServerQueue.Item(id: item.id, kind: item.kind, path: new, payload: payload, created: item.created,
                                        editedAt: item.editedAt, seq: item.seq, attempts: item.attempts, lastError: item.lastError)
            try? ServerQueue.write(next, to: dir)
        }
    }

    /// 从队列里拿掉一件还没交出去的。交队列期间只跳过正在交的那一件（交完照常出队），别的照常拿掉
    @MainActor
    static func drop(_ id: String) {
        guard let dir = ServerQueue.appGroupDir else { return }
        ServerSyncCore.drop(id, in: dir)
    }

    /// 停队列时给人看的一句话
    static func haltMessage(_ report: ServerSyncCore.DrainReport) -> String? {
        guard let halt = report.halted else { return nil }
        switch halt {
        case .certMismatch: return ServerAPIError.certMismatch.message
        case .http(401, _): return ServerAPIError.unauthorized.message
        default: return report.haltMessage ?? "电脑暂时不收手机的改动，改动先留在手机上"
        }
    }

    // MARK: 阅读记录、阅读设置、订阅列表

    /// 同步完以后跟电脑对一下：手机的阅读记录交上去、电脑汇总的拿回来；阅读设置谁后改用谁的；订阅列表拿回来。
    /// 拿回来的写进手机那份笔记库的根目录（.spark-readlog.jsonl、.spark-prefs.json、.spark-subscriptions.json），
    /// 跟数据线带来的同名同格式：DeviceSync、FeedRunner 照旧读它们。出错只跳过这一项，下次同步再来
    @MainActor
    static func exchange(_ client: ServerClient) async {
        await uploadReadLog(client)
        if let r = try? await client.send("GET", "/api/v1/sync/readlog", idle: 30, total: 120), r.status == 200 {
            try? r.body.write(to: Vault.root.appending(path: ".spark-readlog.jsonl"), options: .atomic)
        }
        await exchangePrefs(client)
        if let r = try? await client.send("GET", "/api/v1/subscriptions", headers: ["Accept": "application/json"]),
           r.status == 200, let obj = try? JSONSerialization.jsonObject(with: r.body) as? [String: Any],
           let subs = obj["subscriptions"] as? [Any],
           let data = try? JSONSerialization.data(withJSONObject: ["subscriptions": subs], options: [.withoutEscapingSlashes]) {
            try? data.write(to: Vault.root.appending(path: ".spark-subscriptions.json"), options: .atomic)
        }
    }

    /// 阅读记录交了多少行（跟 GitHub 那条路的 readlog.uploaded 分开记）
    static var readlogSent: Int {
        get { SharedStore.defaults.integer(forKey: "readlog.serverUploaded") }
        set { SharedStore.defaults.set(newValue, forKey: "readlog.serverUploaded") }
    }

    /// 还没交过的阅读记录交上去（一次最多 5000 行、4MB 以内）。电脑按 id 去重，重交不会多出来
    @MainActor
    static func uploadReadLog(_ client: ServerClient) async {
        let all = ReadLog.lines()
        if all.count < readlogSent { readlogSent = 0 }   // 文件被清过
        guard all.count > readlogSent else { return }
        var batch: [String] = [], bytes = 0
        for line in all[readlogSent...] {
            let n = line.utf8.count + 1
            if batch.count >= 5000 || bytes + n > 4 << 20 { break }
            batch.append(line)
            bytes += n
        }
        guard !batch.isEmpty else { return }
        let body = Data((batch.joined(separator: "\n") + "\n").utf8)
        let headers = ["Idempotency-Key": UUID().uuidString.lowercased(), "X-Content-SHA256": ServerSyncCore.sha256(body),
                       "Content-Type": "application/x-ndjson", "Accept": "application/json"]
        if let r = try? await client.send("POST", "/api/v1/sync/readlog", headers: headers, body: body), r.status == 200 {
            readlogSent += batch.count
        }
    }

    /// 这台设备上改阅读设置后、已经交给电脑的那一份的时刻
    static var prefsSentAt: Double {
        get { SharedStore.defaults.double(forKey: "server.prefsSentAt") }
        set { SharedStore.defaults.set(newValue, forKey: "server.prefsSentAt") }
    }

    /// 阅读设置：这台改过的（DeviceSync.writePrefs 写进 App Group 的 readlog/prefs.json）交上去，电脑收完的那份拿回来
    @MainActor
    static func exchangePrefs(_ client: ServerClient) async {
        var latest: Data?
        if let url = ReadLog.fileURL?.deletingLastPathComponent().appending(path: "prefs.json"),
           let data = try? Data(contentsOf: url),
           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           obj["prefs"] is [String: Any], let at = (obj["at"] as? NSNumber)?.doubleValue, at > 0, at > prefsSentAt {
            let headers = ["Idempotency-Key": UUID().uuidString.lowercased(), "Content-Type": "application/json",
                           "Accept": "application/json"]
            if let r = try? await client.send("PUT", "/api/v1/sync/prefs", headers: headers, body: data), r.status == 200 {
                prefsSentAt = at
                latest = r.body
            }
        }
        if latest == nil, let r = try? await client.send("GET", "/api/v1/sync/prefs", headers: ["Accept": "application/json"]),
           r.status == 200 {
            latest = r.body
        }
        guard let latest, let obj = try? JSONSerialization.jsonObject(with: latest) as? [String: Any],
              let prefs = obj["prefs"] as? [String: Any], let at = (obj["at"] as? NSNumber)?.doubleValue,
              let out = try? JSONSerialization.data(withJSONObject: ["prefs": prefs, "at": at], options: [.sortedKeys]) else { return }
        try? out.write(to: Vault.root.appending(path: ".spark-prefs.json"), options: .atomic)
    }
}

extension Vault {
    /// 交给服务端的同步类改动的结果（ServerResults）。在 App 自己的 Application Support 里，不进笔记库、不随数据线走
    nonisolated static var serverResultsURL: URL {
        Fixture.support(URL.applicationSupportDirectory).appending(path: "server-results.json")
    }

    /// 配对了电脑服务端（ServerLink.swift）。读钥匙串：别在循环里调
    var serverPaired: Bool { ServerPairing.load() != nil }

    func serverResults() -> [String: [String: Any]] { ServerResults.load(Self.serverResultsURL) }

    /// 任务页、手机生成的复盘用：数据线带回的结果加上服务端的结果（id 不会重）
    func taskResults() -> [String: [String: Any]] {
        cableTaskResults().merging(serverResults()) { cable, _ in cable }
    }

    /// 交给服务端以后马上在后台交一次队列（在家时不用等下一次同步）
    func kickServerQueue() {
        Task { await drainServerQueue() }
    }

    /// 交服务端离线队列（单独交，不拉文件树）：已配对、连得上、没在同步也没在交时才做。
    /// 交完有结果就按结果对一遍待确认修改（不放手新建的文档，等下一次拉到文件树，同数据线只来了任务结果时）
    func drainServerQueue() async {
        guard !syncing, !ServerSync.draining, let link = ServerPairing.load() else { return }
        ServerSync.draining = true
        defer { ServerSync.draining = false }
        let client = ServerClient(link, preferred: ServerPairing.lastHost)
        guard (try? await client.health()) == true else { return }   // 连不上：队列留着，回家再交
        ServerPairing.lastHost = client.lastHost
        let report = await runServerQueue(client)
        if let m = ServerSync.haltMessage(report) { noteServerProblem(m) }
        if report.delivered + report.failed > 0 { settleAfterServerDrain() }
    }

    /// 先传论文 PDF（引用它的那篇在队列里，PDF 要先到），再按顺序交队列。调用方拿着 ServerSync.draining
    func runServerQueue(_ client: ServerClient) async -> ServerSyncCore.DrainReport {
        guard let dir = ServerQueue.appGroupDir else { return .init() }
        if let halt = await uploadServerPDFs(client) { return halt }
        // 只交同步类；任务件由 E3 的任务发队自己交
        return await ServerSyncCore.drain(dir: dir, results: Self.serverResultsURL,
                                          sync: { await ServerSyncCore.deliver($0, client: client) })
    }

    /// 手机本地收录、电脑还没有的论文 PDF（generatedPending 里的，来自链接的除外：电脑自己按网址下）：
    /// POST /sync/attachment 传上去。电脑只新建不覆盖，同名已有算收下。幂等键按路径定，重传用同一个。
    /// 传成（或电脑说收不了）的这次进程里不再传；电脑的文件树里有了，keepGenerated 照旧放手。
    /// 连不上就停；停队列的结果（证书、令牌、版本）原样返回给调用方
    private func uploadServerPDFs(_ client: ServerClient) async -> ServerSyncCore.DrainReport? {
        let todo = generatedPending.subtracting(linkPDFs).filter {
            PDFOutbox.outboxName($0) != nil && !ServerSync.pdfSent.contains($0)
                && FileManager.default.fileExists(atPath: Self.root.appending(path: $0, directoryHint: .notDirectory).path)
        }.sorted()
        for path in todo {
            let d = await ServerSyncCore.uploadAttachment(path: path, file: Self.root.appending(path: path, directoryHint: .notDirectory),
                                                          key: "pdf-\(PendingEdits.sha256(path))", client: client)
            switch ServerQueue.classify(d.attempt) {
            case .success:
                ServerSync.pdfSent.insert(path)
            case .terminal:
                ServerSync.pdfSent.insert(path)
                noteServerProblem("论文 PDF 电脑没收：\(d.error ?? "")")
            case .halt:
                var r = ServerSyncCore.DrainReport()
                r.halted = d.attempt
                r.haltMessage = d.error
                return r
            case .transient:
                if d.attempt == .offline || d.attempt == .timeout {
                    var r = ServerSyncCore.DrainReport()
                    r.offline = true
                    return r
                }
            }
        }
        return nil
    }

    /// 清掉没人指着的旧结果（ServerResults.pruned）
    func pruneServerResults(needed: Set<String>) {
        let all = serverResults()
        let kept = ServerResults.pruned(all, needed: needed, now: Date())
        if kept.count != all.count { ServerResults.save(kept, to: Self.serverResultsURL) }
    }
}
