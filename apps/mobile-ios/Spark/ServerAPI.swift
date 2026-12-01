import Foundation
import CryptoKit
import Security

/// 电脑服务端设备入口（`/api/v1/`，见 docs/api-v1.md）的客户端。E1 调 `health` 和 `info`；E2 的同步用 `send`（ServerSyncCore.swift）。
///
/// - 只按证书指纹认电脑：服务端证书 DER 编码的 SHA-256（64 位小写十六进制）跟数据线同步时拿到的一致才连，
///   不走系统的证书信任链。对不上就断开，报「证书不对」。
/// - 每个请求带 `Authorization: Bearer <令牌>` 和 `X-Spark-Client-Version: <接口格式版本>`。
/// - 候选地址按顺序试，上次连上的排最前；连接超时 3 秒；全都连不上就报「连不上」，不自动重试。
/// - 不跟随重定向（令牌不会被带到别的地址）。不用缓存、不存 Cookie。
/// - 令牌只放进请求头：不打印、不进错误说明。
///
/// 这个文件只用 Foundation、CryptoKit、Security，App 里的类型只引用 NetGate（样例库模式的联网关口）：
/// tests/test_server_link_ios.py 用 swiftc 单独编出来（另给一个空的 NetGate），跟电脑上真的设备入口对着测。
enum ServerLinkCore {
    /// 手机支持的接口格式版本（docs/api-v1.md「版本协商」：正整数，不是 App 的版本号）
    static let clientFormatVersion = 1
    static let clientVersionHeader = "X-Spark-Client-Version"
    /// 连一个地址最多等这么久（秒）。在家里局域网，连得上的话远小于这个数
    static let connectTimeout: TimeInterval = 3
    /// 一个请求从头到尾最多这么久（秒）
    static let requestTimeout: TimeInterval = 10

    // MARK: 指纹

    /// 证书 DER 的 SHA-256，64 位小写十六进制
    static func fingerprint(der: Data) -> String {
        SHA256.hash(data: der).map { String(format: "%02x", $0) }.joined()
    }

    /// 是不是合规的指纹写法：64 位小写十六进制
    static func isFingerprint(_ s: String) -> Bool {
        s.utf8.count == 64 && s.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
    }

    /// 证书跟存下的指纹对不对得上。存下的指纹写法不对一律算对不上。逐字节比完，不提前退出
    static func fingerprintMatches(der: Data, expected: String) -> Bool {
        guard isFingerprint(expected) else { return false }
        let a = Array(fingerprint(der: der).utf8), b = Array(expected.utf8)
        guard a.count == b.count else { return false }
        var diff: UInt8 = 0
        for i in 0..<a.count { diff |= a[i] ^ b[i] }
        return diff == 0
    }

    // MARK: 连接信息文件

    /// 数据线同步推到 App Group 的 server.json（core/cable_sync.server_link）→ 连接信息。
    /// 令牌不空、指纹 64 位小写十六进制、端口 1...65535、至少一个合规地址才算数；不合规的地址丢掉。
    static func parseLink(_ data: Data) throws -> ServerLinkInfo {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw ServerAPIError.badLink("不是 JSON 对象")
        }
        guard let version = obj["version"] as? Int, version == 1 else { throw ServerAPIError.badLink("版本不认识") }
        guard let token = obj["token"] as? String, !token.isEmpty, token.utf8.count <= 512,
              token.utf8.allSatisfy({ $0 > 32 && $0 < 127 }) else { throw ServerAPIError.badLink("令牌不对") }
        guard let fp = obj["fingerprint"] as? String, isFingerprint(fp) else { throw ServerAPIError.badLink("证书指纹不对") }
        guard let port = obj["port"] as? Int, (1...65535).contains(port) else { throw ServerAPIError.badLink("端口不对") }
        var hosts: [String] = []
        for h in obj["hosts"] as? [Any] ?? [] {
            if let s = h as? String, validHost(s), !hosts.contains(s) { hosts.append(s) }
        }
        guard !hosts.isEmpty else { throw ServerAPIError.badLink("没有可用的地址") }
        return ServerLinkInfo(token: token, fingerprint: fp, port: port, hosts: hosts,
                              formatVersion: obj["format_version"] as? Int ?? 0)
    }

    /// 地址只收两种（手机只在家里局域网直连电脑）：
    /// - 以 .local 结尾的主机名（Bonjour 名，如 Mins-MacBook.local），每段只有字母、数字、连字符；
    /// - 私网 IPv4：10.0.0.0/8、172.16.0.0/12、192.168.0.0/16、169.254.0.0/16。
    ///   跟服务端 is_lan_address 放行的 IPv4 段一致，只去掉 127.0.0.0/8（手机上的 127 是手机自己）。
    ///   100.64.0.0/10（Tailscale 等）和别的公网地址都不收。
    /// 不收 IPv6、带端口、路径、用户名的写法
    static func validHost(_ s: String) -> Bool {
        guard !s.isEmpty, s.utf8.count <= 253 else { return false }
        if let ip = ipv4(s) { return isPrivateIPv4(ip) }
        guard s.lowercased().hasSuffix(".local") else { return false }
        return s.range(of: #"^[A-Za-z0-9]([A-Za-z0-9-]{0,62})(\.[A-Za-z0-9]([A-Za-z0-9-]{0,62}))*$"#,
                       options: .regularExpression) != nil
    }

    /// 点分十进制的 IPv4 → 四个数。不是 a.b.c.d 这种写法（如缩写的 10.1），或某段超过 255，返回 nil
    static func ipv4(_ s: String) -> [Int]? {
        guard s.range(of: #"^\d{1,3}(\.\d{1,3}){3}$"#, options: .regularExpression) != nil else { return nil }
        let parts = s.split(separator: ".").compactMap { Int($0) }
        return parts.count == 4 && parts.allSatisfy({ $0 <= 255 }) ? parts : nil
    }

    static func isPrivateIPv4(_ p: [Int]) -> Bool {
        guard p.count == 4 else { return false }
        return p[0] == 10 || (p[0] == 172 && (16...31).contains(p[1])) || (p[0] == 192 && p[1] == 168)
            || (p[0] == 169 && p[1] == 254)
    }

    /// 试的先后：上次连上的那个排最前，其余照原样
    static func orderedHosts(_ hosts: [String], preferred: String?) -> [String] {
        guard let p = preferred, hosts.contains(p) else { return hosts }
        return [p] + hosts.filter { $0 != p }
    }

    /// 拼请求地址。地址合不合规由调用方（ServerClient 的 hostCheck）先查
    static func url(host: String, port: Int, path: String) -> URL? {
        guard !host.isEmpty, !host.contains("/"), !host.contains("@"), path.hasPrefix("/api/v1/") else { return nil }
        return URL(string: "https://\(host):\(port)\(path)")
    }

    // MARK: 响应

    /// 出错的响应 → 错误。响应体是 {"error": {"code", "message"}}；解不开的只看状态码
    static func parseError(status: Int, body: Data) -> ServerAPIError {
        let err = (try? JSONSerialization.jsonObject(with: body) as? [String: Any])?["error"] as? [String: Any]
        let code = err?["code"] as? String ?? ""
        let message = err?["message"] as? String ?? ""
        if status == 409, code == "client_too_old" {
            return .clientTooOld(message.isEmpty ? "手机 App 版本过低，请更新" : message)
        }
        if status == 401 { return .unauthorized }
        return .server(status: status, code: code, message: message)
    }

    /// GET /api/v1/info 的返回
    static func parseInfo(_ data: Data) throws -> ServerInfo {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let format = obj["format_version"] as? Int, let minClient = obj["min_client_version"] as? Int
        else { throw ServerAPIError.badResponse }
        return ServerInfo(server: obj["server"] as? String ?? "", serverVersion: obj["server_version"] as? String ?? "",
                          formatVersion: format, minClientVersion: minClient)
    }

    /// 看了 info 以后：服务端要求的最低客户端版本比手机高，就是手机太旧
    static func tooOld(_ info: ServerInfo) -> Bool { info.minClientVersion > clientFormatVersion }
}

/// 连接信息：令牌和指纹存钥匙串，地址和端口存 UserDefaults（ServerLink.swift）
struct ServerLinkInfo: Equatable {
    var token: String
    var fingerprint: String
    var port: Int
    var hosts: [String]
    var formatVersion: Int = 0
}

/// send 的返回：状态码、响应体、响应头（键一律小写）
struct ServerResponse {
    let status: Int
    let body: Data
    let headers: [String: String]
}

struct ServerInfo: Equatable {
    let server: String
    let serverVersion: String
    let formatVersion: Int
    let minClientVersion: Int
}

enum ServerAPIError: Error, Equatable {
    /// 所有候选地址都没连上（不在家里的 Wi-Fi，或电脑没开、Spark 没开、设备入口没开）
    case unreachable
    /// 连上了，但证书指纹跟存下的不一样
    case certMismatch
    /// 409 client_too_old：服务端给的那句话，原样显示
    case clientTooOld(String)
    /// 401：令牌不对（电脑换过令牌）
    case unauthorized
    case server(status: Int, code: String, message: String)
    case badResponse
    case badLink(String)

    /// 给人看的一句话。不含令牌
    var message: String {
        switch self {
        case .unreachable: return "连不上电脑：不在家里的 Wi-Fi 下，或者电脑、Spark 没开"
        case .certMismatch: return "电脑的证书跟配对时的不一样，已拒绝连接。用数据线重新同步一次再试"
        case .clientTooOld(let m): return m
        case .unauthorized: return "电脑不认这个令牌了。用数据线重新同步一次再试"
        case .server(let status, _, let m): return m.isEmpty ? "电脑返回 \(status)" : "电脑返回 \(status)：\(m)"
        case .badResponse: return "电脑返回的内容看不懂"
        case .badLink(let why): return "数据线带来的连接信息不对：\(why)"
        }
    }
}

extension ServerAPIError: LocalizedError {
    var errorDescription: String? { message }
}

/// 一次请求用的会话代理：只认指纹对得上的服务端证书；不跟随重定向。
final class ServerPinning: NSObject, URLSessionTaskDelegate {
    private let expected: String
    private let lock = NSLock()
    private var _mismatch = false
    /// 这次连接是不是因为证书对不上被断开的
    var mismatch: Bool { lock.lock(); defer { lock.unlock() }; return _mismatch }

    init(fingerprint: String) { expected = fingerprint }

    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        handle(challenge, completionHandler)
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        handle(challenge, completionHandler)
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }

    private func handle(_ challenge: URLAuthenticationChallenge,
                        _ done: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        // 只接服务端证书这一种；别的（要客户端证书、要密码）一律不给
        guard challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust,
              let trust = challenge.protectionSpace.serverTrust else {
            done(.cancelAuthenticationChallenge, nil)
            return
        }
        // 只看叶子证书（服务端自签，链上只有它）的 DER。不调 SecTrustEvaluate：不走系统信任链
        guard let chain = SecTrustCopyCertificateChain(trust) as? [SecCertificate], let leaf = chain.first,
              ServerLinkCore.fingerprintMatches(der: SecCertificateCopyData(leaf) as Data, expected: expected) else {
            lock.lock(); _mismatch = true; lock.unlock()
            done(.cancelAuthenticationChallenge, nil)
            return
        }
        done(.useCredential, URLCredential(trust: trust))
    }
}

/// 设备入口的客户端。一个实例对应一份配对信息；lastHost 是这次连上的地址，调用方存起来下次排最前。
final class ServerClient {
    let hosts: [String]
    let port: Int
    private let token: String
    private let fingerprint: String
    private let hostCheck: (String) -> Bool
    private(set) var lastHost: String?

    /// hostCheck 只给测试用（对照测试连 127.0.0.1 上的设备入口）；App 里一律用默认的 validHost
    init(_ link: ServerLinkInfo, preferred: String? = nil, hostCheck: @escaping (String) -> Bool = ServerLinkCore.validHost) {
        self.hostCheck = hostCheck
        hosts = ServerLinkCore.orderedHosts(link.hosts, preferred: preferred)
        port = link.port
        token = link.token
        fingerprint = link.fingerprint
    }

    /// GET 一个接口，返回 2xx 的响应体。候选地址依次试，连上一个（收到任何 HTTP 响应）就不再试别的。
    func get(_ path: String) async throws -> Data {
        try NetGate.check()      // 样例库模式不联网（Shared/Fixture.swift；单独编译测试时由测试给一个空的）
        var sawMismatch = false
        for host in hosts {
            guard hostCheck(host), let url = ServerLinkCore.url(host: host, port: port, path: path) else { continue }
            var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData,
                                 timeoutInterval: ServerLinkCore.connectTimeout)
            req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
            req.setValue(String(ServerLinkCore.clientFormatVersion), forHTTPHeaderField: ServerLinkCore.clientVersionHeader)
            req.setValue("application/json", forHTTPHeaderField: "Accept")
            let pin = ServerPinning(fingerprint: fingerprint)
            let session = URLSession(configuration: Self.configuration, delegate: pin, delegateQueue: nil)
            defer { session.invalidateAndCancel() }
            let data: Data, resp: URLResponse
            do {
                (data, resp) = try await session.data(for: req)
            } catch {
                if pin.mismatch { sawMismatch = true }
                continue     // 连不上、超时、证书不对：换下一个地址
            }
            guard let http = resp as? HTTPURLResponse else { continue }
            lastHost = host
            guard (200..<300).contains(http.statusCode) else {
                throw ServerLinkCore.parseError(status: http.statusCode, body: data)
            }
            return data
        }
        throw sawMismatch ? ServerAPIError.certMismatch : ServerAPIError.unreachable
    }

    /// GET /api/v1/health：活着返回 true
    func health() async throws -> Bool {
        let data = try await get("/api/v1/health")
        return (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["ok"] as? Bool == true
    }

    func info() async throws -> ServerInfo {
        try ServerLinkCore.parseInfo(try await get("/api/v1/info"))
    }

    /// 发一个请求（E2 同步用：读写都行），返回任何 HTTP 状态的响应，不按状态码抛错（调用方自己分类）。
    /// 先试这次连上过的地址（lastHost），再试别的。没有一个地址回了 HTTP 响应：证书不对抛 certMismatch，别的抛 unreachable。
    /// 写请求换地址重发是安全的：同一个 Idempotency-Key，服务端只执行一次。
    /// idle：两次收到数据之间最多等多久（服务端可能要等笔记库同步锁，最多 10 秒）；total：整个请求最多多久（传 50MB 的 PDF）。
    /// 请求体给 body（内存里）或 bodyFile（文件，流式上传）。query 是拼好、编好码的查询串（不带 ?）
    func send(_ method: String, _ path: String, query: String = "", headers: [String: String] = [:], body: Data? = nil,
              bodyFile: URL? = nil, idle: TimeInterval = 30, total: TimeInterval = 120) async throws -> ServerResponse {
        try NetGate.check()      // 样例库模式不联网
        var sawMismatch = false
        let order = lastHost.map { h in [h] + hosts.filter { $0 != h } } ?? hosts
        for host in order {
            guard hostCheck(host),
                  let url = ServerLinkCore.url(host: host, port: port, path: query.isEmpty ? path : "\(path)?\(query)") else { continue }
            var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: idle)
            req.httpMethod = method
            req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
            req.setValue(String(ServerLinkCore.clientFormatVersion), forHTTPHeaderField: ServerLinkCore.clientVersionHeader)
            for (k, v) in headers { req.setValue(v, forHTTPHeaderField: k) }
            let pin = ServerPinning(fingerprint: fingerprint)
            let session = URLSession(configuration: Self.configuration(idle: idle, total: total), delegate: pin, delegateQueue: nil)
            defer { session.invalidateAndCancel() }
            let data: Data, resp: URLResponse
            do {
                if let bodyFile {
                    (data, resp) = try await session.upload(for: req, fromFile: bodyFile)
                } else if let body {
                    (data, resp) = try await session.upload(for: req, from: body)
                } else {
                    (data, resp) = try await session.data(for: req)
                }
            } catch {
                if pin.mismatch { sawMismatch = true }
                continue     // 连不上、超时、证书不对：换下一个地址
            }
            guard let http = resp as? HTTPURLResponse else { continue }
            lastHost = host
            var lower: [String: String] = [:]
            for (k, v) in http.allHeaderFields { if let k = k as? String, let v = v as? String { lower[k.lowercased()] = v } }
            return ServerResponse(status: http.statusCode, body: data, headers: lower)
        }
        throw sawMismatch ? ServerAPIError.certMismatch : ServerAPIError.unreachable
    }

    private static var configuration: URLSessionConfiguration {
        configuration(idle: ServerLinkCore.connectTimeout, total: ServerLinkCore.requestTimeout)
    }

    private static func configuration(idle: TimeInterval, total: TimeInterval) -> URLSessionConfiguration {
        let cfg = URLSessionConfiguration.ephemeral     // 不落盘：没有缓存、Cookie、凭据存储
        cfg.timeoutIntervalForRequest = idle
        cfg.timeoutIntervalForResource = total
        cfg.waitsForConnectivity = false
        cfg.urlCache = nil
        cfg.httpCookieStorage = nil
        cfg.urlCredentialStorage = nil
        cfg.httpShouldSetCookies = false
        cfg.requestCachePolicy = .reloadIgnoringLocalCacheData
        return cfg
    }
}
