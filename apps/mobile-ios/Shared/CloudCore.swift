import CryptoKit
import Foundation
import ImageIO

/// Spark Cloud（公共这一侧）的纯逻辑：地址规范化、请求拼装、错误文案、返回体解析、路径检查。
/// 只依赖 Foundation 和 CryptoKit：tests/test_cloud_client_ios.py 用 swiftc 单独编出来，拿真实服务端的返回体对照。
/// 这个文件不发请求、不碰钥匙串、不碰 UserDefaults；联网在 CloudClient.swift。

// MARK: 服务器地址

/// 规范化后的服务器地址。普通域名一律 https；只有回环地址（127.0.0.1、::1、localhost）用 http，且可以带端口（给本机测试用）
struct CloudEndpoint: Equatable {
    let host: String
    let port: Int?
    var isLoopback: Bool { CloudAddress.loopbackHosts.contains(host) }
    /// 存进 UserDefaults、当钥匙串 account 和缓存文件夹名的写法
    var id: String { (host.contains(":") ? "[\(host)]" : host) + (port.map { ":\($0)" } ?? "") }
    var scheme: String { isLoopback ? "http" : "https" }
    var base: URL? {
        var c = URLComponents()
        c.scheme = scheme
        c.host = host.contains(":") ? "[\(host)]" : host
        c.port = port
        return c.url
    }
}

enum CloudAddress {
    static let loopbackHosts: Set<String> = ["127.0.0.1", "::1", "localhost"]


    enum Problem: Error, Equatable {
        case empty, notHTTPS, hasPath, hasPort, isIP, badChars
        var message: String {
            switch self {
            case .empty: return "还没填服务器地址"
            case .notHTTPS: return "只支持 https 开头的地址"
            case .hasPath: return "只填域名，后面不要带路径"
            case .hasPort: return "只填域名，不要带端口"
            case .isIP: return "请填域名，不要填 IP 地址"
            case .badChars: return "地址里有不能用的字符，只填域名，例如 cloud.example.com"
            }
        }
    }

    /// 只填域名。去掉首尾空白、https://、末尾斜杠和末尾的点，转小写。
    /// 不收：端口、路径、查询、账号密码、非回环的 IP、中文等非 ASCII 字符。回环地址收 http 开头和端口（测试用）
    static func normalize(_ raw: String) -> Result<CloudEndpoint, Problem> {
        var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if s.isEmpty { return .failure(.empty) }
        var sawHTTP = false
        if let r = s.range(of: "://") {
            // 只认 https；http 只给回环地址（下面再查）。别的协议一律不收
            switch s[s.startIndex..<r.lowerBound].lowercased() {
            case "https": break
            case "http": sawHTTP = true
            default: return .failure(.notHTTPS)
            }
            s = String(s[r.upperBound...])
        }
        while s.hasSuffix("/") { s.removeLast() }
        if s.isEmpty { return .failure(.empty) }
        // 空白、控制字符、非 ASCII、反斜杠、账号密码、查询、片段：一律不收
        for u in s.unicodeScalars {
            if u.value <= 0x20 || u.value >= 0x7f { return .failure(.badChars) }
        }
        if s.contains("\\") || s.contains("@") || s.contains("?") || s.contains("#") || s.contains("%") { return .failure(.badChars) }
        if s.contains("/") { return .failure(.hasPath) }
        s = s.lowercased()
        // 方括号写法的 IPv6：只收 [::1]，可带端口
        var host = s
        var port: Int?
        if s.hasPrefix("[") {
            guard let close = s.firstIndex(of: "]") else { return .failure(.badChars) }
            host = String(s[s.index(after: s.startIndex)..<close])
            let rest = String(s[s.index(after: close)...])
            if !rest.isEmpty {
                guard rest.hasPrefix(":"), let p = parsePort(String(rest.dropFirst())) else { return .failure(.badChars) }
                port = p
            }
            guard host == "::1" else { return .failure(loopbackHosts.contains(host) ? .badChars : .isIP) }
        } else if s.contains(":") {
            let parts = s.split(separator: ":", omittingEmptySubsequences: false)
            guard parts.count == 2 else { return .failure(.badChars) }   // 没带方括号的 IPv6 等
            host = String(parts[0])
            guard let p = parsePort(String(parts[1])) else { return .failure(.hasPort) }
            port = p
        }
        if host.hasSuffix(".") { host.removeLast() }
        if host.isEmpty { return .failure(.badChars) }
        if loopbackHosts.contains(host) { return .success(CloudEndpoint(host: host, port: port)) }
        if sawHTTP { return .failure(.notHTTPS) }
        if port != nil { return .failure(.hasPort) }
        if looksLikeIP(host) { return .failure(.isIP) }
        guard validDomain(host) else { return .failure(.badChars) }
        return .success(CloudEndpoint(host: host, port: nil))
    }

    private static func parsePort(_ s: String) -> Int? {
        guard !s.isEmpty, s.count <= 5, s.allSatisfy({ $0.isASCII && $0.isNumber }), let p = Int(s), (1...65535).contains(p) else { return nil }
        return p
    }

    /// 按 IP 拒绝：每一段都像数字（十进制、0x 十六进制、0 开头的八进制），或者最后一段含 0x。
    /// 覆盖 8.8.8.8、1.2.3、2130706433、0x7f.1、0177.0.0.1 这些写法（系统解析器会把它们当成 IP）
    private static func looksLikeIP(_ h: String) -> Bool {
        let labels = h.split(separator: ".", omittingEmptySubsequences: false)
        func numeric(_ l: Substring) -> Bool {
            if l.isEmpty { return false }
            if l.hasPrefix("0x") { return l.dropFirst(2).allSatisfy { $0.isASCII && $0.isHexDigit } }
            return l.allSatisfy { $0.isASCII && $0.isNumber }
        }
        if let last = labels.last, last.contains("0x") { return true }
        return labels.allSatisfy(numeric)
    }

    /// 至少两段；每段 1–63 个字母、数字、连字符，不以连字符开头或结尾；最后一段不能全是数字；全长不超过 253
    private static func validDomain(_ h: String) -> Bool {
        guard h.count <= 253 else { return false }
        let labels = h.split(separator: ".", omittingEmptySubsequences: false)
        guard labels.count >= 2 else { return false }
        for l in labels {
            guard (1...63).contains(l.count), !l.hasPrefix("-"), !l.hasSuffix("-"),
                  l.allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "-") }) else { return false }
        }
        return !(labels.last!.allSatisfy { $0.isNumber })
    }
}

// MARK: 密码长度

enum CloudPassword {
    static let minLength = 10
    static let maxLength = 1024
    /// 照服务端的算法：先做 NFC，再数 Unicode 码点（不是 String.count，也不是 UTF-16 长度）
    static func length(_ pw: String) -> Int { pw.precomposedStringWithCanonicalMapping.unicodeScalars.count }
    /// 注册时本地先查；nil 是通过
    static func problem(_ pw: String) -> String? {
        let n = length(pw)
        if n < minLength { return "密码太短，至少要 \(minLength) 个字符" }
        if n > maxLength { return "密码太长，最多 \(maxLength) 个字符" }
        return nil
    }
}

// MARK: 路径

enum CloudPath {
    static let imageExtensions: Set<String> = ["png", "jpg", "jpeg", "gif", "webp"]
    static let maxLength = 1024

    /// 网址里放值时的编码：只留 RFC 3986 的非保留字符，其余（含 / + & = 空格 中文）一律百分号编码
    static func encode(_ s: String) -> String {
        var out = ""
        for b in s.utf8 {
            if (b >= 0x30 && b <= 0x39) || (b >= 0x41 && b <= 0x5a) || (b >= 0x61 && b <= 0x7a) || b == 0x2d || b == 0x2e || b == 0x5f || b == 0x7e {
                out.append(Character(UnicodeScalar(b)))
            } else {
                out += String(format: "%%%02X", b)
            }
        }
        return out
    }

    /// 发给 /public/file 的路径：客户端先自己拦一遍服务端会拒的写法（空、过长、绝对、~、盘符、反斜杠、控制字符、空段、点开头的段）
    static func valid(_ p: String) -> Bool {
        guard !p.isEmpty, p.count <= maxLength, !p.hasPrefix("/"), !p.hasPrefix("~"), !p.contains("\\") else { return false }
        for u in p.unicodeScalars where u.value < 0x20 || u.value == 0x7f { return false }
        let segs = p.split(separator: "/", omittingEmptySubsequences: false)
        for s in segs {
            if s.isEmpty || s.hasPrefix(".") { return false }
        }
        // 盘符（C:）：第一段第二个字符是冒号
        if let first = segs.first, first.count >= 2, first[first.index(after: first.startIndex)] == ":" { return false }
        return true
    }

    /// 文章里的相对图片地址换成公共库里的路径。拒绝：有协议、// 开头、绝对路径、带 ? 或 #、
    /// 解码后出现 ..、点开头的段、空段、反斜杠、控制字符；扩展名不在图片白名单里。
    /// 百分号编码只解一次，解完再查（%2e%2e、..%2f 解完就露出来被拒）
    static func imagePath(article: String, src: String) -> String? {
        guard valid(article), !src.isEmpty, !src.hasPrefix("/"), !src.contains("://"), !src.contains("?"), !src.contains("#"),
              !src.contains(":") else { return nil }
        guard let decoded = src.removingPercentEncoding else { return nil }
        guard !decoded.hasPrefix("/"), !decoded.contains(":"), !decoded.contains("\\"), !decoded.contains("?"), !decoded.contains("#") else { return nil }
        for u in decoded.unicodeScalars where u.value < 0x20 || u.value == 0x7f { return nil }
        let segs = decoded.split(separator: "/", omittingEmptySubsequences: false)
        for s in segs where s.isEmpty || s.hasPrefix(".") { return nil }
        let dir = article.split(separator: "/", omittingEmptySubsequences: false).dropLast().joined(separator: "/")
        let joined = (dir.isEmpty ? "" : dir + "/") + segs.joined(separator: "/")
        guard valid(joined) else { return nil }
        let ext = (joined as NSString).pathExtension.lowercased()
        guard imageExtensions.contains(ext) else { return nil }
        return joined
    }

    /// 缓存文件名：路径的 SHA-256。不把服务端给的路径直接当文件名
    static func cacheName(_ path: String) -> String {
        SHA256.hash(data: Data(path.utf8)).map { String(format: "%02x", $0) }.joined()
    }
}

// MARK: 请求

/// 拼好的请求（还没发）。不含 URLRequest：发请求只在 CloudClient.swift，过 NetGate
struct CloudRequestSpec: Equatable {
    var url: URL
    var method: String
    var headers: [String: String]
    var body: Data?
    /// 整个请求（含上传）最多等多久；nil 用 CloudRequest.timeout。只给推荐剪藏的建草稿、传图、发布放宽
    var timeout: TimeInterval? = nil
}

enum CloudRequest {
    static let apiPrefix = "/api/v1"
    static let timeout: TimeInterval = 30

    enum BuildError: Error, Equatable { case badBase, forbiddenQuery, badName }
    /// 推荐剪藏：建草稿、传图、发布放宽的等待时间（一张图最多 20 MB，手机上传慢）
    static let uploadTimeout: TimeInterval = 300

    /// path 是 /api/v1 之后的部分（如 "/latest"）。query 的值会做百分号编码；叫 token 或 access_token 的参数一律拒绝。
    /// 令牌只放 Authorization 头
    static func make(_ ep: CloudEndpoint, method: String, path: String, query: [(String, String)] = [], token: String? = nil,
                     json: [String: Any]? = nil, accept: String = "application/json") throws -> CloudRequestSpec {
        guard let base = ep.base else { throw BuildError.badBase }
        var qs = ""
        for (k, v) in query {
            if ["token", "access_token"].contains(k.lowercased()) { throw BuildError.forbiddenQuery }
            qs += (qs.isEmpty ? "?" : "&") + CloudPath.encode(k) + "=" + CloudPath.encode(v)
        }
        guard let url = URL(string: base.absoluteString + apiPrefix + path + qs) else { throw BuildError.badBase }
        var h = ["Accept": accept, "User-Agent": "Spark/1.0"]
        if let token { h["Authorization"] = "Bearer " + token }
        var body: Data?
        if let json {
            body = try JSONSerialization.data(withJSONObject: json, options: [.sortedKeys])
            h["Content-Type"] = "application/json"
        }
        return CloudRequestSpec(url: url, method: method, headers: h, body: body)
    }

    /// 设备名：只传设备型号名，不传别的
    static func deviceName(_ name: String) -> String { String(name.prefix(64)) }

    static func publicFile(_ ep: CloudEndpoint, path: String, token: String, image: Bool = false) throws -> CloudRequestSpec {
        try make(ep, method: "GET", path: "/public/file", query: [("path", path)], token: token, accept: image ? "image/*" : "text/markdown, */*")
    }

    static func latest(_ ep: CloudEndpoint, token: String, before: String?, limit: Int = 50) throws -> CloudRequestSpec {
        var q = [("limit", String(limit))]
        if let before { q.append(("before", before)) }
        return try make(ep, method: "GET", path: "/latest", query: q, token: token)
    }

    static func square(_ ep: CloudEndpoint, token: String, cursor: String?) throws -> CloudRequestSpec {
        try make(ep, method: "GET", path: "/square", query: cursor.map { [("cursor", $0)] } ?? [], token: token)
    }

    static func recommendations(_ ep: CloudEndpoint, path: String, token: String) throws -> CloudRequestSpec {
        try make(ep, method: "GET", path: "/recommendations", query: [("path", path)], token: token)
    }

    static func recommend(_ ep: CloudEndpoint, path: String, note: String, token: String) throws -> CloudRequestSpec {
        try make(ep, method: "POST", path: "/recommend", token: token, json: ["path": path, "note": note])
    }

    static func unrecommend(_ ep: CloudEndpoint, path: String, token: String) throws -> CloudRequestSpec {
        try make(ep, method: "DELETE", path: "/recommend", query: [("path", path)], token: token)
    }

    static func setNickname(_ ep: CloudEndpoint, nickname: String, token: String) throws -> CloudRequestSpec {
        try make(ep, method: "PUT", path: "/account/nickname", token: token, json: ["nickname": nickname])
    }

    // MARK: 推荐剪藏（POST /square/clips → PUT 图 → publish）

    /// 草稿 id：同服务端 ^[0-9a-f]{6,64}$
    static func validDraftID(_ id: String) -> Bool {
        (6...64).contains(id.utf8.count) && id.utf8.allSatisfy { ($0 >= 0x30 && $0 <= 0x39) || ($0 >= 0x61 && $0 <= 0x66) }
    }

    /// 图片名：同服务端 ^[0-9a-f]{16}\.(jpg|png|gif|webp)$
    static func validImageName(_ name: String) -> Bool {
        let parts = name.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 2, ["jpg", "png", "gif", "webp"].contains(String(parts[1])) else { return false }
        return validDraftID(String(parts[0])) && parts[0].utf8.count == 16
    }

    static func createClip(_ ep: CloudEndpoint, markdown: String, note: String, images: [(name: String, sha256: String, size: Int)],
                           token: String) throws -> CloudRequestSpec {
        var spec = try make(ep, method: "POST", path: "/square/clips", token: token, json: [
            "markdown": markdown, "note": note,
            "images": images.map { ["name": $0.name, "sha256": $0.sha256, "size": $0.size] as [String: Any] },
        ])
        spec.timeout = uploadTimeout
        return spec
    }

    /// 传一张图：请求体是图片原始字节
    static func putClipImage(_ ep: CloudEndpoint, id: String, name: String, data: Data, contentType: String, token: String) throws -> CloudRequestSpec {
        guard validDraftID(id), validImageName(name) else { throw BuildError.badName }
        var spec = try make(ep, method: "PUT", path: "/square/clips/" + id + "/images/" + name, token: token)
        spec.body = data
        spec.headers["Content-Type"] = contentType
        spec.timeout = uploadTimeout
        return spec
    }

    static func publishClip(_ ep: CloudEndpoint, id: String, token: String) throws -> CloudRequestSpec {
        guard validDraftID(id) else { throw BuildError.badName }
        var spec = try make(ep, method: "POST", path: "/square/clips/" + id + "/publish", token: token)
        spec.timeout = uploadTimeout
        return spec
    }

    static func follow(_ ep: CloudEndpoint, id: String, on: Bool, token: String) throws -> CloudRequestSpec {
        // id 整段是 . 或 .. 时，把点也编成 %2E：不让网址里出现 /follows/.. 这样的路径段
        let enc = id.allSatisfy({ $0 == "." }) && (id == "." || id == "..") ? id.replacingOccurrences(of: ".", with: "%2E") : CloudPath.encode(id)
        return try make(ep, method: on ? "PUT" : "DELETE", path: "/follows/" + enc, token: token)
    }
}

// MARK: 错误

enum CloudError: Error, Equatable {
    case unauthorized
    case api(status: Int, code: String, message: String, retryAfter: Int?)
    case network
    case tls
    case redirect
    case badResponse
    case offlineFixture

    var isUnauthorized: Bool { self == .unauthorized }

    /// 给人看的中文。不含令牌、密码、网址
    var text: String {
        switch self {
        case .unauthorized: return "登录过期了，请重新登录"
        case .api(let status, let code, let message, let retry): return CloudText.message(status: status, code: code, message: message, retryAfter: retry)
        case .network: return "连不上服务器，请检查网络和服务器地址"
        case .tls: return "服务器的证书不对，已拒绝连接"
        case .redirect: return "服务器要求跳转到别处，已拒绝连接"
        case .badResponse: return "服务器返回的内容看不懂"
        case .offlineFixture: return "样例库模式不联网"
        }
    }
}

enum CloudText {
    /// 错误码 → 中文（docs/cloud-api.md「错误」表里第一版会遇到的）
    static let byCode: [String: String] = [
        "login_failed": "邮箱或密码不对",
        "invite_invalid": "邀请码无效",
        "weak_password": "密码不合要求，至少要 10 个字符",
        "bad_email": "邮箱格式不对",
        "unauthorized": "登录过期了，请重新登录",
        "busy": "服务器正忙，过一会儿再试",
        "public_unavailable": "服务器还没准备好内容，过一会儿再试",
        "subscriptions_unavailable": "服务器还没准备好内容，过一会儿再试",
        "not_found": "没找到这个内容，可能已经下架",
        "bad_path": "文章的路径不对",
        "bad_cursor": "翻页出错了，下拉刷新再试",
        "bad_request": "请求不对，请检查填的内容",
        "bad_host": "服务器地址不对，请检查设置里的域名",
        "token_in_url": "客户端出错了，请更新 App",
        "method_not_allowed": "客户端出错了，请更新 App",
        "payload_too_large": "请求太大，服务器没收",
        "internal_error": "服务器出错了，过一会儿再试",
        "code_invalid": "验证码无效",
        "wrong_password": "旧密码不对",
        "reset_unavailable": "现在不能自助找回密码，请联系管理员",
        "private_unavailable": "服务器还没准备好，过一会儿再试",
        // v0.3：昵称、推荐（文字跟服务端的 message 一致）
        "bad_nickname": "昵称要 2 到 20 个字，只能用文字、数字、空格和 _ - . ·",
        "nickname_taken": "这个昵称已经有人用了",
        "nickname_required": "推荐之前要先设昵称",
        "bad_note": "附言最多 140 个字，只能一行",
        "recommend_hidden": "这一条已被管理员下架，不能推荐",
        "too_many_recommendations": "推荐的条目太多了，先撤回一些旧的",
        // v0.3：推荐剪藏（文字跟服务端的 message 一致）
        "has_notes": "先去掉划线和批注再推荐",
        "no_source": "这篇没有原链接，不能推荐",
        "type_mismatch": "文件内容跟扩展名对不上",
        "sha_mismatch": "图片跟第一步报的 sha256 不一样",
        "images_missing": "图片还没传完",
        "too_many_drafts": "没发布的草稿最多 3 个，先发布或等它过期",
        "too_large": "这篇或它的图片太大了，服务器没收",
        // v0.4：「我的」上传、回收区（文字跟服务端的 message 一致）
        "bad_type": "只收 .md、png、jpg、jpeg、gif、webp、pdf",
        "not_markdown": "这个服务器只收 .md 文件",
        "exists": "原位置已经有同名文件，没有覆盖",
        "not_restorable": "找不到原位置，只能彻底删除",
        "too_deep": "文件夹层数太多，Spark 下最多 12 层",
        "name_too_long": "名字太长，每一段最多 200 字节",
        "length_required": "客户端出错了，请更新 App",
        "name_conflict": "已经有一个只差大小写的同名文件",
        "path_conflict": "路径上有一段不是文件夹",
        "precondition_failed": "这个文件夹里已经有同名文件，没有覆盖",
        "precondition_required": "客户端出错了，请更新 App",
        "bad_precondition": "客户端出错了，请更新 App",
        "quota_exceeded": "云端空间满了。先清一下回收区或删掉不用的文件",
        "too_many_entries": "云端的文件太多了，先删掉一些",
        // v0.7：公共文章上的划线、批注、读后感（文字跟服务端的 message 一致）。nickname_required 沿用上面那条：
        // 公开笔记时的那句「公开之前要先设昵称」由 CloudNotesAPI 换上（CloudNoteRules.nicknameText）
        "quote_not_found": "在文章里找不到你选的这段",
        "ambiguous_quote": "这句在文章里出现多次，请多选几个字",
        "quote_too_short": "选的字太少了",
        "quote_too_long": "一次最多选 500 个字",
        "highlight_stays_private": "划线不能公开，它只会以人数出现",
        "reflection_exists": "这篇已经有你的读后感了，请直接修改",
        "too_many_notes": "划线、批注太多了，先删一些",
        "document_too_large": "这篇文章太大，不能划线",
        "bad_text_encoding": "这篇文章不是 UTF-8 文本",
    ]

    static func message(status: Int, code: String, message: String, retryAfter: Int?) -> String {
        if code == "too_many_drafts", let t = byCode[code] { return t }       // 429 但不是试得太频繁
        if code == "rate_limited" || status == 429 {
            if let s = retryAfter, s > 0 { return "试得太频繁了，请 \(s) 秒后再试" }
            return "试得太频繁了，请稍后再试"
        }
        // 空间满了：服务端的消息带已用和上限（不带路径），照原样显示
        if code == "quota_exceeded", !message.isEmpty, message.count <= 200 { return message }
        // 批注、读后感太长：服务端的消息写明是哪一种、上限多少（「批注最多 2000 个字」），照原样显示
        if code == "text_too_long", !message.isEmpty, message.count <= 100 { return message }
        if code == "text_too_long" { return "文字太长了" }
        if let t = byCode[code] { return t }
        if status >= 500 { return "服务器出错了，过一会儿再试" }
        return "服务器没接受这个请求（\(status)）"
    }

    /// 从错误响应取 error.code 和 message。取不到 code 时是空串
    static func parseError(status: Int, body: Data, retryAfter: String?) -> CloudError {
        let obj = (try? JSONSerialization.jsonObject(with: body)) as? [String: Any]
        let err = obj?["error"] as? [String: Any]
        let code = err?["code"] as? String ?? ""
        let msg = err?["message"] as? String ?? ""
        if status == 401 && (code == "unauthorized" || code.isEmpty) { return .unauthorized }
        let retry = retryAfter.flatMap { Int($0.trimmingCharacters(in: .whitespaces)) }
        return .api(status: status, code: code, message: msg, retryAfter: retry)
    }
}

// MARK: 返回体

struct CloudAuth: Equatable {
    let token: String
    let expiresAt: Date
    let email: String
    var nickname: CloudNickname = .unknown
}

/// 账号的昵称。账号对象里没有 nickname 这个键（不是 null）：服务器还没有昵称功能（v0.2 及以前）
enum CloudNickname: Equatable {
    case unknown        // 还没问过服务器
    case unsupported
    case unset
    case named(String)

    var name: String? { if case .named(let n) = self { return n }; return nil }

    static func of(account: [String: Any]) -> CloudNickname {
        guard account.keys.contains("nickname") else { return .unsupported }
        if let n = account["nickname"] as? String, !n.isEmpty { return .named(n) }
        return .unset
    }
}

/// 昵称、附言的本地检查：只查长度和换行（按 NFC 码位数，同服务端）。字符规则由服务端定
enum CloudLimits {
    static let nicknameMin = 2, nicknameMax = 20, noteMax = 140

    static func length(_ s: String) -> Int { s.precomposedStringWithCanonicalMapping.unicodeScalars.count }
    /// 昵称只去首尾空格：服务端先拒换行再去空白
    static func trimmed(_ s: String) -> String { s.trimmingCharacters(in: .whitespaces) }
    /// 附言：服务端 strip() 连首尾换行一起去（粘贴来的一段常带结尾换行）
    static func trimmedNote(_ s: String) -> String { s.trimmingCharacters(in: .whitespacesAndNewlines) }

    static func nicknameProblem(_ raw: String) -> String? {
        let t = trimmed(raw)
        if t.contains(where: \.isNewline) { return "昵称只能一行" }
        let n = length(t)
        return n < nicknameMin || n > nicknameMax ? "昵称要 2 到 20 个字" : nil
    }

    static func noteProblem(_ raw: String) -> String? {
        let t = trimmedNote(raw)
        if t.contains(where: \.isNewline) { return "附言只能一行" }
        return length(t) > noteMax ? "附言最多 140 个字" : nil
    }
}

/// 一条推荐：昵称、附言、时刻。mine 只在 /recommendations 里有
struct CloudRecommender: Equatable {
    let nickname: String
    let note: String
    let at: Date
    var mine = false
}

/// 广场的一条（GET /square）
struct CloudSquareItem: Equatable, Identifiable {
    let path: String
    let kind: String
    let title: String
    let source: String
    let date: String
    let subName: String
    let recCount: Int
    let recommenders: [CloudRecommender]
    let lastAt: Date
    var id: String { path }

    /// 出处：订阅名；剪藏是原文网站的域名（去掉 www.）
    var origin: String {
        if !subName.isEmpty { return subName }
        guard let h = URL(string: source)?.host?.lowercased() else { return "" }
        return h.hasPrefix("www.") ? String(h.dropFirst(4)) : h
    }

    /// 列表第二行：出处 · 日期
    var metaLine: String { [origin, CloudParse.dayLabel(date)].filter { !$0.isEmpty }.joined(separator: " · ") }

    /// 列表第三行：「3 人推荐 · 张三：附言」（最近的那位；没附言只写昵称）
    var recLine: String {
        var s = "\(recCount) 人推荐"
        if let r = recommenders.first { s += " · " + r.nickname + (r.note.isEmpty ? "" : "：" + r.note) }
        return s
    }

    /// 交给阅读页（Mac 的 CloudModel.open 收 CloudLatestItem）
    var asLatest: CloudLatestItem {
        CloudLatestItem(subID: "", subName: origin, kind: kind, title: title, date: date, path: path, recCount: recCount)
    }
}

struct CloudSquarePage: Equatable {
    let items: [CloudSquareItem]
    let nextCursor: String?
}

struct CloudRecommendations: Equatable {
    let count: Int
    let items: [CloudRecommender]
}

struct CloudCatalogItem: Equatable, Identifiable {
    let id: String
    let name: String
    let kind: String
    let description: String
    var following: Bool
    let removed: Bool
}

struct CloudEpisodeFile: Hashable, Identifiable {
    enum Role: String, CaseIterable {
        case note, speech, transcript

        var label: String {
            switch self {
            case .note: "小结"
            case .speech: "整理稿"
            case .transcript: "文字记录"
            }
        }
    }

    let role: Role
    let path: String
    var id: Role { role }
}

struct CloudLatestItem: Equatable, Identifiable {
    let subID: String
    let subName: String
    let kind: String
    let title: String
    let date: String
    let path: String
    var recCount = 0
    var episodeFiles: [CloudEpisodeFile] = []
    var id: String { path }
}

struct CloudLatestPage: Equatable {
    let items: [CloudLatestItem]
    let nextBefore: String?
}

/// 推荐剪藏的草稿：existing 为真时这篇已在广场或公共库里，不用传图，直接发布
struct CloudClipDraft: Equatable {
    var id: String
    var path: String
    var need: [String]
    var existing: Bool
}

enum CloudParse {
    private static func object(_ data: Data) throws -> [String: Any] {
        guard let o = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { throw CloudError.badResponse }
        return o
    }

    /// /auth/register、/auth/login 的返回
    static func auth(_ data: Data) throws -> CloudAuth {
        let o = try object(data)
        guard let token = o["token"] as? String, !token.isEmpty, let exp = (o["expires_at"] as? NSNumber)?.doubleValue,
              let acct = o["account"] as? [String: Any], let email = acct["email"] as? String
        else { throw CloudError.badResponse }
        return CloudAuth(token: token, expiresAt: Date(timeIntervalSince1970: exp), email: email, nickname: CloudNickname.of(account: acct))
    }

    /// /auth/session 返回里账号的昵称
    static func accountNickname(_ data: Data) throws -> CloudNickname {
        guard let acct = try object(data)["account"] as? [String: Any] else { throw CloudError.badResponse }
        return CloudNickname.of(account: acct)
    }

    /// PUT /account/nickname 的返回
    static func nickname(_ data: Data) throws -> String {
        guard let n = try object(data)["nickname"] as? String, !n.isEmpty else { throw CloudError.badResponse }
        return n
    }

    private static func recommender(_ x: [String: Any]) throws -> CloudRecommender {
        guard let nick = x["nickname"] as? String else { throw CloudError.badResponse }
        return CloudRecommender(nickname: nick, note: x["note"] as? String ?? "",
                                at: Date(timeIntervalSince1970: (x["at"] as? NSNumber)?.doubleValue ?? 0), mine: x["mine"] as? Bool ?? false)
    }

    static func square(_ data: Data) throws -> CloudSquarePage {
        let o = try object(data)
        guard let list = o["items"] as? [[String: Any]] else { throw CloudError.badResponse }
        let items = try list.map { x -> CloudSquareItem in
            guard let path = x["path"] as? String, let title = x["title"] as? String else { throw CloudError.badResponse }
            let who = try (x["recommenders"] as? [[String: Any]] ?? []).map(recommender)
            return CloudSquareItem(path: path, kind: x["kind"] as? String ?? "", title: title, source: x["source"] as? String ?? "",
                                   date: x["date"] as? String ?? "", subName: x["sub_name"] as? String ?? "",
                                   recCount: (x["rec_count"] as? NSNumber)?.intValue ?? who.count, recommenders: who,
                                   lastAt: Date(timeIntervalSince1970: (x["last_at"] as? NSNumber)?.doubleValue ?? 0))
        }
        return CloudSquarePage(items: items, nextCursor: o["next_cursor"] as? String)
    }

    static func recommendations(_ data: Data) throws -> CloudRecommendations {
        let o = try object(data)
        guard let list = o["items"] as? [[String: Any]] else { throw CloudError.badResponse }
        let items = try list.map(recommender)
        return CloudRecommendations(count: (o["count"] as? NSNumber)?.intValue ?? items.count, items: items)
    }

    /// POST、DELETE /recommend 返回里的 count
    static func recommendCount(_ data: Data) throws -> Int {
        guard let n = (try object(data)["count"] as? NSNumber)?.intValue else { throw CloudError.badResponse }
        return n
    }

    /// POST /square/clips 的返回。id、need 里的名字先过客户端的检查（拼进网址）
    static func clipDraft(_ data: Data) throws -> CloudClipDraft {
        let o = try object(data)
        guard let id = o["id"] as? String, CloudRequest.validDraftID(id), let path = o["path"] as? String,
              let need = o["need"] as? [String], need.allSatisfy(CloudRequest.validImageName), let existing = o["existing"] as? Bool
        else { throw CloudError.badResponse }
        return CloudClipDraft(id: id, path: path, need: need, existing: existing)
    }

    /// POST /square/clips/<id>/publish 的返回
    static func clipPublished(_ data: Data) throws -> (path: String, recCount: Int) {
        let o = try object(data)
        guard let path = o["path"] as? String, let n = (o["rec_count"] as? NSNumber)?.intValue else { throw CloudError.badResponse }
        return (path, n)
    }

    /// /auth/session 的返回：邮箱和令牌到期时刻
    static func session(_ data: Data) throws -> (email: String, expiresAt: Date) {
        let o = try object(data)
        guard let acct = o["account"] as? [String: Any], let email = acct["email"] as? String,
              let exp = (o["expires_at"] as? NSNumber)?.doubleValue else { throw CloudError.badResponse }
        return (email, Date(timeIntervalSince1970: exp))
    }

    static func catalog(_ data: Data) throws -> [CloudCatalogItem] {
        let o = try object(data)
        guard let list = o["subscriptions"] as? [[String: Any]] else { throw CloudError.badResponse }
        return try list.map { s in
            guard let id = s["id"] as? String, let name = s["name"] as? String else { throw CloudError.badResponse }
            return CloudCatalogItem(id: id, name: name, kind: s["kind"] as? String ?? "", description: s["description"] as? String ?? "",
                                    following: s["following"] as? Bool ?? false, removed: s["removed"] as? Bool ?? false)
        }
    }

    static func latest(_ data: Data) throws -> CloudLatestPage {
        let o = try object(data)
        guard let list = o["items"] as? [[String: Any]] else { throw CloudError.badResponse }
        let items = try list.map { x -> CloudLatestItem in
            guard let path = x["path"] as? String, let title = x["title"] as? String else { throw CloudError.badResponse }
            let kind = x["kind"] as? String ?? ""
            let episodeFiles = kind == "episode" ? podcastFiles(x["episode_files"], primary: path) : []
            return CloudLatestItem(subID: x["sub_id"] as? String ?? "", subName: x["sub_name"] as? String ?? "", kind: kind,
                                   title: title, date: x["date"] as? String ?? "", path: path,
                                   recCount: (x["rec_count"] as? NSNumber)?.intValue ?? 0, episodeFiles: episodeFiles)
        }
        return CloudLatestPage(items: items, nextBefore: o["next_before"] as? String)
    }

    private static func podcastFiles(_ raw: Any?, primary: String) -> [CloudEpisodeFile] {
        guard let paths = raw as? [String: Any] else { return [] }
        var seen = Set<String>()
        let files = CloudEpisodeFile.Role.allCases.compactMap { role -> CloudEpisodeFile? in
            guard let path = paths[role.rawValue] as? String, CloudPath.valid(path), seen.insert(path).inserted else { return nil }
            return CloudEpisodeFile(role: role, path: path)
        }
        return files.count > 1 && seen.contains(primary) ? files : []
    }

    /// PUT/DELETE /follows/<id> 的返回里的 following
    static func following(_ data: Data) throws -> Bool {
        guard let f = try object(data)["following"] as? Bool else { throw CloudError.badResponse }
        return f
    }

    /// 「2026-12-01」→「12月1日」。空串、写法不对返回空串
    static func dayLabel(_ date: String) -> String {
        let p = date.split(separator: "-")
        guard p.count == 3, let m = Int(p[1]), let d = Int(p[2]) else { return "" }
        return "\(m)月\(d)日"
    }
}

// MARK: 竞态

enum CloudRace {
    /// 跑一次请求。请求回来（成功或任何错误）时，先看这次请求是不是还算数（地址、登录状态没变）：
    /// 不算数一律抛 CancellationError（调用处静默丢弃），算数才把结果或错误原样交出去。
    /// 为的是换服务器、退出登录以后，旧请求的超时、证书错误不会写进新服务器的界面状态
    @MainActor
    static func guarded<T>(isCurrent: @MainActor () -> Bool, _ op: () async throws -> T) async throws -> T {
        do {
            let r = try await op()
            guard isCurrent() else { throw CancellationError() }
            return r
        } catch is CancellationError {
            throw CancellationError()
        } catch {
            guard isCurrent() else { throw CancellationError() }
            throw error
        }
    }
}

// MARK: 图片

enum CloudImage {
    /// 像素上限：超过的直接不解（文件很小、宽高写得极大的图会解出 GB 级位图）
    static let maxPixels = 80_000_000

    static func allowed(width: Int, height: Int) -> Bool {
        width > 0 && height > 0 && width <= maxPixels / height
    }

    /// 按目标宽度（像素）缩小着解码（ImageIO 缩略图，同笔记库图片 ImageThumb.downsample 的做法），不把原图整张解成位图。
    /// 不是图片、像素超限返回 nil。比目标窄的不放大
    static func thumbnail(_ data: Data, width: Int) -> CGImage? {
        guard let src = CGImageSourceCreateWithData(data as CFData, [kCGImageSourceShouldCache: false] as CFDictionary),
              let props = CGImageSourceCopyPropertiesAtIndex(src, 0, nil) as? [CFString: Any],
              let w = props[kCGImagePropertyPixelWidth] as? Int, let h = props[kCGImagePropertyPixelHeight] as? Int,
              allowed(width: w, height: h) else { return nil }
        let longest = max(w, h)
        let maxPixel = w > width ? Int((Double(longest) * Double(width) / Double(w)).rounded(.up)) : longest
        let opts: [CFString: Any] = [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceShouldCacheImmediately: true,
            kCGImageSourceThumbnailMaxPixelSize: maxPixel,
        ]
        return CGImageSourceCreateThumbnailAtIndex(src, 0, opts as CFDictionary)
    }
}

// MARK: 云端页的栏

/// 云端页的栏怎么分：只有纯逻辑（Foundation），不碰界面；iOS 和 Mac 共用。
/// 栏：星标、稍后再读、广场、论文、会议、播客、信息、报告、（其他）、我的。订阅的种类认得五个，别的种类归「其他」，有才列
enum CloudKinds {
    static let starred = "starred", later = "later", square = "square", mine = "mine"
    private static let kindPrefix = "kind:"
    static let other = "other"
    /// 认得的种类（目录里订阅的种类）和栏名，按栏的顺序
    static let known: [(kind: String, label: String)] = [("papers", "论文"), ("meetings", "会议"), ("podcast", "播客"), ("track", "信息"), ("reports", "报告")]
    /// 没存过栏时看哪一栏
    static var defaultTab: String { tab("papers") }

    /// 种类归到哪一栏：订阅的种类和最新里单条的种类（单数、episode、article）都认；认不得的返回 other，空串返回 nil
    static func canonical(_ kind: String) -> String? {
        switch kind {
        case "": nil
        case "papers", "paper": "papers"
        case "meetings", "meeting": "meetings"
        case "podcast", "episode": "podcast"
        case "track", "article": "track"
        case "reports", "report": "reports"
        default: other
        }
    }

    /// 栏名。认不得的种类叫「其他」，不显示种类原文
    static func label(_ kind: String) -> String {
        known.first { $0.kind == canonical(kind) }?.label ?? "其他"
    }

    /// 栏的取值：种类栏是 "kind:podcast"
    static func tab(_ kind: String) -> String { kindPrefix + kind }
    static func kind(of tab: String) -> String? { tab.hasPrefix(kindPrefix) ? String(tab.dropFirst(kindPrefix.count)) : nil }

    /// 目录里有没有认不得的非空种类
    static func hasOther(_ catalog: [CloudCatalogItem]) -> Bool { catalog.contains { canonical($0.kind) == other } }

    /// 栏的列表（登录后）：认得的五栏总在，「其他」有才在
    static func tabs(_ catalog: [CloudCatalogItem]) -> [(value: String, label: String)] {
        [(starred, "星标"), (later, "稍后再读"), (square, "广场")]
            + known.map { (tab($0.kind), $0.label) }
            + (hasOther(catalog) ? [(tab(other), "其他")] : [])
            + [(mine, "我的")]
    }

    /// 存着的栏现在没有了（旧的最新、推荐、关注，或没了的种类栏）：回到论文；没了的种类栏有「其他」就去「其他」
    static func shown(_ stored: String, catalog: [CloudCatalogItem]) -> String {
        let all = tabs(catalog)
        if all.contains(where: { $0.value == stored }) { return stored }
        if let k = kind(of: stored), k != "papers", all.contains(where: { $0.value == tab(other) }) { return tab(other) }
        return defaultTab
    }

    /// 最新里属于这个种类栏的：按单条的订阅号在目录里查订阅的种类；目录里找不到订阅的不算。不按单条自己的种类筛，什么种类的单条都不丢
    static func items(_ latest: [CloudLatestItem], kind: String, catalog: [CloudCatalogItem]) -> [CloudLatestItem] {
        let ids = Set(catalog.filter { canonical($0.kind) == kind || (kind == other && $0.kind.isEmpty) }.map(\.id))
        return latest.filter { ids.contains($0.subID) }
    }
}

// MARK: 我的（私有区）：上传、回收区（v0.4，docs/云端规格/v0.4-私有区上传和回收区.md 第 1.5、2.3–2.5、2.7 节）

/// GET /private/usage 里客户端要用的部分
struct CloudMineCaps: Equatable {
    /// 扩展名（带点、小写）→ 单个文件的上限（字节）
    var uploadTypes: [String: Int]
    /// 回收区保留天数；nil：服务器没有回收区，不显示入口
    var trashDays: Int?
    var usedBytes: Int?
    var quotaBytes: Int?

    static let markdownMax = 8 * 1024 * 1024

    /// 旧服务器（没有 upload_types）：只收 .md、上限 8 MB，没有回收区
    static func legacy(fileMax: Int? = nil) -> CloudMineCaps {
        CloudMineCaps(uploadTypes: [".md": fileMax ?? markdownMax], trashDays: nil)
    }

    /// 上传回 400 not_markdown：服务器其实只收 .md，图片、PDF 的入口收起来
    func markdownOnly() -> CloudMineCaps {
        var c = self
        c.uploadTypes = [".md": uploadTypes[".md"] ?? Self.markdownMax]
        return c
    }

    /// 文件选择框里放行的扩展名（不带点），按字母排
    var extensions: [String] { uploadTypes.keys.map { String($0.dropFirst()) }.sorted() }
}

/// 回收区里的一格
struct CloudTrashItem: Equatable, Identifiable {
    let id: String
    /// 原路径；.origin 坏了是 nil，只能彻底删除
    let path: String?
    let name: String
    let size: Int
    let deletedAt: Date
    let expiresAt: Date
    let restorable: Bool
}

struct CloudTrashList: Equatable {
    let items: [CloudTrashItem]
    let truncated: Bool
    let retentionDays: Int?
}

/// 上传、回收区的本地检查。只有纯逻辑，不联网
enum CloudMineRules {
    /// 「我的」顶部两个按钮：用量还没取到（caps 为 nil）时先都画出来；取到后回收区按服务器有没有
    static func toolbar(caps: CloudMineCaps?) -> (upload: Bool, trash: Bool) {
        guard let caps else { return (true, true) }
        return (true, caps.trashDays != nil)
    }

    /// 随手记：标题最多 200 字，标题和正文至少写一样，整个请求不超过 64 KB（同网页端）
    static let jottingTitleMax = 200, jottingRequestMax = 64 * 1024

    static func jottingProblem(title: String, body: String) -> String? {
        let t = title.trimmingCharacters(in: .whitespacesAndNewlines)
        let b = body.trimmingCharacters(in: .whitespacesAndNewlines)
        if t.isEmpty && b.isEmpty { return "标题和正文至少写一样" }
        if title.unicodeScalars.count > jottingTitleMax { return "标题最多 200 个字" }
        let size = (try? JSONSerialization.data(withJSONObject: ["title": title, "body": body]).count) ?? Int.max
        return size > jottingRequestMax ? "随手记太长，请缩短后再保存" : nil
    }

    /// 私有库的七个顶层目录（cloud/private/vaults.py PRIVATE_TOP_DIRS）。只能传到这下面
    static let topDirs = ["会议", "播客", "信息", "剪藏", "论文", "笔记", "报告"]
    static let root = "Spark"
    /// 路径每段最多 200 字节（UTF-8），Spark/ 往下最多 12 层（同服务端）
    static let segmentMaxBytes = 200, maxDepth = 12

    /// 能传进去的文件夹：七个顶层目录（库里空着也列），加上清单里已有的子文件夹。顶层按固定顺序，下面按路径排
    static func folders(fromFiles paths: [String]) -> [String] {
        var subs = Set<String>()
        for p in paths {
            let segs = p.split(separator: "/").map(String.init)
            guard segs.count >= 4, segs[0] == root, topDirs.contains(segs[1]) else { continue }
            for n in 3..<segs.count { subs.insert(segs[0..<n].joined(separator: "/")) }
        }
        return topDirs.flatMap { top -> [String] in
            let base = root + "/" + top
            return [base] + subs.filter { $0.hasPrefix(base + "/") }.sorted()
        }
    }

    /// 传到哪：文件夹 + 文件名（文件名先转 NFC）。不合规返回 nil
    static func destination(folder: String, name: String) -> String? {
        let n = name.precomposedStringWithCanonicalMapping
        guard !n.isEmpty, !n.contains("/"), !n.hasPrefix(".") else { return nil }
        let full = folder + "/" + n
        let segs = full.split(separator: "/", omittingEmptySubsequences: false)
        guard CloudPath.valid(full), segs.count >= 3, segs.count - 2 <= maxDepth,   // Spark / 文件夹… / 文件名，跟服务端 len(parts)-2 一致
              segs[0] == Substring(root), topDirs.contains(String(segs[1])),
              segs.allSatisfy({ $0.utf8.count <= segmentMaxBytes }) else { return nil }
        return full
    }

    /// 传之前挡住服务器不收的：扩展名不在 upload_types 里、超过这一类的上限。没问题返回 nil
    static func problem(name: String, size: Int, caps: CloudMineCaps) -> String? {
        let ext = "." + (name as NSString).pathExtension.lowercased()
        guard let limit = caps.uploadTypes[ext] else {
            return "「\(name)」：服务器只收 " + caps.extensions.map { "." + $0 }.joined(separator: "、")
        }
        if size > limit { return "「\(name)」超过 \(megabytes(limit)) MB，服务器不收" }
        return nil
    }

    /// 私有区清单里会有图片和 PDF：只有 .md（不分大小写）读来当正文显示，别的不取
    static func isMarkdown(_ path: String) -> Bool { (path as NSString).pathExtension.lowercased() == "md" }

    static func symbol(_ path: String) -> String {
        switch (path as NSString).pathExtension.lowercased() {
        case "md": return "doc.text"
        case "png", "jpg", "jpeg", "gif", "webp": return "photo"
        case "pdf": return "doc.richtext"
        default: return "doc"
        }
    }

    static let notOpenableText = "这类文件还不能在这里打开"

    /// 上传表单里的一句：上限相同的类型并在一起，按上限从小到大
    static func typesSummary(_ caps: CloudMineCaps) -> String {
        let groups = Dictionary(grouping: caps.uploadTypes.keys.sorted(), by: { caps.uploadTypes[$0] ?? 0 })
        return "能传：" + groups.keys.sorted().map { limit in
            groups[limit]!.joined(separator: "、") + "（\(megabytes(limit)) MB 以内）"
        }.joined(separator: "；") + "。同名的文件不覆盖。"
    }

    static func megabytes(_ bytes: Int) -> String {
        let mb = Double(bytes) / 1_048_576
        return mb == mb.rounded() ? String(Int(mb)) : String(format: "%.1f", mb)
    }

    static func contentType(_ name: String) -> String {
        switch (name as NSString).pathExtension.lowercased() {
        case "md": return "text/markdown; charset=utf-8"
        case "png": return "image/png"
        case "jpg", "jpeg": return "image/jpeg"
        case "gif": return "image/gif"
        case "webp": return "image/webp"
        case "pdf": return "application/pdf"
        default: return "application/octet-stream"
        }
    }

    /// git blob sha：40 位小写十六进制。删除时放进 If-Match
    static func validSha(_ s: String) -> Bool {
        s.utf8.count == 40 && s.utf8.allSatisfy { ($0 >= 0x30 && $0 <= 0x39) || ($0 >= 0x61 && $0 <= 0x66) }
    }

    /// 能不能从「我的」里删：在 Spark/ 七个顶层目录下、路径合规（同上传的规则）
    static func canTrash(_ path: String) -> Bool {
        destination(folder: (path as NSString).deletingLastPathComponent, name: (path as NSString).lastPathComponent) == path
    }

    /// 移到回收区的确认文字。服务器没报回收区天数（旧服务器）：不说能恢复
    static func trashConfirmText(_ caps: CloudMineCaps?) -> String {
        if let d = caps?.trashDays { return "移到回收区后，\(d) 天内可以在回收区恢复。" }
        return "移走以后，「我的」里就看不到这个文件了。"
    }

    /// 回收区 id：同服务端 ^[0-9]{8}-[0-9]{6}-[0-9a-f]{16}$。不合规的不拼进网址
    static func validTrashID(_ id: String) -> Bool {
        let parts = id.split(separator: "-", omittingEmptySubsequences: false)
        guard parts.count == 3, parts[0].utf8.count == 8, parts[1].utf8.count == 6, parts[2].utf8.count == 16 else { return false }
        let digit: (UInt8) -> Bool = { $0 >= 0x30 && $0 <= 0x39 }
        return parts[0].utf8.allSatisfy(digit) && parts[1].utf8.allSatisfy(digit)
            && parts[2].utf8.allSatisfy { digit($0) || ($0 >= 0x61 && $0 <= 0x66) }
    }
}

extension CloudRequest {
    static func privateUsage(_ ep: CloudEndpoint, token: String) throws -> CloudRequestSpec {
        try make(ep, method: "GET", path: "/private/usage", token: token)
    }

    /// 新建一个文件：带 If-None-Match: *，不覆盖已有的。请求体是文件原始字节（URLSession 按它带 Content-Length）
    static func privateUpload(_ ep: CloudEndpoint, path: String, data: Data, token: String) throws -> CloudRequestSpec {
        guard CloudMineRules.destination(folder: (path as NSString).deletingLastPathComponent,
                                         name: (path as NSString).lastPathComponent) == path else { throw BuildError.badName }
        var spec = try make(ep, method: "PUT", path: "/private/file", query: [("path", path)], token: token)
        spec.body = data
        spec.headers["Content-Type"] = CloudMineRules.contentType(path)
        spec.headers["If-None-Match"] = "*"
        spec.timeout = uploadTimeout
        return spec
    }

    /// 新建一条随手记（POST /reading/jottings）。存进 Spark/笔记/，文件名由服务器定
    static func jottingCreate(_ ep: CloudEndpoint, title: String, body: String, token: String) throws -> CloudRequestSpec {
        guard CloudMineRules.jottingProblem(title: title, body: body) == nil else { throw BuildError.badName }
        return try make(ep, method: "POST", path: "/reading/jottings", token: token, json: ["title": title, "body": body])
    }

    static func privateTrash(_ ep: CloudEndpoint, token: String) throws -> CloudRequestSpec {
        try make(ep, method: "GET", path: "/private/trash", token: token)
    }

    static func privateTrashRestore(_ ep: CloudEndpoint, id: String, token: String) throws -> CloudRequestSpec {
        guard CloudMineRules.validTrashID(id) else { throw BuildError.badName }
        return try make(ep, method: "POST", path: "/private/trash/" + id + "/restore", token: token)
    }

    /// 把「我的」里的一个文件移到回收区。调用前界面要先让用户确认。
    /// If-Match 带清单里的 sha：别处改过（sha 变了）服务器回 412，不删
    static func privateDelete(_ ep: CloudEndpoint, path: String, sha: String, token: String) throws -> CloudRequestSpec {
        guard CloudMineRules.canTrash(path), CloudMineRules.validSha(sha) else { throw BuildError.badName }
        var spec = try make(ep, method: "DELETE", path: "/private/file", query: [("path", path)], token: token)
        spec.headers["If-Match"] = "\"" + sha + "\""
        return spec
    }

    /// 彻底删除回收区里的一格。调用前界面要先让用户确认
    static func privateTrashPurge(_ ep: CloudEndpoint, id: String, token: String) throws -> CloudRequestSpec {
        guard CloudMineRules.validTrashID(id) else { throw BuildError.badName }
        return try make(ep, method: "DELETE", path: "/private/trash/" + id, token: token)
    }
}

extension CloudParse {
    /// GET /private/usage。没有 upload_types：当作只收 .md；没有 trash：没有回收区
    static func mineCaps(_ data: Data) throws -> CloudMineCaps {
        guard let o = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { throw CloudError.badResponse }
        let fileMax = (o["file_max_bytes"] as? NSNumber)?.intValue
        var types: [String: Int] = [:]
        for (k, v) in o["upload_types"] as? [String: Any] ?? [:] {
            let ext = k.lowercased()
            guard ext.hasPrefix("."), ext.count > 1, let n = (v as? NSNumber)?.intValue, n > 0 else { continue }
            types[ext] = n
        }
        var caps = types.isEmpty ? CloudMineCaps.legacy(fileMax: fileMax.flatMap { $0 > 0 ? $0 : nil }) : CloudMineCaps(uploadTypes: types)
        if let t = o["trash"] as? [String: Any], let d = (t["retention_days"] as? NSNumber)?.intValue, d >= 1 { caps.trashDays = d }
        caps.usedBytes = (o["used_bytes"] as? NSNumber)?.intValue
        caps.quotaBytes = (o["quota_bytes"] as? NSNumber)?.intValue
        return caps
    }

    /// GET /private/trash。id 不合规的条目丢掉；path 不合规当作找不到原位置
    /// GET /private/tree：路径 → sha。路径或 sha 不合规的不收（删不了）
    static func mineShas(_ data: Data) -> [String: String] {
        guard let o = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let files = o["files"] as? [[String: Any]] else { return [:] }
        var out: [String: String] = [:]
        for f in files {
            if let p = f["path"] as? String, let s = f["sha"] as? String, CloudPath.valid(p), CloudMineRules.validSha(s) { out[p] = s }
        }
        return out
    }

    static func trash(_ data: Data) throws -> CloudTrashList {
        guard let o = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any], let raw = o["items"] as? [[String: Any]]
        else { throw CloudError.badResponse }
        let items: [CloudTrashItem] = raw.compactMap { x in
            guard let id = x["id"] as? String, CloudMineRules.validTrashID(id) else { return nil }
            let path = (x["path"] as? String).flatMap { CloudPath.valid($0) ? $0 : nil }
            let name = x["name"] as? String ?? path.map { ($0 as NSString).lastPathComponent } ?? "（没有名字）"
            let deleted = (x["deleted_at"] as? NSNumber)?.doubleValue ?? 0
            let expires = (x["expires_at"] as? NSNumber)?.doubleValue ?? deleted
            return CloudTrashItem(id: id, path: path, name: name, size: (x["size"] as? NSNumber)?.intValue ?? 0,
                                  deletedAt: Date(timeIntervalSince1970: deleted), expiresAt: Date(timeIntervalSince1970: expires),
                                  restorable: (x["restorable"] as? Bool ?? false) && path != nil)
        }
        let days = (o["retention_days"] as? NSNumber)?.intValue
        return CloudTrashList(items: items, truncated: o["truncated"] as? Bool ?? false, retentionDays: days.flatMap { $0 >= 1 ? $0 : nil })
    }
}

// MARK: 公共文章上的批注和「N 人划过」（v0.7 批 7a，docs/云端规格/v0.7-社交与数据主权.md 第三节；服务端 cloud/api/public_notes.py）

/// 笔记种类。划线永远私有，只以人数出现；批注、读后感可以公开（要昵称）。读后感每篇每人一条，没有选中的原文
enum CloudNoteKind: String, CaseIterable {
    case highlight, note, reflection
}

/// GET /public-notes 里的 skeleton：服务端那边骨架文本的长度（Unicode 码点）和 SHA-256（十六进制小写）
struct CloudNoteSkeletonInfo: Equatable {
    let length: Int
    let sha: String
}

/// 「N 人划过」的一个区间：骨架下标 [start, end)，people ≥ 2，text 是文章自己的原文片段（不是任何人选的字）
struct CloudPeopleRange: Equatable {
    let start: Int
    let end: Int
    let people: Int
    let text: String
}

/// 我的一条笔记（GET /public-notes 的 mine，POST、PUT 的返回）。
/// start、end：骨架下标；读后感没有；stale（原文已变，服务端找不到了）时也是 nil。quote 读后感是 ""。
/// 划线的 text 是 ""。updatedAt：Unix 秒
struct CloudMyNote: Equatable, Identifiable {
    let id: String
    let kind: String
    let quote: String
    let start: Int?
    let end: Int?
    let text: String
    let visibility: String
    let stale: Bool
    let updatedAt: Int

    var isPublic: Bool { visibility == "public" }
}

/// 别人公开的批注或读后感。只有昵称，没有账号 id、邮箱。读后感的 quote 是 ""、start、end 是 nil
struct CloudOtherNote: Equatable, Identifiable {
    let id: String
    let nickname: String
    let kind: String
    let quote: String
    let start: Int?
    let end: Int?
    let text: String
    let publishedAt: Int
}

/// GET /public-notes?path=
struct CloudNotesView: Equatable {
    /// 文章的 git blob sha（服务端读到的那一版）
    let sha: String
    let skeleton: CloudNoteSkeletonInfo
    let people: [CloudPeopleRange]
    let mine: [CloudMyNote]
    let others: [CloudOtherNote]
}

/// GET /public-notes/mine 里的一条（所有文章上我的笔记，最近的在前）。没有下标：要看位置得打开那篇文章
struct CloudNoteEntry: Equatable, Identifiable {
    let id: String
    let path: String
    let kind: String
    let quote: String
    let text: String
    let visibility: String
    let updatedAt: Int
}

struct CloudNotePage: Equatable {
    let entries: [CloudNoteEntry]
    /// 下一页的游标（"<updated_at>:<id>"，原样放进 ?before=）；nil：没有了
    let next: String?
}

/// 公共文章笔记的本地检查，同服务端限额。只有纯逻辑
enum CloudNoteRules {
    static let quoteMax = 500, noteMax = 2000, reflectionMax = 10000
    static let nicknameText = "公开之前要先在设置里设昵称"

    /// 笔记 id：服务端 secrets.token_hex(16)，32 位小写十六进制。不合规的不拼进网址
    static func validID(_ id: String) -> Bool {
        id.utf8.count == 32 && id.utf8.allSatisfy { ($0 >= 0x30 && $0 <= 0x39) || ($0 >= 0x61 && $0 <= 0x66) }
    }

    /// 能划线、批注的文章路径：路径合规，且是 .md（服务端：不是 .md 一律 404）
    static func validDocument(_ path: String) -> Bool {
        CloudPath.valid(path) && path.lowercased().hasSuffix(".md")
    }

    /// 批注、读后感的文字：转 NFC、去首尾空白，不能空，不超限。没问题返回 nil。
    /// 控制字符、看不见的字符由服务端查（400 bad_request「…里有不能用的字符」）
    static func textProblem(kind: CloudNoteKind, text: String) -> String? {
        let t = text.precomposedStringWithCanonicalMapping.trimmingCharacters(in: .whitespacesAndNewlines)
        let what = kind == .reflection ? "读后感" : "批注"
        if t.isEmpty { return "\(what)不能是空的" }
        let limit = kind == .reflection ? reflectionMax : noteMax
        return t.unicodeScalars.count > limit ? "\(what)最多 \(limit) 个字" : nil
    }

    /// 选中的原文：NFC、去首尾空白后不超过 500 个字。没问题返回 nil。太短（骨架不到 2 个字）要用 PublicSkeleton 才能判断
    static func quoteProblem(_ quote: String) -> String? {
        let q = quote.precomposedStringWithCanonicalMapping.trimmingCharacters(in: .whitespacesAndNewlines)
        if q.isEmpty { return "请选中一段原文" }
        return q.unicodeScalars.count > quoteMax ? "一次最多选 \(quoteMax) 个字" : nil
    }
}

extension CloudRequest {
    /// 一篇文章的社交信息：人数区间、我的笔记、别人公开的批注和读后感
    static func publicNotes(_ ep: CloudEndpoint, path: String, token: String) throws -> CloudRequestSpec {
        guard CloudNoteRules.validDocument(path) else { throw BuildError.badName }
        return try make(ep, method: "GET", path: "/public-notes", query: [("path", path)], token: token)
    }

    /// 新建。highlight、note 要 quote（选中的原文），before 是它前面的几个字（重复句消歧用）；note、reflection 要 text。
    /// 不合规的参数在这里就拦下，不发请求
    static func publicNoteCreate(_ ep: CloudEndpoint, path: String, kind: CloudNoteKind, quote: String?, before: String?, text: String?,
                                 token: String) throws -> CloudRequestSpec {
        guard CloudNoteRules.validDocument(path) else { throw BuildError.badName }
        var body: [String: Any] = ["path": path, "kind": kind.rawValue]
        switch kind {
        case .highlight, .note:
            guard let quote, CloudNoteRules.quoteProblem(quote) == nil else { throw BuildError.badName }
            body["quote"] = quote
            if let before, !before.isEmpty { body["before"] = before }
        case .reflection:
            guard quote == nil, before == nil else { throw BuildError.badName }
        }
        switch kind {
        case .highlight:
            guard text == nil else { throw BuildError.badName }
        case .note, .reflection:
            guard let text, CloudNoteRules.textProblem(kind: kind, text: text) == nil else { throw BuildError.badName }
            body["text"] = text
        }
        return try make(ep, method: "POST", path: "/public-notes", token: token, json: body)
    }

    /// 改文字（批注、读后感）或可见范围（"private"、"public"）。两个都不给不发。
    /// 划线没有文字可改、不能公开：服务端回 400、409 highlight_stays_private
    static func publicNoteUpdate(_ ep: CloudEndpoint, id: String, text: String?, visibility: String?, token: String) throws -> CloudRequestSpec {
        guard CloudNoteRules.validID(id), text != nil || visibility != nil else { throw BuildError.badName }
        var body: [String: Any] = [:]
        if let text { body["text"] = text }
        if let visibility {
            guard visibility == "private" || visibility == "public" else { throw BuildError.badName }
            body["visibility"] = visibility
        }
        return try make(ep, method: "PUT", path: "/public-notes/" + id, token: token, json: body)
    }

    static func publicNoteDelete(_ ep: CloudEndpoint, id: String, token: String) throws -> CloudRequestSpec {
        guard CloudNoteRules.validID(id) else { throw BuildError.badName }
        return try make(ep, method: "DELETE", path: "/public-notes/" + id, token: token)
    }

    /// 我所有的笔记，一页 50 条。before 是上一页返回的 next
    static func publicNotesMine(_ ep: CloudEndpoint, before: String?, token: String) throws -> CloudRequestSpec {
        try make(ep, method: "GET", path: "/public-notes/mine", query: before.map { [("before", $0)] } ?? [], token: token)
    }

    static func socialGet(_ ep: CloudEndpoint, token: String) throws -> CloudRequestSpec {
        try make(ep, method: "GET", path: "/account/social", token: token)
    }

    /// 我的划线算不算进别人看到的「N 人划过」
    static func socialSet(_ ep: CloudEndpoint, countHighlights: Bool, token: String) throws -> CloudRequestSpec {
        try make(ep, method: "PUT", path: "/account/social", token: token, json: ["count_highlights": countHighlights])
    }
}

extension CloudParse {
    private static func int(_ x: Any?) -> Int? {
        // JSON 里的布尔也是 NSNumber：不当整数
        guard let n = x as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID() else { return nil }
        return n.intValue
    }

    private static func myNote(_ x: [String: Any]) throws -> CloudMyNote {
        guard let id = x["id"] as? String, let kind = x["kind"] as? String, let vis = x["visibility"] as? String else { throw CloudError.badResponse }
        return CloudMyNote(id: id, kind: kind, quote: x["quote"] as? String ?? "", start: int(x["start"]), end: int(x["end"]),
                           text: x["text"] as? String ?? "", visibility: vis, stale: x["stale"] as? Bool ?? false, updatedAt: int(x["updated_at"]) ?? 0)
    }

    /// POST /public-notes（201）、PUT /public-notes/<id> 的返回：一条笔记
    static func myNote(_ data: Data) throws -> CloudMyNote {
        guard let o = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { throw CloudError.badResponse }
        return try myNote(o)
    }

    /// GET /public-notes。下标都是骨架里的下标（Unicode 码点），要配 PublicNoteDoc 的「可信」判断才能用
    static func notesView(_ data: Data) throws -> CloudNotesView {
        guard let o = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any], let sha = o["sha"] as? String,
              let sk = o["skeleton"] as? [String: Any], let len = int(sk["length"]), let skSha = sk["sha"] as? String
        else { throw CloudError.badResponse }
        let people = try (o["people"] as? [[String: Any]] ?? []).map { x -> CloudPeopleRange in
            guard let s = int(x["start"]), let e = int(x["end"]), let n = int(x["people"]) else { throw CloudError.badResponse }
            return CloudPeopleRange(start: s, end: e, people: n, text: x["text"] as? String ?? "")
        }
        let mine = try (o["mine"] as? [[String: Any]] ?? []).map { try myNote($0) }
        let others = try (o["others"] as? [[String: Any]] ?? []).map { x -> CloudOtherNote in
            guard let id = x["id"] as? String, let nick = x["nickname"] as? String, let kind = x["kind"] as? String else { throw CloudError.badResponse }
            return CloudOtherNote(id: id, nickname: nick, kind: kind, quote: x["quote"] as? String ?? "", start: int(x["start"]), end: int(x["end"]),
                                  text: x["text"] as? String ?? "", publishedAt: int(x["published_at"]) ?? 0)
        }
        return CloudNotesView(sha: sha, skeleton: CloudNoteSkeletonInfo(length: len, sha: skSha), people: people, mine: mine, others: others)
    }

    /// GET /public-notes/mine。{"entries": [...], "next": 游标或 null}
    static func notesMine(_ data: Data) throws -> CloudNotePage {
        guard let o = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any], let raw = o["entries"] as? [[String: Any]]
        else { throw CloudError.badResponse }
        let entries = try raw.map { x -> CloudNoteEntry in
            guard let id = x["id"] as? String, let path = x["path"] as? String, let kind = x["kind"] as? String,
                  let vis = x["visibility"] as? String else { throw CloudError.badResponse }
            return CloudNoteEntry(id: id, path: path, kind: kind, quote: x["quote"] as? String ?? "", text: x["text"] as? String ?? "",
                                  visibility: vis, updatedAt: int(x["updated_at"]) ?? 0)
        }
        return CloudNotePage(entries: entries, next: (o["next"] as? String).flatMap { $0.isEmpty ? nil : $0 })
    }

    /// GET、PUT /account/social 的返回
    static func social(_ data: Data) throws -> Bool {
        guard let o = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any], let n = o["count_highlights"] as? NSNumber, CFGetTypeID(n) == CFBooleanGetTypeID()
        else { throw CloudError.badResponse }       // 1、0 不当布尔
        return n.boolValue
    }
}

// MARK: 账号：导出我的数据、注销账号（v0.7 批 7b、7c，docs/云端规格/v0.7-社交与数据主权.md 第四、五节）

/// 注销中的状态。purgeDay 是清除日（UTC，YYYY-MM-DD）。by 在只收到 403 account_closing 时还不知道
struct CloudClosing: Equatable {
    enum Starter: String, Equatable { case own = "self", admin }
    var purgeDay: String
    var purgeAt: Date? = nil
    var by: Starter? = nil

    /// UTC 的 YYYY-MM-DD，跟服务端 403 里写的日期同一个算法（time.gmtime）
    static func day(_ d: Date) -> String {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(identifier: "UTC") ?? .gmt
        let c = cal.dateComponents([.year, .month, .day], from: d)
        return String(format: "%04d-%02d-%02d", c.year ?? 0, c.month ?? 0, c.day ?? 0)
    }
}

/// GET /account。注销中多一项 closing
struct CloudAccountInfo: Equatable {
    var id: String
    var email: String
    var role: String
    var nickname: String?
    var closing: CloudClosing?
}

extension CloudRequest {
    static func account(_ ep: CloudEndpoint, token: String) throws -> CloudRequestSpec {
        var spec = try make(ep, method: "GET", path: "/account", token: token)
        spec.timeout = 10          // 进云端页前问一次：服务器慢时别让页面等 30 秒
        return spec
    }

    /// 申请注销。密码只在请求体里，不进网址、不进日志
    static func closeAccount(_ ep: CloudEndpoint, password: String, token: String) throws -> CloudRequestSpec {
        try make(ep, method: "POST", path: "/account/closing", token: token, json: ["password": password])
    }

    static func cancelClosing(_ ep: CloudEndpoint, password: String, token: String) throws -> CloudRequestSpec {
        try make(ep, method: "POST", path: "/account/closing/cancel", token: token, json: ["password": password])
    }

    /// 导出 zip。流式，等得比普通请求久：每次收到数据就重新计时（见 CloudHTTP.download）
    static func exportAccount(_ ep: CloudEndpoint, token: String) throws -> CloudRequestSpec {
        try make(ep, method: "GET", path: "/account/export", token: token, accept: "application/zip")
    }
}

extension CloudParse {
    private static func closingObject(_ x: [String: Any]) throws -> CloudClosing {
        guard let purge = (x["purge_at"] as? NSNumber), CFGetTypeID(purge) != CFBooleanGetTypeID() else { throw CloudError.badResponse }
        let at = Date(timeIntervalSince1970: purge.doubleValue)
        return CloudClosing(purgeDay: CloudClosing.day(at), purgeAt: at, by: (x["by"] as? String).flatMap(CloudClosing.Starter.init(rawValue:)))
    }

    /// GET /account：{id, email, role, nickname, closing?}。没有 closing 这一项（或是 null）就是正常账号
    static func account(_ data: Data) throws -> CloudAccountInfo {
        guard let o = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let id = o["id"] as? String, let email = o["email"] as? String, let role = o["role"] as? String
        else { throw CloudError.badResponse }
        var closing: CloudClosing?
        if let c = o["closing"], !(c is NSNull) {
            guard let x = c as? [String: Any] else { throw CloudError.badResponse }
            closing = try closingObject(x)
        }
        return CloudAccountInfo(id: id, email: email, role: role, nickname: o["nickname"] as? String, closing: closing)
    }

    /// POST /account/closing 的返回：{"closing": {at, purge_at, by}}
    static func closingState(_ data: Data) throws -> CloudClosing {
        guard let o = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any], let x = o["closing"] as? [String: Any]
        else { throw CloudError.badResponse }
        return try closingObject(x)
    }
}

/// 注销中的门：服务端只放行几个接口（cloud/api/app.py 的 CLOSING_ALLOWED），其余回 403 account_closing。
/// 客户端知道账号在注销中以后，被拒的请求不再发出去
enum CloudClosingRules {
    /// path 是 /api/v1 之后的部分
    static func allows(method: String, path: String) -> Bool {
        switch (method.uppercased(), path) {
        case ("GET", "/account"), ("GET", "/auth/session"), ("GET", "/account/export"),
             ("POST", "/account/closing/cancel"), ("POST", "/auth/logout"): return true
        default: return false
        }
    }

    static func apiPath(of url: URL) -> String {
        let p = url.path
        return p.hasPrefix(CloudRequest.apiPrefix) ? String(p.dropFirst(CloudRequest.apiPrefix.count)) : p
    }

    /// 服务端 403 的话里写着「账号将于 YYYY-MM-DD 清除…」：取出日期。取不到是 nil
    static func day(inMessage m: String) -> String? {
        guard let r = m.range(of: #"\d{4}-\d{2}-\d{2}"#, options: .regularExpression) else { return nil }
        return String(m[r])
    }

    /// 这个错误是不是「账号在注销中」。是：返回能知道的信息
    static func closing(from error: CloudError) -> CloudClosing? {
        guard case .api(403, "account_closing", let message, _) = error else { return nil }
        return CloudClosing(purgeDay: day(inMessage: message) ?? "")
    }
}

/// 本机记的「账号在注销中」。进入：GET /account 带 closing、申请成功、任何请求回 403 account_closing。
/// 退出：取消成功、GET /account 不带 closing、退出登录、换服务器、登录过期。纯值，CloudSession 持有一份
struct CloudClosingTracker: Equatable {
    private(set) var current: CloudClosing?
    enum Change: Equatable { case none, entered, updated, left }

    /// GET /account 的结果。注销中变成正常（比如在别的设备上取消了）算 .left
    mutating func apply(account closing: CloudClosing?) -> Change {
        defer { current = closing }
        switch (current, closing) {
        case (nil, nil): return .none
        case (nil, _): return .entered
        case (_, nil): return .left
        case let (a, b) where a == b: return .none
        default: return .updated
        }
    }

    /// 申请注销成功
    mutating func requested(_ c: CloudClosing) { current = c }

    /// 收到 403 account_closing。已经知道详细信息的不覆盖。返回是不是这个错误
    @discardableResult
    mutating func observe(_ error: CloudError) -> Bool {
        guard let c = CloudClosingRules.closing(from: error) else { return false }
        if current == nil || (current?.purgeAt == nil && current?.purgeDay != c.purgeDay) { current = c }
        return true
    }

    /// 取消注销成功
    mutating func cancelled() { current = nil }

    mutating func reset() { current = nil }

    /// 不在注销中：什么都放行；注销中：只放行白名单里的
    func allows(method: String, path: String) -> Bool {
        current == nil || CloudClosingRules.allows(method: method, path: path)
    }
}

/// 导出文件名：取 Content-Disposition 里的 filename。只留文件名（不带目录），去掉控制字符；取不到用 fallback
enum CloudDownloadName {
    static let fallback = "spark-export.zip"
    private static let dq = Character(UnicodeScalar(0x22))       // 双引号
    private static let bs = Character(UnicodeScalar(0x5C))       // 反斜杠

    /// 本机起的默认名，跟服务端同一个样子（spark-export-YYYYMMDD.zip，日期按 UTC）
    static func suggested(now: Date) -> String {
        "spark-export-" + CloudClosing.day(now).replacingOccurrences(of: "-", with: "") + ".zip"
    }

    static func parse(_ header: String?) -> String {
        guard let header, !header.isEmpty else { return fallback }
        // 参数用分号隔开；引号里可以有分号
        var parts: [String] = [], cur = "", quoted = false, escaped = false
        for ch in header {
            if escaped { cur.append(ch); escaped = false; continue }
            if quoted && ch == bs { escaped = true; cur.append(ch); continue }
            if ch == dq { quoted.toggle(); cur.append(ch); continue }
            if ch == ";" && !quoted { parts.append(cur); cur = ""; continue }
            cur.append(ch)
        }
        parts.append(cur)
        var plain: String?, star: String?
        for p in parts.dropFirst() {
            guard let eq = p.firstIndex(of: "=") else { continue }
            let key = p[..<eq].trimmingCharacters(in: .whitespaces).lowercased()
            let val = String(p[p.index(after: eq)...]).trimmingCharacters(in: .whitespaces)
            if key == "filename*" { star = decodeExtended(val) }
            else if key == "filename" { plain = unquote(val) }
        }
        return clean(star ?? plain) ?? fallback
    }

    private static func unquote(_ v: String) -> String {
        guard v.count >= 2, v.first == dq, v.last == dq else { return v }
        var out = "", esc = false
        for ch in v.dropFirst().dropLast() {
            if esc { out.append(ch); esc = false } else if ch == bs { esc = true } else { out.append(ch) }
        }
        return out
    }

    /// RFC 5987：UTF-8''%E5%AF%BC%E5%87%BA.zip
    private static func decodeExtended(_ v: String) -> String? {
        let bits = v.split(separator: "'", maxSplits: 2, omittingEmptySubsequences: false)
        guard bits.count == 3, bits[0].lowercased() == "utf-8" else { return nil }
        return String(bits[2]).removingPercentEncoding
    }

    private static func clean(_ raw: String?) -> String? {
        guard var s = raw else { return nil }
        s = s.replacingOccurrences(of: "\\", with: "/")
        s = String(s.split(separator: "/", omittingEmptySubsequences: true).last ?? "")
        s = String(s.unicodeScalars.filter { !CharacterSet.controlCharacters.contains($0) && $0 != ":" }.map(Character.init))
        s = s.trimmingCharacters(in: .whitespaces)
        if s.isEmpty || s == "." || s == ".." { return nil }
        if s.utf8.count > 200 { s = String(s.prefix(100)) }
        return s
    }
}

/// 账号这几个动作的错误文字。跟服务端的 code 一一对应（cloud/accounts/closing.py、cloud/api/export.py）。
/// wrong_password 在这里是「密码不对」，不是改密码时的「旧密码不对」
enum CloudAccountText {
    static let byCode: [String: String] = [
        "wrong_password": "密码不对",
        "last_admin": "你是最后一个管理员，不能注销",
        "already_closing": "账号已经在注销中",
        "not_closing": "账号没有在注销",
        "already_purging": "已经开始清除，不能取消了",
        "export_running": "已经有一个导出在跑",
        "export_busy": "服务器正忙，稍后再试",
        "account_closing": "账号在注销中，这个操作暂时不能用",
    ]
    static let exportLimit = "24 小时内最多导出 3 次，请稍后再试"
    static let passwordRequired = "请输入密码"

    enum Action { case close, cancel, export }

    /// 换成给人看的话。别的 CloudError 用它自己的 text
    static func message(_ error: Error, action: Action) -> String {
        if case CloudError.api(let status, let code, _, let retry) = error {
            if action == .export, status == 429 { return exportLimit }
            if let t = byCode[code] { return t }
            if status == 429, let s = retry, s > 0 { return "密码试得太多了，请 \(s) 秒后再试" }
            if status == 429 { return "密码试得太多了，请稍后再试" }
        }
        if let e = error as? CloudError { return e.text }
        return "出错了，请再试一次"
    }
}
