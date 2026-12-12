import Foundation
import WebKit

/// 文章「重新抓取正文」用网站登录的纯逻辑（不依赖 SwiftUI，供单元测试直接验证）。
/// 登录信息只存在登录窗口的 WKWebsiteDataStore.default() 里（这台 Mac 的 Spark），不写进笔记库、不进日志，
/// 只在重新抓取这个网站的文章时作为 Cookie 请求头带给原文的主机。
enum ArticleLogin {
    /// Cookie 的 domain 管不管这个主机：带前导点的（.substack.com）管它自己和所有子域名，
    /// 不带点的只管完全一样的主机。「evil-substack.com」不算 .substack.com 的子域名
    static func domainMatches(host: String, cookieDomain: String) -> Bool {
        let h = host.lowercased()
        let d = cookieDomain.lowercased()
        guard !h.isEmpty, !d.isEmpty else { return false }
        if d.hasPrefix(".") {
            let bare = String(d.dropFirst())
            return !bare.isEmpty && (h == bare || h.hasSuffix(d))
        }
        return h == d
    }

    /// 登录窗口里存的 Cookie 中，该带给这个链接的：域名对得上、路径对得上、没过期、Secure 的只给 https
    static func cookies(_ all: [HTTPCookie], for url: URL, now: Date = Date()) -> [HTTPCookie] {
        guard let host = url.host else { return [] }
        let path = url.path.isEmpty ? "/" : url.path
        let https = url.scheme?.lowercased() == "https"
        return all.filter { c in
            guard domainMatches(host: host, cookieDomain: c.domain) else { return false }
            if c.isSecure && !https { return false }
            if let end = c.expiresDate, end < now { return false }
            let cp = c.path.isEmpty ? "/" : c.path
            return cp == "/" || path == cp || path.hasPrefix(cp.hasSuffix("/") ? cp : cp + "/")
        }
    }

    /// 要加进请求的头：只有 Cookie 一项；没有该带的 Cookie 就是空的（Clipper.fetch 照旧抓）
    static func headers(for url: URL, cookies all: [HTTPCookie], now: Date = Date()) -> [String: String] {
        let picked = cookies(all, for: url, now: now)
        return picked.isEmpty ? [:] : HTTPCookie.requestHeaderFields(with: picked)
    }

    /// 登录窗口（WKWebsiteDataStore.default()）里存着的 Cookie
    @MainActor
    static func stored() async -> [HTTPCookie] {
        await WKWebsiteDataStore.default().httpCookieStore.allCookies()
    }

    /// 重新抓取没成时，这条错误是不是「登录了才能抓全」：只抓到节选、新正文比原来短很多、页面要订阅或登录、付费会员预告。
    /// 是的话弹窗里给「登录这个网站…」。错误文字是服务给的（clip_capture）或 Clipper.fetch 的，不含状态码
    static func offersLogin(afterError message: String) -> Bool {
        ["节选", "短很多", "订阅", "登录", "付费", "会员", "预告"].contains { message.contains($0) }
    }

    /// 登录窗口里粘贴的登录链接（网站发邮件登录时）：只收 http、https，要有主机名；别的写法（javascript:、file: 等）不收
    static func pastedURL(_ text: String) -> URL? {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let u = URL(string: t), ["http", "https"].contains(u.scheme?.lowercased() ?? ""), !(u.host ?? "").isEmpty else { return nil }
        return u
    }

    /// 抓好的文章交给 /read/api/clips/refetch 的 article：跟添加剪藏（ClipComposer.save）同一个写法，图片只交原地址，由电脑下载
    static func payload(_ a: Clipper.Article) -> [String: Any] {
        var article: [String: Any] = ["url": a.url, "title": a.title, "source": a.source, "published": a.published,
                                      "markdown": a.markdown, "images": a.images]
        if a.titleGuessed == true { article["titleGuessed"] = true }
        if a.imagesOnly == true { article["imagesOnly"] = true }
        if let at = a.publishedAt, !at.isEmpty { article["publishedAt"] = at }
        if let v = a.videoURL, !v.isEmpty {   // X 贴文的视频直链、时长（只存链接，不下载）
            article["videoUrl"] = v
        } else if a.videoLink == true {
            article["videoLink"] = true   // 没有 mp4 直链：只写标记，下载走 yt-dlp
        }
        if a.videoLink == true || !(a.videoURL ?? "").isEmpty {
            if let s = a.videoSeconds { article["videoSeconds"] = s }
            if a.videoGIF == true { article["videoGif"] = true }
        }
        return article
    }
}
