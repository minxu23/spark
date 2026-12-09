import Foundation

/// Mac 端 Spark Cloud 界面的纯逻辑（不依赖 SwiftUI、AppKit、WebKit，供单元测试直接验证）。
/// 联网、令牌、缓存在共用的 CloudClient.swift；这里只有：入口显不显示、阅读页的导航策略、
/// 图片协议的路径和类型检查、登录表单的状态、渲染请求体的大小检查、原文网址。
enum CloudLogic {
    /// 样例库模式下不显示「云端」一节（也就不会联网）
    static func entryVisible(fixtureOn: Bool) -> Bool { !fixtureOn }

    /// 上次停在「云端」的某一栏、这次是样例库模式：回到「最新」
    static func restore(_ place: Place, fixtureOn: Bool) -> Place {
        place.isCloud && !entryVisible(fixtureOn: fixtureOn) ? .latest : place
    }

    // MARK: 侧栏「云端」一节

    struct Row: Equatable {
        let title: String
        let tab: String
        let symbol: String
    }

    static let connectTitle = "连接 Spark Cloud…"

    /// 节里的行。没填服务器地址：只有「连接 Spark Cloud…」（点开是登录卡片）；填了地址：CloudKinds.tabs，
    /// 登录没登录都一样（没登录时点哪一栏都是登录卡片）
    static func sidebarRows(hasEndpoint: Bool, catalog: [CloudCatalogItem]) -> [Row] {
        guard hasEndpoint else { return [Row(title: connectTitle, tab: CloudKinds.defaultTab, symbol: "cloud")] }
        return CloudKinds.tabs(catalog).map { Row(title: $0.label, tab: $0.value, symbol: symbol(forTab: $0.value)) }
    }

    static func symbol(forTab tab: String) -> String {
        switch tab {
        case CloudKinds.starred: return "star"
        case CloudKinds.later: return "clock"
        case CloudKinds.square: return "square.grid.2x2"
        case CloudKinds.mine: return "person.crop.square"
        default:
            switch CloudKinds.kind(of: tab) {
            case "papers": return "doc.text"
            case "meetings": return "calendar"
            case "podcast": return "mic"
            case "track": return "dot.radiowaves.up.forward"
            case "reports": return "chart.bar.doc.horizontal"
            default: return "tray"
            }
        }
    }

    /// 栏名（不带「云端 · 」）。认不得的栏当默认栏
    static func tabTitle(_ tab: String) -> String {
        if let kind = CloudKinds.kind(of: tab) { return CloudKinds.label(kind) }
        let all = CloudKinds.tabs([])
        return (all.first { $0.value == tab } ?? all.first { $0.value == CloudKinds.defaultTab })?.label ?? ""
    }

    /// 菜单「前往」和 ⌘K 里的名字：「云端 · 论文」
    static func paletteTitle(_ row: Row) -> String { "云端 · " + row.title }

    enum Stage: Equatable {
        case gate       // 没填地址、没登录、登录过期：登录卡片
        case content    // 登录了：栏的内容
    }

    static func stage(hasEndpoint: Bool, loggedIn: Bool) -> Stage { hasEndpoint && loggedIn ? .content : .gate }

    enum TabBody: Equatable {
        case soon(String)           // 服务器还没有接口
        case kind(String)           // 种类栏：从最新里按订阅的种类挑（kind 是 CloudKinds.items 要的种类）
        case square                 // 广场：GET /square
        case mine                   // 私有区
    }

    /// 栏里放什么。存着的栏失效先按 CloudKinds.shown 回落。
    /// 广场：GET /square 回过 404（squareSupported == false）才是「还在做」；还没问过先当有
    static func tabBody(_ tab: String, catalog: [CloudCatalogItem], squareSupported: Bool? = nil) -> TabBody {
        let shown = CloudKinds.shown(tab, catalog: catalog)
        switch shown {
        case CloudKinds.starred: return .soon("星标还在做")
        case CloudKinds.later: return .soon("稍后再读还在做")
        case CloudKinds.square: return squareSupported == false ? .soon("广场还在做") : .square
        case CloudKinds.mine: return .mine
        default: return .kind(CloudKinds.kind(of: shown) ?? "papers")
        }
    }

    /// 「···」菜单要的账号信息（读 CloudSession，在 CloudModel 里取）
    struct Account: Equatable {
        var hasEndpoint = false
        var loggedIn = false
        var email = ""
        var expires: Date?
        var host = ""
        var nickname: CloudNickname = .unknown
    }

    /// 「···」菜单里昵称那一项。服务器没有昵称功能、还没问到：不显示
    static func nicknameMenuTitle(_ n: CloudNickname) -> String? {
        switch n {
        case .unknown, .unsupported: return nil
        case .unset: return "设置昵称…"
        case .named(let name): return "修改昵称（\(name)）…"
        }
    }

    // MARK: 我的（私有区）清单

    /// 文件按扩展名分类（不分大小写）。只有 markdown 走读取和渲染；图片、pdf、其他先只列出来
    enum FileKind: Equatable {
        case markdown, image, pdf, other

        static func of(_ path: String) -> FileKind {
            switch (path as NSString).pathExtension.lowercased() {
            case "md": return .markdown
            case "png", "jpg", "jpeg", "gif", "webp": return .image
            case "pdf": return .pdf
            default: return .other
            }
        }

        var symbol: String {
            switch self {
            case .markdown: return "doc.text"
            case .image: return "photo"
            case .pdf: return "doc.richtext"
            case .other: return "doc"
            }
        }
    }

    enum MineOpen: Equatable {
        case render                      // .md：读来交本机渲染
        case unsupported(name: String)   // 别的：不取、不渲染，右边写一句话和文件名
    }

    /// 点「我的」里的一个文件：只有 .md（不分大小写）走读取和渲染
    static func mineOpen(_ path: String) -> MineOpen {
        FileKind.of(path) == .markdown ? .render : .unsupported(name: (path as NSString).lastPathComponent)
    }

    static let unsupportedFileText = "这类文件还不能在这里打开"

    /// /private/tree 的文件清单排成文件夹和文件。文件夹在前、文件在后，各按名字排。只读，不写不删不传
    struct TreeNode: Identifiable, Equatable {
        let name: String
        let path: String
        var children: [TreeNode]?      // nil 是文件
        var id: String { path }

        static func build(_ paths: [String]) -> [TreeNode] {
            func level(_ entries: [[Substring]], prefix: String) -> [TreeNode] {
                var folders: [String: [[Substring]]] = [:]
                var files: [TreeNode] = []
                for parts in entries {
                    guard let first = parts.first else { continue }
                    if parts.count == 1 { files.append(TreeNode(name: String(first), path: prefix + first, children: nil)) }
                    else { folders[String(first), default: []].append(Array(parts.dropFirst())) }
                }
                let dirs = folders.keys.sorted().map { TreeNode(name: $0, path: prefix + $0, children: level(folders[$0]!, prefix: prefix + $0 + "/")) }
                return dirs + files.sorted { $0.name < $1.name }
            }
            return level(paths.map { $0.split(separator: "/").map { $0 } }, prefix: "")
        }

        /// GET /private/tree 的返回体 → 路径列表；格式不对返回空
        static func paths(_ body: Data) -> [String] {
            guard let o = try? JSONSerialization.jsonObject(with: body) as? [String: Any], let files = o["files"] as? [[String: Any]] else { return [] }
            return files.compactMap { $0["path"] as? String }.filter { CloudPath.valid($0) }
        }

        /// 清单里有没有这个文件（不含文件夹）
        static func isFile(_ path: String, in nodes: [TreeNode]) -> Bool {
            for n in nodes {
                if let kids = n.children { if isFile(path, in: kids) { return true } }
                else if n.path == path { return true }
            }
            return false
        }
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

    /// 播客小结文末「[整理稿](<../speech/…>) · [完整文字记录](<../transcripts/…>) · [原链接](…)」那行：
    /// 前两个是相对链接，云端阅读页点不开（页签在上面）。只留 http(s) 的原链接；没有原链接就连前面的分隔线一起去掉。
    /// 只认「分隔线 + 含相对链接的一行」，别的内容原样返回。
    static func trimEpisodeFooter(markdown: String) -> String {
        var lines = markdown.components(separatedBy: "\n")
        guard let last = lines.lastIndex(where: { !$0.trimmingCharacters(in: .whitespaces).isEmpty }),
              lines[last].contains("](<../") || lines[last].contains("](../"),
              let rule = lines[..<last].lastIndex(where: { !$0.trimmingCharacters(in: .whitespaces).isEmpty }),
              lines[rule].trimmingCharacters(in: .whitespaces) == "---" else { return markdown }
        if let r = lines[last].range(of: #"\[原链接\]\(https?://[^)\s]+\)"#, options: .regularExpression) {
            lines[last] = String(lines[last][r])
        } else {
            lines.removeSubrange(rule...last)
        }
        return lines.joined(separator: "\n")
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
        noFollows ? "还没有关注的订阅。到「管理关注」里打开几个。" : "这里还没有内容"
    }

    static let keychainLockedHelp = "钥匙串这次读不了（可能没有授权，或者刚解锁）。可以点「再试一次」；也可以直接在上面输入邮箱和密码登录，只是这次登录不存进钥匙串，退出 App 后要重新登录。想以后不再弹框：打开「钥匙串访问」，删除名为 spark.cloud.token 的条目。"

    // MARK: 种类栏挑不到内容时

    /// 种类栏自动往下取的页数上限（每页 50 条）。超过就停下，让人点「再往前找」
    static let autoPageLimit = 5

    enum KindFill: Equatable { case wait, catalogRetry, fetch, retry, stop }

    /// 种类栏一条都没挑到、最新还没取完时怎么办：目录取失败给重试目录；目录没到先等；上一页出错给重试；
    /// 自动取够了页数停下；否则再取一页
    static func kindFill(catalogLoaded: Bool, catalogFailed: Bool = false, failed: Bool, autoPages: Int) -> KindFill {
        if !catalogLoaded { return catalogFailed ? .catalogRetry : .wait }
        if failed { return .retry }
        return autoPages >= autoPageLimit ? .stop : .fetch
    }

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
