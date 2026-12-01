import CryptoKit
import Foundation

/// 手机笔记库同步改走电脑服务端（阶段 E2）：请求怎么拼、结果怎么认、离线队列怎么交、文件树怎么读。
///
/// 只用 Foundation、CryptoKit，加上 ServerQueue（Shared/ServerQueue.swift）、ServerClient（ServerAPI.swift）、
/// PendingEdits.Last（PendingEdits.swift）、PDFOutbox.sha256File（PDFOutbox.swift）：tests/test_server_sync_ios.py 用 swiftc 单独编出来，跟电脑上真的设备入口对着测。
/// 跟 App 打交道的那层（什么时候交、交完怎么对账）在 ServerSync.swift。
///
/// 每种改动走哪个接口（docs/api-v1.md「同步接口」「一件发件箱任务」）：
/// - save（文档修改、放回原处、重新交给电脑、随手记、剪藏）：PUT /sync/file。base、bases 放 If-Match，
///   其余字段放 X-Spark-Edit（只用 ASCII）。X-Spark-Edit 超过服务端上限（几十张图的 images）：整件改走 POST /sync/item；
/// - delete：DELETE /sync/file，key、keys、shas、edited_at 放 X-Spark-Edit；
/// - purge_images、images、track_item、episode_item：POST /sync/item，请求体就是发件箱里的那个 task；
/// - 论文 PDF：POST /sync/attachment（ServerSync.swift 在交队列之前先传）。
/// 每件用队列里的 id 当 Idempotency-Key，重试用同一个。
enum ServerSyncCore {
    /// 同 core/api_v1/sync.MAX_EDIT_HEADER
    static let maxEditHeader = 60000
    /// 同 core/api_v1/sync.MAX_BASES、PendingEdits.maxBases
    static let maxBases = 32
    /// X-Spark-Edit 里能放的字段（同 core/api_v1/sync.SAVE_EDIT_FIELDS、DELETE_EDIT_FIELDS）。别的字段服务端不收，不放
    static let saveEditFields: Set<String> = ["replace", "new", "restore", "key", "cancels", "later", "images",
                                              "restored_from", "edited_at"]
    static let deleteEditFields: Set<String> = ["key", "keys", "shas", "edited_at"]
    /// 交给服务端同步接口的改动种类：发件箱的同步类（Outbox.syncTypes）加上 images（手机下好的图让电脑也下一份）
    static let types: Set<String> = ["save", "delete", "purge_images", "images", "track_item", "episode_item"]

    // MARK: 拼请求

    struct Request: Equatable {
        var method: String
        var path: String
        var query: String = ""
        var headers: [String: String] = [:]
        var body: Data?
        /// X-Spark-Edit 太长，save 改走了 /sync/item
        var fellBack = false
    }

    /// 查询参数的值：除了字母、数字和 -._~/ 都按 UTF-8 百分号编码（+、&、=、#、空格、中文都编；服务端会把 + 当成空格）
    static func encode(_ s: String) -> String {
        let allowed = CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~/")
        return s.addingPercentEncoding(withAllowedCharacters: allowed) ?? ""
    }

    /// 排好键的 JSON，非 ASCII 字符写成 \uXXXX（超出 BMP 的写成代理对）。服务端的 X-Spark-Edit 只收 ASCII
    static func asciiJSON(_ obj: [String: Any]) -> String? {
        guard JSONSerialization.isValidJSONObject(obj),
              let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys, .withoutEscapingSlashes]),
              let text = String(data: data, encoding: .utf8) else { return nil }
        var out = ""
        out.reserveCapacity(text.utf8.count)
        for unit in text.utf16 {
            if unit < 0x80 {
                out.unicodeScalars.append(Unicode.Scalar(UInt8(unit)))
            } else {
                out += String(format: "\\u%04x", unit)
            }
        }
        return out
    }

    static func sha256(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    /// 跟 git、GitHub 文件树、数据线清单一样的 blob sha
    static func blobSHA(_ data: Data) -> String {
        Insecure.SHA1.hash(data: Data("blob \(data.count)\0".utf8) + data).map { String(format: "%02x", $0) }.joined()
    }

    /// 服务端给的路径能不能写进手机那份笔记库：相对、用 / 分段、没有空段和 . / .. 段、没有反斜杠和控制字符
    static func safePath(_ p: String) -> Bool {
        guard !p.isEmpty, !p.hasPrefix("/"), !p.contains("\\"), p.utf8.count <= 1024,
              !p.unicodeScalars.contains(where: { $0.value < 0x20 || $0.value == 0x7F }) else { return false }
        return p.split(separator: "/", omittingEmptySubsequences: false).allSatisfy { !$0.isEmpty && $0 != "." && $0 != ".." }
    }

    static func isHex64(_ s: String) -> Bool {
        s.utf8.count == 64 && s.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
    }

    /// 任务里的 base、bases → If-Match：base 排第一，其余按原样，去重，最多 maxBases 个。没有就是 nil
    static func ifMatch(_ task: [String: Any]) -> String? {
        var list: [String] = []
        if let b = task["base"] as? String { list.append(b) }
        list += task["bases"] as? [String] ?? []
        var seen = Set<String>()
        list = list.filter { isHex64($0) && seen.insert($0).inserted }
        guard !list.isEmpty else { return nil }
        return list.prefix(maxBases).map { "\"\($0)\"" }.joined(separator: ", ")
    }

    /// 离线队列里同一路径串行用的路径：存、删、图片是那篇文章；信息跟进是那篇文章；一期节目是节目文件夹
    static func queuePath(_ task: [String: Any]) -> String? {
        switch task["type"] as? String {
        case "track_item":
            guard let f = task["folder"] as? String, let n = task["name"] as? String else { return nil }
            return "\(f)/\(n)"
        case "episode_item": return task["folder"] as? String
        default: return task["path"] as? String
        }
    }

    /// 一件改动 → 一个请求。认不出的（种类不对、缺路径或正文）给 nil：调用方当成终结的失败
    static func plan(_ task: [String: Any]) -> Request? {
        guard let kind = task["type"] as? String, types.contains(kind) else { return nil }
        switch kind {
        case "save":
            guard let path = task["path"] as? String, let content = task["content"] as? String else { return nil }
            let edit = task.filter { saveEditFields.contains($0.key) }
            guard let editJSON = edit.isEmpty ? "" : asciiJSON(edit) else { return nil }
            if editJSON.utf8.count > maxEditHeader {
                var r = item(task)
                r?.fellBack = true
                return r
            }
            let body = Data(content.utf8)
            var h = ["X-Content-SHA256": sha256(body), "Content-Type": "text/markdown; charset=utf-8"]
            if let m = ifMatch(task) { h["If-Match"] = m }
            if !editJSON.isEmpty { h["X-Spark-Edit"] = editJSON }
            return Request(method: "PUT", path: "/api/v1/sync/file", query: "path=\(encode(path))", headers: h, body: body)
        case "delete":
            guard let path = task["path"] as? String else { return nil }
            var edit = task.filter { deleteEditFields.contains($0.key) }
            // 服务端各收前 64 个（core/remote_tasks.parse_task）：多的不带，X-Spark-Edit 不会超长
            for k in ["keys", "shas"] { if let a = edit[k] as? [Any] { edit[k] = Array(a.prefix(64)) } }
            var h: [String: String] = [:]
            if !edit.isEmpty {
                guard let e = asciiJSON(edit) else { return nil }
                h["X-Spark-Edit"] = e
            }
            return Request(method: "DELETE", path: "/api/v1/sync/file", query: "path=\(encode(path))", headers: h, body: nil)
        default:
            return item(task)
        }
    }

    private static func item(_ task: [String: Any]) -> Request? {
        guard JSONSerialization.isValidJSONObject(task),
              let body = try? JSONSerialization.data(withJSONObject: task, options: [.sortedKeys, .withoutEscapingSlashes])
        else { return nil }
        return Request(method: "POST", path: "/api/v1/sync/item", headers: ["Content-Type": "application/json"], body: body)
    }

    // MARK: 认结果

    /// 错误体 {"error": {"code", "message"}} 里的 code、message
    static func errorParts(_ body: Data) -> (code: String?, message: String?) {
        let err = (try? JSONSerialization.jsonObject(with: body) as? [String: Any])?["error"] as? [String: Any]
        return (err?["code"] as? String, err?["message"] as? String)
    }

    /// 一次 HTTP 结果 → 待确认修改要的「最后那个任务怎么样了」（PendingEdits.Last），规则同数据线带回的结果：
    /// - 2xx：done，带 applied_sha（电脑写进去那一版的 blob sha；电脑上已经删了、不再建时没有）；
    /// - 409 conflict / taken、410 gone、422 rejected：failed，kind 跟数据线一样；
    /// - 别的终结 4xx（路径不合规、太大……）：failed，kind 是 rejected；
    /// - 暂时性的、停队列的（ServerQueue.classify 不是 success / terminal）：nil，还在等。
    static func last(status: Int, body: Data) -> PendingEdits.Last? {
        let code = errorParts(body).code
        switch ServerQueue.classify(.http(status: status, code: code)) {
        case .success:
            let obj = try? JSONSerialization.jsonObject(with: body) as? [String: Any]
            return PendingEdits.Last(state: "done", appliedSHA: obj?["applied_sha"] as? String,
                                     actualPath: (obj?["actual_path"] as? String).flatMap { safePath($0) ? $0 : nil })
        case .terminal:
            let kind: String
            switch (status, code) {
            case (409, "taken"?): kind = "taken"
            case (409, _): kind = "conflict"
            case (410, _): kind = "gone"
            default: kind = "rejected"
            }
            return PendingEdits.Last(state: "failed", kind: kind)
        case .transient, .halt:
            return nil
        }
    }

    /// 给人看的一句话：成功取 result，失败取 message
    static func text(status: Int, body: Data) -> String {
        if (200..<300).contains(status) {
            return (try? JSONSerialization.jsonObject(with: body) as? [String: Any])?["result"] as? String ?? "完成"
        }
        let m = errorParts(body).message ?? ""
        return m.isEmpty ? "电脑返回 \(status)" : m
    }

    /// 连接层出错 → 队列要的 Attempt
    static func attempt(_ error: Error) -> ServerQueue.Attempt {
        if let e = error as? ServerAPIError, e == .certMismatch { return .certMismatch }
        if let e = error as? URLError, e.code == .timedOut { return .timeout }
        return .offline
    }

    // MARK: 交一件

    /// 交一件结果：Attempt 给队列分类；status、body 是收到的响应（没收到是 0、空）
    struct Delivery {
        var attempt: ServerQueue.Attempt
        var status: Int = 0
        var body = Data()
        var error: String?
    }

    /// 交一件同步类改动。payload 是 {"title", "task"}（ServerSync.send 写进队列的）
    static func deliver(_ item: ServerQueue.Item, client: ServerClient) async -> Delivery {
        guard let task = item.payload["task"] as? [String: Any], let req = plan(task) else {
            // 本地就认不出来：当成服务端回了 400，终结、出队，结果记成 rejected
            let body = Data(#"{"error": {"code": "bad_request", "message": "手机上这件改动的内容不对，没交"}}"#.utf8)
            return Delivery(attempt: .http(status: 400, code: "bad_request"), status: 400, body: body, error: "内容不对")
        }
        var headers = req.headers
        headers["Idempotency-Key"] = item.payload["idem_key"] as? String ?? item.id   // 换过键的用新键
        headers["Accept"] = "application/json"
        do {
            let r = try await client.send(req.method, req.path, query: req.query, headers: headers, body: req.body)
            let code = errorParts(r.body).code
            let ok = (200..<300).contains(r.status)
            return Delivery(attempt: .http(status: r.status, code: code), status: r.status, body: r.body,
                            error: ok ? nil : text(status: r.status, body: r.body))
        } catch {
            return Delivery(attempt: attempt(error), error: (error as? ServerAPIError)?.message ?? "连不上电脑")
        }
    }

    /// 传一个附件（论文 PDF）：POST /sync/attachment，流式读文件，X-Content-SHA256 按整份内容算。
    /// key：幂等键（同一个文件重传用同一个）
    static func uploadAttachment(path: String, file: URL, key: String, client: ServerClient) async -> Delivery {
        guard let hex = PDFOutbox.sha256File(file) else {
            return Delivery(attempt: .http(status: 400, code: "bad_request"), status: 400, error: "手机上读不到这个文件")
        }
        let headers = ["Idempotency-Key": key, "X-Content-SHA256": hex, "Content-Type": "application/octet-stream",
                       "Accept": "application/json"]
        do {
            let r = try await client.send("POST", "/api/v1/sync/attachment", query: "path=\(encode(path))", headers: headers,
                                          bodyFile: file, idle: 60, total: 600)
            return Delivery(attempt: .http(status: r.status, code: errorParts(r.body).code), status: r.status, body: r.body,
                            error: (200..<300).contains(r.status) ? nil : text(status: r.status, body: r.body))
        } catch {
            return Delivery(attempt: attempt(error), error: (error as? ServerAPIError)?.message ?? "连不上电脑")
        }
    }

    // MARK: 交队列

    struct DrainReport: Equatable {
        /// 交成的、终结失败的各几件
        var delivered = 0
        var failed = 0
        /// 连不上、超时：这一轮没交完，剩下的留着
        var offline = false
        /// 停队列的那次结果（401、版本过低、证书不对）
        var halted: ServerQueue.Attempt?
        var haltMessage: String?
        /// 这一轮最后一次暂时性失败的说明（503 sync_busy、507 conflicts_full……）
        var lastTransient: String?
    }

    /// 按 ServerQueue.ready 的顺序交，同一路径串行：一轮交完放出来的那几件，有一件出队了就再来一轮，直到没有进展。
    /// 只交 kind 为 sync 的件；kind 为 task 的件不碰（不删、不改写），由 E3 的任务发队自己交。
    /// 暂时性失败的那件这次不再重试（下次同步再交），它后面同一路径的也等着。
    /// - 成功、终结的失败：结果记进 results（ServerResults），出队；
    /// - 暂时性的：留着（attempts 加一）。连不上、超时就整轮停（剩下的反正也交不出去）；
    /// - 停队列：整轮停，剩下的都留着；
    /// - 422 idempotency_key_reused（这个键在服务端已经用在别的请求上）：不算终结。换一个新的幂等键（payload 的 idem_key）
    ///   重写进队列、attempts 加一，再交一次；换过一次键还是 422，就按停队列处理，不删。
    ///   队列 id 不换：待确认修改、删除、图片任务都按队列 id 查结果，换了 id 就对不上了。
    /// 交一件之前在锁里核对文件还在、记成「正在交」：drop 不会撤掉正在交的那件，撤掉的也不会再交。now 只给测试用
    static func drain(dir: URL, results: URL, sync: (ServerQueue.Item) async -> Delivery,
                      now: () -> Date = Date.init) async -> DrainReport {
        var report = DrainReport()
        var waiting = Set<String>()   // 这一轮暂时性失败的：不再重试，同一路径后面的也不放出（ready 照旧只放最前面那件）
        defer { setInFlight(nil) }
        for _ in 0..<64 {
            let ready = ServerQueue.ready(ServerQueue.load(from: dir).filter { $0.kind == .sync })
                .filter { !waiting.contains($0.id) }
            if ready.isEmpty { break }
            var progressed = false
            for item in ready {
                guard begin(item.id, in: dir) else { continue }   // 刚被撤掉了
                let d = await sync(item)
                if case .http(422, "idempotency_key_reused") = d.attempt {
                    if item.payload["rekeyed"] as? Bool == true {
                        _ = try? ServerQueue.finish(item, outcome: .halt, error: d.error, in: dir)
                        setInFlight(nil)
                        report.halted = d.attempt
                        report.haltMessage = d.error ?? "这件改动的幂等键跟电脑上的记录对不上，先留着"
                        return report
                    }
                    var payload = item.payload
                    payload["idem_key"] = UUID().uuidString.lowercased()
                    payload["rekeyed"] = true
                    let next = ServerQueue.Item(id: item.id, kind: item.kind, path: item.path, payload: payload,
                                                created: item.created, editedAt: item.editedAt, seq: item.seq,
                                                attempts: item.attempts + 1, lastError: d.error)
                    try? ServerQueue.write(next, to: dir)
                    setInFlight(nil)
                    progressed = true
                    continue
                }
                let outcome = ServerQueue.classify(d.attempt)
                if let last = last(status: d.status, body: d.body), outcome == .success || outcome == .terminal {
                    let t = item.payload["task"] as? [String: Any] ?? [:]
                    ServerResults.record(item.id, last: last, text: text(status: d.status, body: d.body),
                                         type: t["type"] as? String, path: item.path, at: now(), in: results)
                }
                _ = try? ServerQueue.finish(item, outcome: outcome, error: d.error, in: dir)
                setInFlight(nil)
                switch outcome {
                case .success:
                    report.delivered += 1
                    progressed = true
                case .terminal:
                    report.failed += 1
                    progressed = true
                case .halt:
                    report.halted = d.attempt
                    report.haltMessage = d.error
                    return report
                case .transient:
                    if d.attempt == .offline || d.attempt == .timeout {
                        report.offline = true
                        return report
                    }
                    report.lastTransient = d.error
                    waiting.insert(item.id)
                }
            }
            if !progressed { break }
        }
        return report
    }

    // MARK: 正在交的那一件（drop 跟 drain 交错）

    private static let flightLock = NSLock()
    nonisolated(unsafe) private static var inFlight: String?

    private static func setInFlight(_ id: String?) {
        flightLock.lock(); inFlight = id; flightLock.unlock()
    }

    /// 要交这一件了：文件还在就记成「正在交」，返回 true；已经被撤掉返回 false
    private static func begin(_ id: String, in dir: URL) -> Bool {
        flightLock.lock(); defer { flightLock.unlock() }
        guard FileManager.default.fileExists(atPath: ServerQueue.fileURL(id, in: dir).path) else { return false }
        inFlight = id
        return true
    }

    /// 从队列里撤掉一件还没交的。正在交的那一件不动（交完照常出队），返回 false；别的照常删，返回 true
    @discardableResult
    static func drop(_ id: String, in dir: URL) -> Bool {
        guard ServerQueue.validID(id) else { return false }
        flightLock.lock(); defer { flightLock.unlock() }
        if inFlight == id { return false }
        try? FileManager.default.removeItem(at: ServerQueue.fileURL(id, in: dir))
        return true
    }

    /// 现在正在交的那一件（测试、诊断用）
    static var delivering: String? {
        flightLock.lock(); defer { flightLock.unlock() }
        return inFlight
    }

    // MARK: 文件树、批量下载

    struct TreeFile: Equatable {
        let path: String
        let sha: String
        let size: Int
    }

    /// GET /sync/tree 的返回 → (文件, 墓碑, generated_at)。格式不对给 nil
    static func parseTree(_ data: Data) -> (files: [TreeFile], deleted: [String: [String]], generated: String)? {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let files = obj["files"] as? [[String: Any]] else { return nil }
        let list = files.compactMap { f -> TreeFile? in
            guard let p = f["path"] as? String, safePath(p), let s = f["sha"] as? String else { return nil }
            return TreeFile(path: p, sha: s, size: f["size"] as? Int ?? 0)
        }
        let deleted = (obj["deleted"] as? [String: Any] ?? [:]).compactMapValues { $0 as? [String] }
        return (list, deleted, obj["generated_at"] as? String ?? "")
    }

    /// GET /sync/tree 回答里的 moves（笔记库分层搬家的别名表，docs/api-v1.md）：没有这一项（没搬过家、老版服务端）是空表
    static func parseMoves(_ data: Data) -> VaultMoves {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return VaultMoves() }
        return VaultMoves.parse(obj["moves"])
    }

    /// 批量下载怎么分批：每批最多 maxFiles 个、加起来最多 maxBytes；单个就超过 maxBytes 的另外一个一个下（single）
    static func batches(_ files: [TreeFile], maxFiles: Int = 200, maxBytes: Int = 16 << 20)
        -> (batches: [[TreeFile]], single: [TreeFile]) {
        var out: [[TreeFile]] = [], single: [TreeFile] = [], cur: [TreeFile] = [], bytes = 0
        for f in files {
            if f.size > maxBytes { single.append(f); continue }
            if !cur.isEmpty, cur.count >= maxFiles || bytes + f.size > maxBytes {
                out.append(cur)
                cur = []
                bytes = 0
            }
            cur.append(f)
            bytes += f.size
        }
        if !cur.isEmpty { out.append(cur) }
        return (out, single)
    }

    /// POST /sync/files 的返回 → [(路径, 内容, blob sha)]。出错的项（not_found、too_large、changed）、解不开的跳过
    static func parseFiles(_ data: Data) -> [(path: String, data: Data, sha: String)] {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let files = obj["files"] as? [[String: Any]] else { return [] }
        return files.compactMap { f in
            guard f["error"] == nil, let p = f["path"] as? String, safePath(p), let b64 = f["data"] as? String,
                  let d = Data(base64Encoded: b64), let s = f["sha"] as? String else { return nil }
            return (p, d, s)
        }
    }
}

/// 交给服务端的同步类改动的结果：App 自己的 Application Support/server-results.json（ServerSync.swift 给路径）。
/// {"version": 1, "tasks": {<队列 id>: {"state": "done" / "failed", "applied_sha", "kind", "text", "type", "path", "at"}}}。
/// 待确认修改、删除、图片任务按队列 id 来这里查结果（Vault.taskStatus、reconcilePending），跟数据线带回的
/// .spark-cable-tasks.json 一个格式。整个文件原子写。
enum ServerResults {
    /// 没人指着、又超过这么久的记录清掉
    static let keepSeconds: TimeInterval = 30 * 86400
    /// 最多留这么多条（没人指着的先清最早的）
    static let maxEntries = 2000

    static func load(_ url: URL) -> [String: [String: Any]] {
        guard let data = try? Data(contentsOf: url),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return [:] }
        return obj["tasks"] as? [String: [String: Any]] ?? [:]
    }

    static func save(_ tasks: [String: [String: Any]], to url: URL) {
        let obj: [String: Any] = ["version": 1, "tasks": tasks]
        guard let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys, .withoutEscapingSlashes]) else { return }
        try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try? data.write(to: url, options: .atomic)
    }

    static func record(_ id: String, last: PendingEdits.Last, text: String, type: String?, path: String?, at: Date, in url: URL) {
        var all = load(url)
        var row: [String: Any] = ["state": last.state ?? "done", "text": text, "at": at.timeIntervalSince1970]
        if let a = last.appliedSHA { row["applied_sha"] = a }
        if let k = last.kind { row["kind"] = k }
        if let a = last.actualPath { row["actual_path"] = a }
        if let type { row["type"] = type }
        if let path { row["path"] = path }
        all[id] = row
        save(all, to: url)
    }

    /// 一条记录 → PendingEdits.Last
    static func last(_ row: [String: Any]) -> PendingEdits.Last? {
        guard let state = row["state"] as? String else { return nil }
        return PendingEdits.Last(state: state, appliedSHA: row["applied_sha"] as? String, kind: row["kind"] as? String,
                                 actualPath: row["actual_path"] as? String)
    }

    /// 清旧记录（纯函数）：needed 里的（待确认修改、删除、废纸篓、图片任务还指着的）一律留；别的超过 keepSeconds 的清掉，
    /// 剩下的超过 maxEntries 条时先清最早的
    static func pruned(_ tasks: [String: [String: Any]], needed: Set<String>, now: Date) -> [String: [String: Any]] {
        let cutoff = now.timeIntervalSince1970 - keepSeconds
        var out = tasks.filter { needed.contains($0.key) || ($0.value["at"] as? Double ?? 0) >= cutoff }
        let loose = out.filter { !needed.contains($0.key) }
            .sorted { ($0.value["at"] as? Double ?? 0, $0.key) < ($1.value["at"] as? Double ?? 0, $1.key) }
        let extra = out.count - maxEntries
        if extra > 0 { for (k, _) in loose.prefix(extra) { out[k] = nil } }
        return out
    }
}
