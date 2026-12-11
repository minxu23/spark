import Foundation

/// 任务改走电脑服务端（阶段 E3）。服务端接口见 docs/api-v1.md「任务接口」「手机组合任务、转写批次（E3）」。
///
/// - 配对以后，新任务只走服务端：send 把任务写进离线队列（ServerQueue，kind = task），由主 App 交（drain → deliver）。
///   未配对时 send 给 nil，调用方走原来的路（GitHub Issue 或发件箱）。配对前已经交出去的 GitHub、发件箱任务照旧走完。
/// - 只在家里局域网直连电脑。出门时留在队里，回家连上再交；不回退到 GitHub。
/// - 只碰队列里 kind 为 task 的件；kind 为 sync 的由 E2 的同步发队（ServerSyncCore.drain）交，这里不删、不改写。
/// - 交成功以后，服务端任务 id 记进状态文件 App Group 的 Library/Spark/server-tasks.json（只有主 App 写）。
///   E2 的同步结果（server-results.json）不放这里。
///
/// 放在 Shared：分享扩展也调 send（已配对时写进队列，自己不联网）。只用 Shared 里的类型。
/// 联网由主 App 注入的 transport 做（Spark/ServerTaskCenter.swift）；分享扩展里 transport 是 nil，deliver 当连不上。
/// 「配没配对」存在 App Group 的 UserDefaults（pairedKey），主 App 配对、忘记、每次发队时写；分享扩展只读。
/// 令牌不经过这里。
/// 纯函数（requestBody、parseAccepted、note、merge……）由 tests/test_server_tasks_ios.py 用 swiftc 单独编出来测。
protocol ServerTaskTransport {
    /// 发一个请求。连不上、超时、证书不对换成 Attempt；连上了给 HTTP 状态和响应体
    func send(method: String, path: String, body: Data?, idempotencyKey: String?) async -> ServerTasks.Reply
}

enum ServerTasks {
    struct Reply {
        let attempt: ServerQueue.Attempt
        let body: Data?
        init(_ attempt: ServerQueue.Attempt, body: Data? = nil) {
            self.attempt = attempt
            self.body = body
        }
    }

    /// 主 App 启动时注入；分享扩展不注入
    static var transport: ServerTaskTransport?

    // MARK: 配对标记（App Group，分享扩展也读）

    static let pairedKey = "server.paired"
    static var isPaired: Bool { SharedStore.defaults.bool(forKey: pairedKey) }
    static func setPaired(_ on: Bool) {
        if SharedStore.defaults.bool(forKey: pairedKey) != on { SharedStore.defaults.set(on, forKey: pairedKey) }
    }

    // MARK: 任务 → 请求体（纯函数）

    /// 手机交给 GitHub Issue 的 spark-task 对象 → POST /api/v1/tasks 的请求体 {"kind", "params"}。
    /// 服务端不收的类型给 nil，调用方走原来的路（images 归 E2 的同步类，到不了这里）
    static func requestBody(_ task: [String: Any]) -> [String: Any]? {
        guard let type = task["type"] as? String else { return nil }
        var params = task
        params.removeValue(forKey: "type")
        switch type {
        case "link", "check", "report":
            if type == "report", (params["scope"] as? String)?.isEmpty == true { params.removeValue(forKey: "scope") }
            if (params["summary_length"] as? String)?.isEmpty == true { params.removeValue(forKey: "summary_length") }
            return ["kind": type, "params": params]
        case "review":
            return ["kind": "review", "params": params]
        case "cleanup":
            return ["kind": "image_cleanup", "params": params]
        case "transcribe":
            return ["kind": "transcribe", "params": [String: Any]()]
        case "organize_plan":
            // 手机上执行的整理指令（docs/方案-Spark智能体与折叠综述.md 第 3、5 节）：{op_id, plan, said}
            guard params["op_id"] is String, params["plan"] is [String: Any] else { return nil }
            return ["kind": "organize_plan", "params": params]
        case "organize_undo":
            guard let op = params["op_id"] as? String else { return nil }
            return ["kind": "organize_undo", "params": ["op_id": op]]
        case "agent_name":
            // 智能体改名（Spark/.agent.json）：手机不能用 /sync/file 推点开头的文件，走任务
            guard let name = params["name"] as? String else { return nil }
            return ["kind": "agent_name", "params": ["name": name]]
        case "fold_digest":
            // 手机写好的折叠组综述（Spark/.fold-digests/<rule_id>.json）：电脑那份 written_at 更大时服务端不覆盖
            guard let digest = params["digest"] as? [String: Any] else { return nil }
            return ["kind": "fold_digest", "params": ["digest": digest]]
        case "remark_set":
            // 备注（播客单集、演讲、来源文件夹；剪藏式文章走 save）：{op_id, target, note, base_note}，note 空串是清除。
            // 电脑按 op_id（12 位十六进制）认重发；回包 result.status 是 applied / same / conflict（docs/规格-备注与智能助手.md §4.2）
            guard let op = params["op_id"] as? String, op.count == 12, op.allSatisfy({ "0123456789abcdef".contains($0) }),
                  let target = params["target"] as? [String: Any], params["note"] is String, params["base_note"] is String else { return nil }
            return ["kind": "remark_set", "params": ["op_id": op, "target": target, "note": params["note"] as Any, "base_note": params["base_note"] as Any]]
        case "agent_op":
            // 智能助手的新操作（I3 用）：{op_id, plan}，电脑提交即执行（§6.8）
            guard let op = params["op_id"] as? String, params["plan"] is [String: Any] else { return nil }
            var out: [String: Any] = ["op_id": op, "plan": params["plan"] as Any]
            if let shas = params["shas"] as? [String: String] { out["shas"] = shas }   // 预览时每篇的 sha：电脑执行时对不上就跳过
            return ["kind": "agent_op", "params": out]
        default:
            return nil
        }
    }

    /// 202 的响应体 {"kind", "id"}
    static func parseAccepted(_ data: Data?) -> (kind: String, id: String)? {
        guard let data, let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let kind = obj["kind"] as? String, !kind.isEmpty, let id = obj["id"] as? String, !id.isEmpty else { return nil }
        return (kind, id)
    }

    /// 出错响应体里给人看的那句话
    static func errorMessage(_ data: Data?) -> String? {
        guard let data, let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let err = obj["error"] as? [String: Any], let m = err["message"] as? String, !m.isEmpty else { return nil }
        return m
    }

    static let offlineNote = "不在家或电脑没开，回家连上后再交"
    /// 发请求前发现这件已经被拿回（withdraw）
    static let withdrawnCode = "withdrawn"
    static let busyNote = "电脑在忙，稍后自动再交"

    /// 交了一次以后给人看的一句话
    static func note(_ attempt: ServerQueue.Attempt, message: String?) -> String {
        switch attempt {
        case .offline, .timeout: return offlineNote
        case .certMismatch: return "电脑的证书跟配对时的不一样。用数据线重新同步一次再试"
        case .http(let status, let code):
            if status == 429 || code == "busy" { return busyNote }
            if status == 401 { return "电脑不认这个令牌了。用数据线重新同步一次再试" }
            if status == 409, code == "client_too_old" { return message ?? "手机 App 版本过低，请更新" }
            if (200..<300).contains(status) { return "已交给电脑" }
            if let message { return message }
            return status >= 500 ? "电脑出错了（\(status)），稍后自动再交" : "电脑没收（\(status)）"
        }
    }

    // MARK: 状态文件（只有主 App 写）

    struct Record: Codable, Equatable {
        /// 离线队列里那件的 id（兼作幂等键）
        var queueID: String
        var title: String
        /// 任务类型（link / check / report / review / cleanup / transcribe）
        var type: String
        /// 服务端的任务：注册表里的类型和任务号。没交上（终结的失败）时是空的
        var kind: String
        var id: String
        var at: Double
        /// 没交上的原因（终结的失败）
        var failed: String?
        /// 上次看到的状态（waiting / running / paused / done / failed / stopped）
        var state: String?
        /// 202 回包里提交时就算好的结果（整理指令的 organize_plan 等，JSON 文字）；别的任务没有
        var result: String?
    }

    /// 202 回包里的 result（JSON 对象）原样写成文字；没有：nil
    static func acceptedResult(_ data: Data?) -> String? {
        guard let data, let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let r = obj["result"] as? [String: Any],
              let d = try? JSONSerialization.data(withJSONObject: r, options: [.sortedKeys]) else { return nil }
        return String(decoding: d, as: UTF8.self)
    }

    static let stateFile = "Library/Spark/server-tasks.json"
    static let maxRecords = 100

    static var stateURL: URL? {
        Fixture.groupContainer(FileManager.default.containerURL(forSecurityApplicationGroupIdentifier: SharedStore.groupID))?
            .appending(path: stateFile)
    }

    static func decodeRecords(_ data: Data?) -> [Record] {
        guard let data, let list = try? JSONDecoder().decode([Record].self, from: data) else { return [] }
        return list
    }

    /// 记一件：同一个 queueID 替换；最多留 maxRecords 件（丢最早的）
    static func upsert(_ records: [Record], _ r: Record) -> [Record] {
        var out = records.filter { $0.queueID != r.queueID }
        out.append(r)
        if out.count > maxRecords { out = Array(out.sorted { $0.at < $1.at }.suffix(maxRecords)) }
        return out
    }

    static func loadRecords() -> [Record] {
        guard let url = stateURL else { return [] }
        return decodeRecords(try? Data(contentsOf: url))
    }

    static func saveRecords(_ records: [Record]) {
        guard let url = stateURL, let data = try? JSONEncoder().encode(records) else { return }
        try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try? data.write(to: url, options: .atomic)
    }

    // MARK: 交任务

    /// 交一个任务（同步类以外的，见 Outbox.syncTypes）。已配对、服务端收这类：写进离线队列，返回队列里的 id。
    /// nil：没配对、服务端不收这类、队列写不进去：调用方走原来的路
    static func send(_ spec: (title: String, task: [String: Any])) async -> String? {
        guard let id = enqueue(spec) else { return nil }
        // 主 App 里（装了 transport）马上在后台发一次队，不等下一次回到前台；调用方不用等联网
        if transport != nil { Task { await drain() } }
        return id
    }

    /// 同 send，不用 await（分享扩展用）。path：要跟别的件排成先后的给一个队列路径（同一路径串行，见 ServerQueue.ready），
    /// 比如整理指令和它的撤销都用 organize/<op_id>，撤销不会抢在指令前面交
    static func enqueue(_ spec: (title: String, task: [String: Any]), path: String? = nil) -> String? {
        guard isPaired, let body = requestBody(spec.task), let dir = ServerQueue.appGroupDir else { return nil }
        let payload: [String: Any] = ["title": spec.title, "task": spec.task, "request": body]
        guard JSONSerialization.isValidJSONObject(payload),
              let item = try? ServerQueue.enqueue(kind: .task, path: path, payload: payload, in: dir) else { return nil }
        return item.id
    }

    /// 交离线队列里 kind 为 task 的一件：POST /api/v1/tasks，幂等键用这件的 id。
    /// 成功时把服务端任务记进状态文件；终结的失败也记一笔（给人看原因）。同一件同时只交一次（E2 的发队也可能来交）。
    /// 状态文件里已经记着这件交成功了：不再交，直接当成功（防止删文件之前 App 被关掉、下次又交一遍）
    static func deliver(_ item: ServerQueue.Item) async -> ServerQueue.Attempt {
        await Flight.shared.run(item.id) { await deliverOnce(item) }
    }

    private static func deliverOnce(_ item: ServerQueue.Item) async -> ServerQueue.Attempt {
        let records = loadRecords()
        if records.contains(where: { $0.queueID == item.id && !$0.id.isEmpty }) { return .http(status: 202, code: nil) }
        guard let transport else { return .offline }
        // 发请求前在 Flight 里再看一眼：这件刚被拿回（撤销整理时 withdraw）就不交了。终结结果，出队时文件已经没了，不记失败
        if let dir = ServerQueue.appGroupDir, !FileManager.default.fileExists(atPath: ServerQueue.fileURL(item.id, in: dir).path) {
            return .http(status: 410, code: withdrawnCode)
        }
        guard let request = item.payload["request"] as? [String: Any],
              let body = try? JSONSerialization.data(withJSONObject: request, options: [.sortedKeys]) else {
            return .http(status: 400, code: "bad_request")
        }
        // 幂等键：队列 id；422 换过键的用 payload 里的 idem_key（见 drain）
        let key = item.payload["idem_key"] as? String ?? item.id
        let reply = await transport.send(method: "POST", path: "/api/v1/tasks", body: body, idempotencyKey: key)
        let title = item.payload["title"] as? String ?? "任务"
        let type = (item.payload["task"] as? [String: Any])?["type"] as? String ?? ""
        switch ServerQueue.classify(reply.attempt) {
        case .success:
            if let got = parseAccepted(reply.body) {
                saveRecords(upsert(loadRecords(), Record(queueID: item.id, title: title, type: type, kind: got.kind,
                                                         id: got.id, at: Date().timeIntervalSince1970, state: "waiting",
                                                         result: acceptedResult(reply.body))))
            }
        case .terminal:
            if case .http(422, "idempotency_key_reused") = reply.attempt { break }   // drain 换键再交，不算没交上
            saveRecords(upsert(loadRecords(), Record(queueID: item.id, title: title, type: type, kind: "", id: "",
                                                     at: Date().timeIntervalSince1970,
                                                     failed: note(reply.attempt, message: errorMessage(reply.body)),
                                                     state: "failed")))
        case .transient, .halt:
            break
        }
        Notes.shared.set(item.id, note(reply.attempt, message: errorMessage(reply.body)))
        return reply.attempt
    }

    /// 这次进程里每件最近一次交的结果（给列表显示「电脑在忙」还是「不在家」）。加锁：几个发队可能同时写
    final class Notes {
        static let shared = Notes()
        private let lock = NSLock()
        private var map: [String: String] = [:]
        func set(_ id: String, _ text: String) { lock.lock(); map[id] = text; lock.unlock() }
        func get(_ id: String) -> String? { lock.lock(); defer { lock.unlock() }; return map[id] }
        var all: [String: String] { lock.lock(); defer { lock.unlock() }; return map }
    }

    /// 同一件同时只交一次：第二个调用方等第一个的结果
    actor Flight {
        static let shared = Flight()
        private var running: [String: Task<ServerQueue.Attempt, Never>] = [:]

        func isRunning(_ id: String) -> Bool { running[id] != nil }

        func run(_ id: String, _ work: @escaping @Sendable () async -> ServerQueue.Attempt) async -> ServerQueue.Attempt {
            if let t = running[id] { return await t.value }
            let t = Task { await work() }
            running[id] = t
            let out = await t.value
            running[id] = nil
            return out
        }
    }

    // MARK: 发队

    enum DrainStop: Equatable {
        case none            // 都交完了，或者剩下的是暂时交不了的（名额满）
        case offline         // 连不上：后面的不用试了
        case halt(String)    // 配对、版本出了问题
    }

    /// 这一轮怎么处理队里的一件（纯函数）：出队还是留队，要不要停下这一轮
    static func step(_ attempt: ServerQueue.Attempt, message: String?) -> (outcome: ServerQueue.Outcome, stop: DrainStop) {
        let outcome = ServerQueue.classify(attempt)
        switch attempt {
        case .offline, .timeout: return (outcome, .offline)
        default: break
        }
        if outcome == .halt { return (outcome, .halt(note(attempt, message: message))) }
        // 换过键还是 422（rekey 给了 nil 才会走到这里）：停队列、不删，同 E2
        if case .http(422, "idempotency_key_reused") = attempt {
            return (.halt, .halt("这个任务的幂等键跟电脑上的记录对不上，先留着"))
        }
        return (outcome, .none)
    }

    /// 交队里所有 kind 为 task 的（按 ServerQueue.ready 的顺序）。连不上就停；名额满的留着，接着交下一件。
    /// 没配对：返回 .none，不动队列（主 App 另把它们交回原来的路，见 ServerTaskCenter.handBack）
    @discardableResult
    static func drain() async -> DrainStop {
        guard isPaired, let dir = ServerQueue.appGroupDir else { return .none }
        // 只碰 kind 为 task 的件：kind 为 sync 的由 E2 的同步发队交（ServerSyncCore.drain），这里不删也不改写
        for first in ServerQueue.ready(ServerQueue.load(from: dir).filter { $0.kind == .task }) {
            var item = first
            while true {
                // 别的调用方（主 App 里另一次发队）可能刚交完删掉了
                guard FileManager.default.fileExists(atPath: ServerQueue.fileURL(item.id, in: dir).path) else { break }
                let attempt = await deliver(item)
                let note = Notes.shared.get(item.id)
                if let next = rekey(item, attempt) {
                    // 422 键被占：换一个新键写回队列，马上再交一次（同 E2）
                    try? ServerQueue.write(next, to: dir)
                    item = next
                    continue
                }
                let (outcome, stop) = step(attempt, message: note)
                _ = try? ServerQueue.finish(item, outcome: outcome, error: note, in: dir)
                if stop != .none { return stop }
                break
            }
        }
        return .none
    }

    /// 422 idempotency_key_reused 时怎么办（纯函数，同 E2 的 ServerSyncCore.drain）：
    /// 没换过键：返回换了新键（payload 的 idem_key）、attempts 加一的那件，调用方写回队列再交一次。
    /// 换过键还是 422，或者不是 422：nil，交给 step（换过键的 422 按停队列处理，不删）。
    /// 任务件的请求体在入队时就定了，正常不会撞上 422；这条留着防幂等记录对不上时把任务删掉
    static func rekey(_ item: ServerQueue.Item, _ attempt: ServerQueue.Attempt) -> ServerQueue.Item? {
        guard case .http(422, "idempotency_key_reused") = attempt, item.payload["rekeyed"] as? Bool != true else { return nil }
        var payload = item.payload
        payload["idem_key"] = UUID().uuidString.lowercased()
        payload["rekeyed"] = true
        return ServerQueue.Item(id: item.id, kind: item.kind, path: item.path, payload: payload, created: item.created,
                                editedAt: item.editedAt, seq: item.seq, attempts: item.attempts + 1, lastError: "这个任务的幂等键在电脑上被占了，换一个再交")
    }

    /// 队里还没交的任务（给列表、书架上的数字）。队列目录的修改时刻没变就用上次读的：
    /// 队里还有 E2 的同步件（剪藏正文可能上百万字），进度卡片每 3 秒问一次，不能每次都整个解一遍
    static func queued() -> [ServerQueue.Item] {
        guard let dir = ServerQueue.appGroupDir else { return [] }
        let stamp = (try? FileManager.default.attributesOfItem(atPath: dir.path))?[.modificationDate] as? Date
        return QueuedCache.shared.get(stamp) {
            ServerQueue.ordered(ServerQueue.load(from: dir).filter { $0.kind == .task })
        }
    }

    /// 没配对时要交回原来的路（GitHub、发件箱）的任务件。状态文件里已经记着交成功的（同 deliverOnce）：
    /// 不交回，直接出队，免得电脑上已经有的任务又从旧路跑一遍。只碰 kind 为 task 的件
    static func toHandBack() -> [ServerQueue.Item] {
        let sent = Set(loadRecords().filter { !$0.id.isEmpty }.map(\.queueID))
        var out: [ServerQueue.Item] = []
        for item in queued() {
            if sent.contains(item.id) {
                dequeue(item.id)
            } else if serverOnly(item.payload["task"] as? [String: Any]) {
                // 整理、改名、综述只走服务端：不交回 GitHub 或发件箱（用户说的那句话不能进 Issue）。
                // 记一笔「只在本机」，手机上的卡片照实显示
                saveRecords(upsert(loadRecords(), Record(queueID: item.id, title: item.payload["title"] as? String ?? "任务",
                                                         type: (item.payload["task"] as? [String: Any])?["type"] as? String ?? "",
                                                         kind: "", id: "", at: Date().timeIntervalSince1970,
                                                         failed: localNote, state: localState)))
                dequeue(item.id)
            } else {
                out.append(item)
            }
        }
        return out
    }

    /// 只走服务端的任务类型（整理指令、撤销、改名、综述、备注、智能助手的操作）。
    /// Spark/OrganizeOps.swift 里还有一份同样的名单，tests/test_remarks_ios.py 核对两份一致
    static let serverOnlyTypes: Set<String> = ["organize_plan", "organize_undo", "agent_name", "fold_digest", "remark_set", "agent_op"]
    static func serverOnly(_ task: [String: Any]?) -> Bool { serverOnlyTypes.contains(task?["type"] as? String ?? "") }
    /// 解除配对时没交、也不交回旧路的件：状态文件里记的 state 和给人看的一句
    static let localState = "local"
    static let localNote = "解除了配对，没交给电脑"

    /// 拿回一件还没交过的任务（整理的撤销用）：还在队里、一次都没试着交过、这会儿也没在交，就拿掉，返回 true。
    /// 交过、正在交、不在队里：false，调用方按「可能交过了」处理（排一件撤销任务）
    static func withdraw(_ id: String) async -> Bool {
        guard let dir = ServerQueue.appGroupDir, ServerQueue.validID(id),
              let item = ServerQueue.load(from: dir).first(where: { $0.id == id && $0.kind == .task }),
              item.attempts == 0, Notes.shared.get(id) == nil,
              !loadRecords().contains(where: { $0.queueID == id && !$0.id.isEmpty }),
              await !Flight.shared.isRunning(id) else { return false }
        return (try? FileManager.default.removeItem(at: ServerQueue.fileURL(id, in: dir))) != nil
    }

    /// 从队里拿掉一件（不交了、交回了原来的路）
    static func dequeue(_ id: String) {
        guard let dir = ServerQueue.appGroupDir, let item = queued().first(where: { $0.id == id }) else { return }
        _ = try? ServerQueue.finish(item, outcome: .terminal, error: nil, in: dir)
    }

    final class QueuedCache {
        static let shared = QueuedCache()
        private let lock = NSLock()
        private var stamp: Date?
        private var items: [ServerQueue.Item] = []
        func get(_ now: Date?, _ load: () -> [ServerQueue.Item]) -> [ServerQueue.Item] {
            lock.lock(); defer { lock.unlock() }
            if let now, now == stamp { return items }
            items = load()
            stamp = now
            return items
        }
    }

    // MARK: 列表（纯函数）

    /// GET /api/v1/tasks 的一项
    struct ServerJob: Equatable {
        let kind: String
        let id: String
        let stage: String
        let done: Bool
        let paused: Bool
        let createdAt: Double
    }

    static func parseList(_ data: Data?) -> [ServerJob]? {
        guard let data, let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let list = obj["tasks"] as? [[String: Any]] else { return nil }
        return list.compactMap { t in
            guard let kind = t["kind"] as? String, let id = t["id"] as? String else { return nil }
            return ServerJob(kind: kind, id: id, stage: t["stage"] as? String ?? "", done: t["done"] as? Bool ?? false,
                             paused: t["paused"] as? Bool ?? false, createdAt: t["created_at"] as? Double ?? 0)
        }
    }

    /// 任务页上的一行
    struct Row: Identifiable, Equatable {
        enum Source: String { case server, queued, failed }
        let id: String
        let source: Source
        let title: String
        let label: String
        /// queued / waiting / running / paused / done / failed / stopped
        let state: String
        let text: String
        var kind = ""
        var jobID = ""
        var current = 0
        var total = 0
        /// 检查好几个订阅：第几个、一共几个（服务端进度的 part/parts；老版服务端没有，是 0）
        var part = 0
        var parts = 0
        var step = ""
        var item = ""
        var mine = true
        var canPause = false
        var canResume = false
        var canCancel = false
        var at: Double = 0
    }

    static func label(type: String, kind: String) -> String {
        switch type.isEmpty ? kind : type {
        case "link": return "处理链接"
        case "check": return "检查订阅"
        case "report": return "洞察分析"
        case "review": return "复盘"
        case "cleanup", "image_cleanup": return "数据清理"
        case "transcribe": return "转写"
        case "organize_plan", "organize_undo", "organize": return "整理"
        case "agent_name": return "改名"
        case "fold_digest": return "综述"
        case "remark_set": return "备注"
        case "agent_op": return "助手操作"
        case "summit": return "会议、节目"
        case "track": return "信息订阅"
        case "notes": return "洞察分析"
        case "remote": return "手机交的任务"
        default: return "电脑上的任务"
        }
    }

    /// 每类任务能做的操作（同服务端 job_control）
    static func controls(kind: String) -> (pause: Bool, resume: Bool, cancel: Bool) {
        switch kind {
        case "remote", "summit", "track": return (true, true, true)
        case "notes", "transcribe": return (false, false, true)
        default: return (false, false, false)
        }
    }

    /// 服务端任务的状态：组合任务看它自己的 state，别的看 done、paused 和进度里的 error、stopped
    static func state(_ job: ServerJob, detail: [String: Any]?) -> String {
        if job.kind == "remote", let s = detail?["state"] as? String, !s.isEmpty {
            // 已结束的不显示在跑、在等、暂停（服务重启后标成中断的旧记录，state 可能还停在 running）
            if job.done, ["running", "waiting", "paused"].contains(s) {
                if let e = detail?["error"] as? String, !e.isEmpty { return "failed" }
                return job.stage == "中断" ? "failed" : "done"
            }
            return s
        }
        if job.done {
            if detail?["stopped"] as? Bool == true || detail?["stop_requested"] as? Bool == true { return "stopped" }
            if let e = detail?["error"] as? String, !e.isEmpty { return "failed" }
            if detail?["ok"] as? Bool == false { return "failed" }
            return "done"
        }
        if job.paused { return "paused" }
        return job.stage == "queued" || job.stage == "waiting" ? "waiting" : "running"
    }

    static func text(_ job: ServerJob, state: String, detail: [String: Any]?) -> String {
        if job.kind == "remote", let t = detail?["text"] as? String, !t.isEmpty { return t }
        if state == "failed", let e = detail?["error"] as? String, !e.isEmpty { return "没成功：\(e)" }
        switch state {
        case "done": return "完成"
        case "stopped": return "停止了"
        case "paused": return "暂停了"
        case "waiting": return "等电脑开始"
        default:
            let cur = detail?["current"] as? Int ?? 0, total = detail?["total"] as? Int ?? 0
            return total > 0 ? "第 \(cur)/\(total) 条" : "电脑正在跑"
        }
    }

    /// 合成任务页的服务端那一块：
    /// - 队里还没交的（queued），带上次交的结果；
    /// - 没交上的（状态文件里 failed 的）；
    /// - 服务端列表里的：手机交的（状态文件里有）都列；别处起的只列没结束的；组合任务的子任务不单列。
    /// 顺序：没结束的在前（队里的在最前），然后没成功的，然后完成的；同组里新的在前
    static func merge(server: [ServerJob], details: [String: [String: Any]], records: [Record],
                      queued: [ServerQueue.Item], notes: [String: String]) -> [Row] {
        var rows: [Row] = []
        for q in queued {
            let note = notes[q.id] ?? (q.lastError ?? (q.attempts > 0 ? offlineNote : "等着交给电脑"))
            let type = (q.payload["task"] as? [String: Any])?["type"] as? String ?? ""
            rows.append(Row(id: "q:\(q.id)", source: .queued, title: q.payload["title"] as? String ?? "任务",
                            label: label(type: type, kind: ""), state: "queued", text: note,
                            at: q.created.timeIntervalSince1970))
        }
        for r in records where r.id.isEmpty {
            guard let why = r.failed else { continue }
            rows.append(Row(id: "f:\(r.queueID)", source: .failed, title: r.title, label: label(type: r.type, kind: ""),
                            state: "failed", text: "没交上：\(why)", at: r.at))
        }
        var children = Set<String>()
        for job in server where job.kind == "remote" {
            if let c = details["\(job.kind)/\(job.id)"]?["child"] as? [String: Any],
               let ck = c["kind"] as? String, let cid = c["id"] as? String { children.insert("\(ck)/\(cid)") }
        }
        let mineByKey = Dictionary(records.filter { !$0.id.isEmpty }.map { ("\($0.kind)/\($0.id)", $0) },
                                   uniquingKeysWith: { a, _ in a })
        for job in server {
            let key = "\(job.kind)/\(job.id)"
            if children.contains(key) { continue }
            let rec = mineByKey[key]
            if rec == nil && job.done { continue }
            let d = details[key]
            let st = state(job, detail: d)
            let c = controls(kind: job.kind)
            let live = !["done", "failed", "stopped"].contains(st)
            var title = rec?.title ?? (d?["title"] as? String ?? "")
            if title.isEmpty { title = label(type: "", kind: job.kind) }
            var row = Row(id: "s:\(key)", source: .server, title: title, label: label(type: rec?.type ?? "", kind: job.kind),
                          state: st, text: text(job, state: st, detail: d), kind: job.kind, jobID: job.id,
                          mine: rec != nil, at: job.createdAt)
            row.current = d?["current"] as? Int ?? 0
            row.total = d?["total"] as? Int ?? 0
            row.part = d?["part"] as? Int ?? 0
            row.parts = d?["parts"] as? Int ?? 0
            row.step = d?["step"] as? String ?? ""
            row.item = d?["item"] as? String ?? ""
            row.canPause = c.pause && live && st != "paused"
            row.canResume = c.resume && st == "paused"
            row.canCancel = c.cancel && live
            rows.append(row)
        }
        func group(_ r: Row) -> Int {
            switch r.state {
            case "queued": return 0
            case "running", "paused", "waiting": return 1
            case "failed": return 2
            default: return 3
            }
        }
        return rows.sorted { a, b in
            let ga = group(a), gb = group(b)
            if ga != gb { return ga < gb }
            if a.at != b.at { return a.at > b.at }
            return a.id < b.id
        }
    }

    /// 合成以后把最近看到的状态记回状态文件（复盘页「等电脑」的那几行用）。纯函数
    static func noteStates(_ records: [Record], rows: [Row]) -> [Record] {
        let byKey = Dictionary(rows.filter { $0.source == .server }.map { ("\($0.kind)/\($0.jobID)", $0.state) },
                               uniquingKeysWith: { a, _ in a })
        return records.map { r in
            var r = r
            if let s = byKey["\(r.kind)/\(r.id)"] { r.state = s }
            return r
        }
    }
}
