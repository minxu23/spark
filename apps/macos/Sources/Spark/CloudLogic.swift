import Foundation

/// Mac 端 Spark Cloud 界面的纯逻辑（不依赖 SwiftUI、AppKit、WebKit，供单元测试直接验证）。
/// 联网、令牌、缓存在共用的 CloudClient.swift；这里只有：入口显不显示、阅读页的导航策略、
/// 图片协议的路径和类型检查、登录表单的状态、渲染请求体的大小检查、原文网址。
enum CloudLogic {
    /// 样例库模式下不显示「云端」入口（也就不会联网）
    static func entryVisible(fixtureOn: Bool) -> Bool { !fixtureOn }

    /// 上次停在「云端」、这次是样例库模式：回到「最新」
    static func restore(_ place: Place, fixtureOn: Bool) -> Place {
        place == .cloud && !entryVisible(fixtureOn: fixtureOn) ? .latest : place
    }

    // MARK: 本机地址（照 apps/read/server.py 的 _cloud_local_host，再加一条：最后一段不是字母开头的一律算本机）

    static func isLocalHost(_ raw: String?) -> Bool {
        guard var h = raw?.lowercased(), !h.isEmpty else { return true }
        if h.hasPrefix("["), h.hasSuffix("]") { h = String(h.dropFirst().dropLast()) }
        while h.hasSuffix(".") { h.removeLast() }
        if h.isEmpty { return true }
        if h == "localhost" || h.hasSuffix(".localhost") || h == "0.0.0.0" { return true }
        if h.contains(":") { return isLocalIPv6(h) }
        // 127.1、2130706433、0x7f.1 这类写法系统解析器会当 IP 用：最后一段不是字母开头就算本机
        let last = h.split(separator: ".", omittingEmptySubsequences: false).last ?? ""
        guard let c = last.first, c.isLetter else { return true }
        return false
    }

    private static func isLocalIPv6(_ h: String) -> Bool {
        if h.contains("%") { return true }
        var addr = in6_addr()
        guard inet_pton(AF_INET6, h, &addr) == 1 else { return true }   // 解析不了：宁可当本机
        let b = withUnsafeBytes(of: &addr) { Array($0) }
        if b[0..<12].allSatisfy({ $0 == 0 }) { return true }            // ::、::1、::a.b.c.d
        if b[0..<10].allSatisfy({ $0 == 0 }), b[10] == 0xff, b[11] == 0xff {   // ::ffff:a.b.c.d
            return b[12] == 127 || b[12..<16].allSatisfy { $0 == 0 }
        }
        return false
    }

    // MARK: 阅读页导航策略

    enum NavAction: Equatable {
        case allow           // 放行
        case openExternally  // 取消，交给系统打开（http、https 非本机、mailto）
        case drop            // 取消，什么都不做
    }

    /// 只放行：第一次加载（loadHTMLString 之前 arm()，用掉就失效）、about:blank、页内 # 跳转。
    /// 其余一律取消；用户点的 http/https（非本机）/mailto 交给系统，本机地址和别的协议丢弃。
    struct NavGate {
        let base: URL
        private(set) var armed = false
        init(base: URL) { self.base = base }

        mutating func arm() { armed = true }

        mutating func decide(url: URL?, mainFrame: Bool, linkActivated: Bool, current: URL?) -> NavAction {
            guard let url, mainFrame else { return .drop }
            if !linkActivated {
                if url.absoluteString == "about:blank" { return .allow }
                if armed, url.absoluteString == base.absoluteString { armed = false; return .allow }
                return .drop
            }
            if url.fragment != nil, let current, stripFragment(url) == stripFragment(current) { return .allow }
            switch url.scheme?.lowercased() {
            case "http", "https": return isLocalHost(url.host(percentEncoded: false)) ? .drop : .openExternally
            case "mailto": return .openExternally
            default: return .drop
            }
        }

        private func stripFragment(_ u: URL) -> String {
            guard var c = URLComponents(url: u, resolvingAgainstBaseURL: false) else { return u.absoluteString }
            c.fragment = nil
            return c.string ?? u.absoluteString
        }
    }

    // MARK: spark-cloud-img 协议

    static let imageScheme = "spark-cloud-img"

    struct ImageRequest: Equatable {
        let path: String
        let mime: String
    }

    static func mime(forExtension ext: String) -> String? {
        switch ext.lowercased() {
        case "png": return "image/png"
        case "jpg", "jpeg": return "image/jpeg"
        case "gif": return "image/gif"
        case "webp": return "image/webp"
        default: return nil
        }
    }

    /// spark-cloud-img:///<公共库路径>（每段百分号编码，只解一次）→ 路径和类型。不合规返回 nil（回 404）
    static func imageRequest(_ url: URL) -> ImageRequest? {
        guard url.scheme?.lowercased() == imageScheme,
              let c = URLComponents(url: url, resolvingAgainstBaseURL: false),
              (c.host ?? "").isEmpty, c.user == nil, c.password == nil, c.port == nil, c.query == nil, c.fragment == nil,
              c.percentEncodedPath.hasPrefix("/"),
              let decoded = String(c.percentEncodedPath.dropFirst()).removingPercentEncoding,
              CloudPath.valid(decoded) else { return nil }
        let ext = (decoded as NSString).pathExtension.lowercased()
        guard CloudPath.imageExtensions.contains(ext), let mime = mime(forExtension: ext) else { return nil }
        return ImageRequest(path: decoded, mime: mime)
    }

    // MARK: 渲染请求

    static let renderMaxBytes = 2 * 1024 * 1024
    static let renderPath = "read/api/cloud/render"

    /// POST 给本机服务的请求体；超过 2 MB 返回 nil（本机服务也会拒）
    static func renderBody(markdown: String, path: String) -> Data? {
        guard let d = try? JSONSerialization.data(withJSONObject: ["markdown": markdown, "path": path]), d.count <= renderMaxBytes else { return nil }
        return d
    }

    /// 文章开头 frontmatter 里的 url：只收 http/https、非本机地址。没有返回 nil
    static func sourceURL(markdown: String) -> URL? {
        let lines = markdown.split(separator: "\n", maxSplits: 80, omittingEmptySubsequences: false)
        guard lines.first?.trimmingCharacters(in: .whitespaces) == "---" else { return nil }
        for line in lines.dropFirst() {
            let s = line.trimmingCharacters(in: .whitespaces)
            if s == "---" { break }
            guard s.lowercased().hasPrefix("url:") else { continue }
            var v = s.dropFirst(4).trimmingCharacters(in: .whitespaces)
            if v.count >= 2, let f = v.first, f == v.last, f == "\"" || f == "'" { v = String(v.dropFirst().dropLast()) }
            guard let u = URL(string: v), ["http", "https"].contains(u.scheme?.lowercased() ?? ""),
                  !isLocalHost(u.host(percentEncoded: false)) else { return nil }
            return u
        }
        return nil
    }

    // MARK: 文案

    static func emptyLatest(noFollows: Bool) -> String {
        noFollows ? "还没有关注的订阅。到「关注」里打开几个。" : "关注的订阅还没有新内容"
    }

    static let keychainLockedHelp = "钥匙串这次读不了（可能没有授权，或者刚解锁）。点「再试一次」；还是不行，请打开「钥匙串访问」，删除名为 spark.cloud.token 的条目，再重新登录。也可以直接换服务器、重新登录。"

    // MARK: 登录表单状态

    /// 登录卡片上的表单。密码不管登录成败都清空（保险箱出过「输错后旧字残留」的事故）
    struct AuthForm: Equatable {
        enum Mode: Equatable { case login, register }
        var mode: Mode = .login
        var invite = ""
        var email = ""
        var password = ""
        var busy = false
        var error: String?

        var canSubmit: Bool {
            !busy && !email.trimmingCharacters(in: .whitespaces).isEmpty && !password.isEmpty
                && (mode == .login || !invite.trimmingCharacters(in: .whitespaces).isEmpty)
        }

        /// 本地能先查的问题（注册：密码至少 10 个字符）
        var localProblem: String? { mode == .register ? CloudPassword.problem(password) : nil }

        /// 点按钮：开始。已经在进行中、不能提交返回 false
        mutating func begin() -> Bool {
            guard canSubmit else { return false }
            if let p = localProblem { error = p; password = ""; return false }   // 清空：再输不会接在看不见的旧字后面
            busy = true
            error = nil
            return true
        }

        /// 请求结束（成功、失败、取消都走这里）：清空密码；error 为 nil 表示成功
        mutating func finish(error: String?) {
            busy = false
            self.error = error
            password = ""
        }

        mutating func switchMode(_ m: Mode) {
            guard !busy, m != mode else { return }
            mode = m
            error = nil
            password = ""
        }
    }
}
