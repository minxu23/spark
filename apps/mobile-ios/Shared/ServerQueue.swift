import Foundation

/// 手机直连电脑服务端时的离线队列（阶段 E2.0 骨架，还没接到任何调用方）。
///
/// 只在家里局域网直连服务端：出门时连不上，改动先排在这里，回家连上后按顺序交。
/// 目录：App Group 容器的 Library/Spark/server-queue/，一件一个 JSON 文件（<id>.json）。
/// 数据线同步不拉这个文件夹（core/cable_sync.py 只拉 outbox、readlog、pdfs 和旧根目录；
/// tests/test_server_queue.py 钉着）。
///
/// 规则：
/// - 按 (edited_at, created, seq, id) 排先后。时刻只存到毫秒，同一毫秒入队的几件靠 seq 分先后；
/// - 同一路径串行：同一 path 只放出最前面那件，交完（拿到终结结果）才放下一件。path 比较不分大小写和 Unicode 写法；
/// - 拿到终结结果（成功或终结的失败）才删文件；暂时性的失败记一次 attempts 和 last_error，留着下次再交；
/// - 写文件先写同目录的临时文件再 rename，中途断电不会留下半个文件。
/// 除了读写目录的几个函数，都是纯函数，E2（同步）、E3（任务）共用。
enum ServerQueue {
    /// App Group 容器里的相对路径
    static let relativeDir = "Library/Spark/server-queue"

    /// App Group 容器里的队列目录。不建目录（enqueue 时才建）
    static var appGroupDir: URL? {
        Fixture.groupContainer(FileManager.default.containerURL(forSecurityApplicationGroupIdentifier: SharedStore.groupID))?
            .appending(path: relativeDir, directoryHint: .isDirectory)
    }

    enum Kind: String { case sync, task }

    struct Item {
        /// 小写 UUID，兼作 Idempotency-Key（重试时用同一个）
        let id: String
        let kind: Kind
        /// 改的是哪个文件（同步类）；任务没有路径时为 nil，不参与串行
        let path: String?
        /// 要交的内容（JSON 对象）
        let payload: [String: Any]
        let created: Date
        /// 用户改这件东西的时刻：排先后的第一关键字
        let editedAt: Date
        /// 序号（入队时给）：排先后的第三关键字（见 nextSeq）。旧文件没有这个字段，按 0 读
        let seq: Int
        var attempts: Int
        var lastError: String?

        init(id: String = UUID().uuidString.lowercased(), kind: Kind, path: String?, payload: [String: Any],
             created: Date = Date(), editedAt: Date? = nil, seq: Int = 0, attempts: Int = 0, lastError: String? = nil) {
            self.id = id
            self.kind = kind
            self.path = path
            self.payload = payload
            self.created = created
            self.editedAt = editedAt ?? created
            self.seq = seq
            self.attempts = attempts
            self.lastError = lastError
        }
    }

    // MARK: 编码

    private static func formatter() -> ISO8601DateFormatter {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }

    static func encode(_ item: Item) throws -> Data {
        let f = formatter()
        var obj: [String: Any] = ["id": item.id, "kind": item.kind.rawValue, "payload": item.payload,
                                  "created": f.string(from: item.created), "edited_at": f.string(from: item.editedAt),
                                  "seq": item.seq, "attempts": item.attempts]
        obj["path"] = item.path ?? NSNull()
        obj["last_error"] = item.lastError ?? NSNull()
        return try JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys, .withoutEscapingSlashes])
    }

    /// 解不开、缺字段、id 写法不对：nil（读目录时跳过这个文件）
    static func decode(_ data: Data) -> Item? {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let id = obj["id"] as? String, validID(id),
              let kind = (obj["kind"] as? String).flatMap(Kind.init(rawValue:)),
              let payload = obj["payload"] as? [String: Any] else { return nil }
        let f = formatter()
        guard let created = (obj["created"] as? String).flatMap(f.date(from:)),
              let edited = (obj["edited_at"] as? String).flatMap(f.date(from:)) else { return nil }
        return Item(id: id, kind: kind, path: obj["path"] as? String, payload: payload, created: created, editedAt: edited,
                    seq: obj["seq"] as? Int ?? 0, attempts: obj["attempts"] as? Int ?? 0, lastError: obj["last_error"] as? String)
    }

    /// 文件名用 id：只收小写 UUID 写法，挡住 ../ 之类
    static func validID(_ id: String) -> Bool {
        UUID(uuidString: id) != nil && id == id.lowercased()
    }

    // MARK: 排先后

    /// 按 (edited_at, created, seq, id) 从早到晚
    static func ordered(_ items: [Item]) -> [Item] {
        items.sorted { a, b in
            if a.editedAt != b.editedAt { return a.editedAt < b.editedAt }
            if a.created != b.created { return a.created < b.created }
            if a.seq != b.seq { return a.seq < b.seq }
            return a.id < b.id
        }
    }

    /// 比较路径用的写法：Unicode 合成形式（NFC）、小写。跟服务端一样不分大小写和 NFC/NFD
    static func pathKey(_ path: String) -> String {
        path.precomposedStringWithCanonicalMapping.lowercased()
    }

    /// 这一轮可以交的：排好先后，同一路径只放出最前面那件；没有路径的都放出
    static func ready(_ items: [Item]) -> [Item] {
        var seen = Set<String>()
        return ordered(items).filter { item in
            guard let p = item.path else { return true }
            return seen.insert(pathKey(p)).inserted
        }
    }

    // MARK: 结果分类

    /// 交一次的结果（E2、E3 把 ServerAPIError 和 HTTP 状态换成这个）
    enum Attempt: Equatable {
        case offline        // 连不上（不在家、断网）
        case timeout
        case certMismatch   // 证书指纹对不上
        case http(status: Int, code: String?)
    }

    enum Outcome: Equatable {
        /// 成功：删掉
        case success
        /// 暂时性：留着，下次再交（同一个 id 当幂等键）
        case transient
        /// 整个队列先停：配对或版本出了问题，重配对、升级 App 后能交。留着，不删
        case halt
        /// 终结的失败：删掉，last_error 交给调用方给人看
        case terminal
    }

    /// 暂时性的 4xx：429 名额满；408、423、425 跟服务端幂等规则一致（docs/api-v1.md「幂等」：暂时性结果不记）
    static let transient4xx: Set<Int> = [408, 423, 425, 429]

    /// 纯函数。暂时性：断网、超时、429、5xx（503 sync_busy、507 conflicts_full 等，服务端不记幂等结果）、
    /// 409 idempotency_in_progress。停队列：401、409 client_too_old、证书对不上。成功：2xx。终结：其余 4xx。
    /// 1xx、3xx（客户端不跟重定向）当暂时性，不删。
    static func classify(_ attempt: Attempt) -> Outcome {
        switch attempt {
        case .offline, .timeout: return .transient
        case .certMismatch: return .halt
        case .http(let status, let code):
            switch status {
            case 200..<300: return .success
            case 401: return .halt
            case 409 where code == "client_too_old": return .halt
            case 409 where code == "idempotency_in_progress": return .transient
            case let s where transient4xx.contains(s): return .transient
            case 400..<500: return .terminal
            default: return .transient
            }
        }
    }

    /// 交完一次以后这件怎么办：nil 表示删掉（成功、终结的失败）；否则 attempts 加一、记下 last_error
    static func afterAttempt(_ item: Item, outcome: Outcome, error: String?) -> Item? {
        switch outcome {
        case .success, .terminal: return nil
        case .transient, .halt:
            var next = item
            next.attempts += 1
            next.lastError = error
            return next
        }
    }

    // MARK: 读写目录

    static func fileURL(_ id: String, in dir: URL) -> URL { dir.appending(path: "\(id).json") }

    /// 写进队列（已有同 id 的就覆盖）：先写同目录的临时文件，再 rename
    static func write(_ item: Item, to dir: URL) throws {
        guard validID(item.id) else { throw CocoaError(.fileWriteInvalidFileName) }
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let data = try encode(item)
        let tmp = dir.appending(path: ".\(item.id).\(UUID().uuidString.lowercased()).tmp")
        try data.write(to: tmp)
        if rename(tmp.path, fileURL(item.id, in: dir).path) != 0 {
            let err = errno
            try? FileManager.default.removeItem(at: tmp)
            throw POSIXError(POSIXErrorCode(rawValue: err) ?? .EIO)
        }
    }

    private static let seqLock = NSLock()
    private static var lastSeq = 0

    /// 下一个入队序号：墙上时钟的纳秒数，同一进程里严格递增（时钟回拨或同一纳秒也比上一个大 1）。
    /// 主 App 和分享扩展各数各的，不加文件锁（App Group 里挂起时拿着文件锁会被系统杀掉）：
    /// 两个进程同时入队时按纳秒时刻排，碰巧一样再按 id 排；各写各的 <id>.json，不丢件
    static func nextSeq() -> Int {
        seqLock.lock()
        defer { seqLock.unlock() }
        var ts = timespec()
        clock_gettime(CLOCK_REALTIME, &ts)
        lastSeq = max(lastSeq + 1, Int(ts.tv_sec) * 1_000_000_000 + Int(ts.tv_nsec))
        return lastSeq
    }

    /// 入队：新建一件写进 dir，返回这件
    @discardableResult
    static func enqueue(kind: Kind, path: String?, payload: [String: Any], editedAt: Date? = nil,
                        now: Date = Date(), in dir: URL) throws -> Item {
        let item = Item(kind: kind, path: path, payload: payload, created: now, editedAt: editedAt, seq: nextSeq())
        try write(item, to: dir)
        return item
    }

    /// 读出队列里的全部（没排序）。解不开的文件、临时文件跳过
    static func load(from dir: URL) -> [Item] {
        guard let names = try? FileManager.default.contentsOfDirectory(atPath: dir.path) else { return [] }
        return names.filter { $0.hasSuffix(".json") && !$0.hasPrefix(".") }.compactMap { name in
            guard let data = try? Data(contentsOf: dir.appending(path: name)), let item = decode(data),
                  name == "\(item.id).json" else { return nil }
            return item
        }
    }

    /// 出队：拿到结果后调。终结结果删文件，暂时性的写回（attempts 加一）。返回写回后的那件，删了给 nil
    @discardableResult
    static func finish(_ item: Item, outcome: Outcome, error: String?, in dir: URL) throws -> Item? {
        guard let next = afterAttempt(item, outcome: outcome, error: error) else {
            let url = fileURL(item.id, in: dir)
            if FileManager.default.fileExists(atPath: url.path) { try FileManager.default.removeItem(at: url) }
            return nil
        }
        try write(next, to: dir)
        return next
    }
}
