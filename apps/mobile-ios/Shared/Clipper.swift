import CryptoKit
import Foundation

/// 剪藏：把一篇网页文章（公众号、博客、新闻）存下来，正文转成 Markdown，图片下载到本地。
/// 分享扩展里当场抓（几秒），抓好的先放在 App Group 的 clips/ 里；主 App 回到前台时收进笔记库、写摘要（ClipInbox）。
/// 扩展里时间不够、没下完的图片，主 App 接着下。
enum Clipper {
    static let folder = "Spark/剪藏"
    static let attachments = "attachments"
    static let userAgent = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
    static let maxImages = 60
    static let maxImageBytes = 8 << 20
    /// 网页正文读到这么多还没完就不读了（电脑 core/papers.MAX_PAGE_BYTES 同值）。以前没有上限
    static let maxPageBytes = 20 << 20

    struct Article: Codable {
        var url: String
        var title: String
        var source: String          // 公众号名、站点名
        var published: String       // YYYY-MM-DD 或空
        var markdown: String        // 正文，图片写成 ![](attachments/xxx.jpg)
        var images: [String: String] // attachments/xxx.jpg -> 原图地址
        var titleGuessed: Bool? = nil   // 页面上没有真标题，是从正文猜的，写摘要时让模型起一个
        var imagesOnly: Bool? = nil     // 纯图片的文章（小绿书、小红书）：写摘要时把图给模型看
        // X 贴文带视频时：只存链接，不下载。videoURL 是最高码率 mp4 的直链（会过期），videoSeconds 是时长，videoGIF 是动图
        var videoURL: String? = nil
        var videoSeconds: Int? = nil
        var videoGIF: Bool? = nil
        /// 有视频但接口没给 mp4 直链（只有 m3u8、webm）：文件头写 video_link: true，下载交给 yt-dlp
        var videoLink: Bool? = nil
        var translateModel: String? = nil   // 译文是哪个模型写的（文件头 translate_model）
        var publishedAt: String? = nil  // 知道发表时刻时：ISO 8601 带时差（DocTime.iso）；只知道哪天的只有 published
        // 论文才有（Paper.headLines 写进文件头）：作者、arXiv 编号（不带版本号）、PDF 原件（attachments/<hash>.pdf）
        var authors: [String]? = nil
        var arxiv: String? = nil
        var pdf: String? = nil
    }

    /// 链接打开是一份 PDF（内容以 %PDF- 开头或 Content-Type 是 application/pdf）：不当网页解析，交给论文那一套（Papers.swift）
    /// 不带正文：分享扩展内存紧，不把 PDF 读进来；主 App 交给 PaperFetch 按带上限的下载再取
    struct PDFLink: LocalizedError {
        let url: URL
        var errorDescription: String? { "这个链接是一份 PDF，要存为论文" }
    }

    // MARK: 抓取

    /// headers：多带的请求头（Mac 重新抓取正文时带上登录过的网站的 Cookie，ArticleLogin）；不给就跟以前完全一样。
    /// 带了 Cookie 的请求不让系统再合并共用的 Cookie 库，跳到别的主机时把这些头去掉（SameHostRedirect）
    static func fetch(_ link: URL, headers: [String: String] = [:]) async throws -> Article {
        try NetGate.check()
        if XPost.isX(link), let a = try? await XPost.fetch(link) { return a }
        if XHS.isXHS(link) { return try await XHS.fetch(link) }
        // http 的链接先换成 https 打开、按 https 存（iOS 不让走不加密的连接）；https 连不上也不退回 http
        let url = ClipLink.secure(link)
        var req = URLRequest(url: url, timeoutInterval: 20)
        req.setValue(userAgent, forHTTPHeaderField: "User-Agent")
        req.setValue("zh-CN,zh;q=0.9,en;q=0.8", forHTTPHeaderField: "Accept-Language")
        for (name, value) in headers { req.setValue(value, forHTTPHeaderField: name) }
        if !headers.isEmpty { req.httpShouldHandleCookies = false }
        let redirectGuard = headers.isEmpty ? nil : SameHostRedirect(host: url.host ?? "", headerNames: Set(headers.keys))
        let bytes: URLSession.AsyncBytes, resp: URLResponse
        do {
            (bytes, resp) = try await URLSession.shared.bytes(for: req, delegate: redirectGuard)   // 先拿到响应头，再决定读不读正文
        } catch where ClipLink.insecureOnly(error, original: link, tried: url) {
            throw SparkError(ClipLink.insecureOnlyMessage)
        }
        let status = (resp as? HTTPURLResponse)?.statusCode ?? 0
        guard status < 400 else { bytes.task.cancel(); throw SparkError("网页打不开（HTTP \(status)）") }
        let final = resp.url ?? url
        // 是 PDF、或者声明的长度超过 PDF 上限：不读正文，交给论文那一套
        if resp.mimeType == "application/pdf" || resp.expectedContentLength > Int64(Paper.maxPDFBytes) {
            bytes.task.cancel()
            throw PDFLink(url: url)
        }
        var data = Data()
        for try await b in bytes {
            data.append(b)
            if data.count == 5, data.starts(with: Array("%PDF-".utf8)) { bytes.task.cancel(); throw PDFLink(url: url) }
            if data.count > maxPageBytes { bytes.task.cancel(); throw SparkError("网页超过 20MB，没抓") }
        }
        let html = String(decoding: data, as: UTF8.self)
        if html.contains("环境异常") && html.contains("完成验证") {
            throw SparkError("公众号要求验证，暂时抓不到正文，过一会儿再试")
        }
        var meta = metadata(html, url: final)
        var conv = HTMLToMarkdown(base: final)
        var md = container(html).map { conv.convert($0) } ?? ""
        var guessed = false
        if XPost.isX(url) {
            md = XPost.clean(md.replacingOccurrences(of: #"!\[\]\(IMG:\d+\)\n\n(?=[^\n]+\n\n\[@)"#, with: "", options: .regularExpression))
            let parsed = XPost.parseTitle(meta.title)
            if let a = parsed.author { meta.source = a }
            if let t = parsed.title { meta.title = t } else if parsed.author != nil {
                meta.title = XPost.guessTitle(metaContent(html, "og:description") ?? md)
                guessed = true
            }
        }
        // 纯图片的文章（公众号小绿书、小红书）：正文几乎没有字，图在页面的数据里。图存下来，文字用页面的简介
        if md.filter({ !$0.isWhitespace }).count < 50 {
            let pictures = pictureURLs(html, base: final)
            guard !pictures.isEmpty || !conv.images.isEmpty else {
                throw SparkError("没抓到正文（可能需要登录、付费，或者正文是视频）")
            }
            var parts = [ClipTidy.unescapeDescription(metaContent(html, "og:description") ?? ""), md].filter { !$0.isEmpty }
            let images: [String: String]
            (parts, images) = imagePost(parts, body: conv.images, pictures: pictures)
            return Article(url: url.absoluteString, title: meta.title, source: meta.source, published: meta.date,
                           markdown: parts.joined(separator: "\n\n"), images: images,
                           titleGuessed: guessed || meta.title.isEmpty ? true : nil, imagesOnly: true,
                           publishedAt: meta.at.isEmpty ? nil : meta.at)
        }
        var out = ClipTidy.clean(dropAds(md, shapes: conv.shapes), title: meta.title)
        var images: [String: String] = [:]
        // 同一张图的几个地址都换成最好的那个版本，存一份文件；正文里的每处引用都留着
        let best = ClipImages.canonical(conv.images)
        for (i, u) in best.enumerated() where out.contains("](IMG:\(i))") { images[localName(u)] = u.absoluteString }
        for (i, u) in best.enumerated() {
            out = out.replacingOccurrences(of: "](IMG:\(i))", with: "](\(localName(u)))")
        }
        return Article(url: url.absoluteString, title: meta.title, source: meta.source, published: meta.date, markdown: out, images: images,
                       titleGuessed: guessed ? true : nil, publishedAt: meta.at.isEmpty ? nil : meta.at)
    }

    /// 带了多余请求头（Cookie）的请求跳到别的主机：把这些头去掉，不把登录信息交给原文网站以外的地方
    final class SameHostRedirect: NSObject, URLSessionTaskDelegate {
        let host: String
        let headerNames: Set<String>
        init(host: String, headerNames: Set<String>) {
            self.host = host.lowercased()
            self.headerNames = Set(headerNames.map { $0.lowercased() })
        }
        func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                        newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
            var next = request
            if (next.url?.host ?? "").lowercased() != host || next.url?.scheme?.lowercased() != "https" {   // 换主机、或 https 降到 http：不带 Cookie
                for name in next.allHTTPHeaderFields?.keys.filter({ headerNames.contains($0.lowercased()) }) ?? [] {
                    next.setValue(nil, forHTTPHeaderField: name)
                }
            }
            completionHandler(next)
        }
    }

    /// 纯图片的文章：正文里的图（![](IMG:序号)）和页面数据里的图放在一起，同一张图（尺寸、格式不同的几个地址）只存一份、
    /// 挑最好的版本；正文里重复的那行去掉，页面数据里多出来的图接在后面。返回改好的几段和 images。
    /// 正文里的图文件名照旧按地址算（以前存的剪藏引用着这些名字）；只在页面数据里的图按 key 起名（ClipImages.stableName），
    /// 重新打开原文时地址的写法变了也对得上
    static func imagePost(_ parts: [String], body: [URL], pictures: [URL]) -> ([String], [String: String]) {
        let best = ClipImages.canonical(body + pictures)
        var parts = parts
        var images: [String: String] = [:]
        var seen = Set<String>()
        for (i, u) in best.prefix(body.count).enumerated() {
            images[localName(u)] = u.absoluteString
            seen.insert(ClipImages.key(u))
            parts = parts.map { $0.replacingOccurrences(of: "](IMG:\(i))", with: "](\(localName(u)))") }
        }
        parts = parts.map(ClipImages.dropRepeatedImages)
        for u in best.dropFirst(body.count) where images.count < maxImages && seen.insert(ClipImages.key(u)).inserted {
            images[ClipImages.stableName(u)] = u.absoluteString
            parts.append("![](\(ClipImages.stableName(u)))")
        }
        return (parts, images)
    }

    /// 公众号原图（尺寸段是 /0 或者没有）下不来、超过大小时退回去下的 /640 版本：页面上列的就是这种，
    /// 这一批改成优先下原图以前存的也是它，图不会因为挑了原图反而少了。别的图没有退路，返回 nil
    static func fallbackURL(_ u: URL) -> URL? {
        guard ClipImages.isWeChat((u.host ?? "").lowercased()), var c = URLComponents(url: u, resolvingAgainstBaseURL: false) else { return nil }
        var parts = c.path.split(separator: "/", omittingEmptySubsequences: true).map(String.init)
        guard parts.count >= 2 else { return nil }
        if parts.count == 2 { parts.append("640") } else if parts[2] == "0" { parts[2] = "640" } else { return nil }
        c.path = "/" + parts.joined(separator: "/")
        return c.url
    }

    /// 页面数据里的图片地址：公众号图片消息的 cdn_url、小红书的 urlDefault，都没有就用 og:image
    static func pictureURLs(_ html: String, base: URL) -> [URL] {
        var raw: [String] = []
        let ns = html as NSString
        for p in [#"cdn_url["']?\s*[:=]\s*["']([^"']+)["']"#, #""urlDefault"\s*:\s*"([^"]+)""#,
                  #"<meta[^>]+(?:property|name)=["']og:image["'][^>]*content=["']([^"']+)["']"#] {
            guard let re = try? NSRegularExpression(pattern: p, options: .caseInsensitive) else { continue }
            raw += re.matches(in: html, range: NSRange(location: 0, length: ns.length)).map { ns.substring(with: $0.range(at: 1)) }
            if !raw.isEmpty { break }
        }
        // 同一张图在页面数据里常出现好几次（尺寸、格式、转义不同）：认出是同一张，留最好的版本
        let urls = raw.compactMap { s -> URL? in
            let u = ClipImages.clean(s)
            return URL(string: u.hasPrefix("//") ? "https:" + u : u, relativeTo: base)?.absoluteURL
        }
        return ClipImages.unique(urls).prefix(maxImages).map { $0 }
    }

    // MARK: 广告图

    /// 公众号文章里常见的不是正文的图：引导关注的横幅、动图，二维码；文末「往期推荐」一节整个不要。认出来就不收。
    /// shapes：每张图的高宽比（0 = 不知道）和是不是动图，来自公众号 img 上的 data-ratio、wx_fmt
    static func dropAds(_ md: String, shapes: [Int: HTMLToMarkdown.Shape]) -> String {
        var blocks = md.components(separatedBy: "\n\n")
        func imageIndex(_ b: String) -> Int? {
            Clipper.first(#"^!\[\]\(IMG:(\d+)\)$"#, b.trimmingCharacters(in: .whitespacesAndNewlines)).flatMap(Int.init)
        }
        func isPromo(_ b: String) -> Bool {
            let t = b.replacingOccurrences(of: "*", with: "").trimmingCharacters(in: .whitespacesAndNewlines)
            return !t.isEmpty && t.count <= 40 && t.range(of: promo, options: .regularExpression) != nil
        }
        let textIdx = blocks.indices.filter { imageIndex(blocks[$0]) == nil && !blocks[$0].trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
        let firstText = textIdx.first ?? 0, lastText = textIdx.last ?? blocks.count
        // 文末「往期推荐」「推荐阅读」之后的图都是别的文章的配图
        let tail = blocks.indices.first { i in
            let t = blocks[i].replacingOccurrences(of: #"[*#\s\-—]"#, with: "", options: .regularExpression)
            return t.range(of: #"^(往期推荐|往期回顾|推荐阅读|相关阅读|热门推荐|精选推荐|END)$"#, options: .regularExpression) != nil
        } ?? blocks.count
        var drop = Set<Int>()
        for (i, b) in blocks.enumerated() {
            guard let n = imageIndex(b) else { continue }
            let s = shapes[n] ?? .init(ratio: 0, gif: false)
            let edge = i < firstText || i > lastText            // 正文开始之前、结束之后
            let wide = s.ratio > 0 && s.ratio < (edge ? 0.45 : 0.3)   // 扁长条
            let gif = s.gif && (s.ratio == 0 || s.ratio < 0.8)  // 「点击关注」一类的动图
            let qr = i > lastText && s.ratio > 0.8 && s.ratio < 1.25   // 正文后面的方图：多半是二维码
            let near = [i - 1, i + 1].filter { blocks.indices.contains($0) && imageIndex(blocks[$0]) == nil }
            let promoNear = near.filter { isPromo(blocks[$0]) }
            if wide || gif || qr || !promoNear.isEmpty {
                drop.insert(i)
                drop.formUnion(promoNear)                        // 紧挨着的「长按识别二维码关注」一起去掉
            }
        }
        // 「往期推荐」那一节（标题、别的文章的链接和配图）整个不要
        drop.formUnion(tail..<blocks.count)
        blocks = blocks.enumerated().filter { !drop.contains($0.offset) }.map(\.element)
        return blocks.joined(separator: "\n\n")
    }

    /// 引导关注、转发的话。只认这些说法，图注里出现「值得关注」这类词不算
    private static let promo = "点击上方|点击下方|点击蓝字|蓝字关注|关注我们|关注公众号|加个?关注|扫码|扫描二维码|长按识别|长按二维码|识别二维码|识别图中|设为星标|标星|置顶公众号|点个在看|点亮在看|点赞在看|分享给朋友|商务合作|投稿邮箱|赞赏|加群|进群|添加微信|微信号"

    /// 图片的本地文件名：attachments/<原地址的 sha1 前 16 位>.<扩展名>
    static func localName(_ u: URL) -> String {
        let hash = Insecure.SHA1.hash(data: Data(u.absoluteString.utf8)).map { String(format: "%02x", $0) }.joined().prefix(16)
        var ext = (URLComponents(url: u, resolvingAgainstBaseURL: false)?.queryItems?.first { $0.name == "wx_fmt" }?.value ?? u.pathExtension).lowercased()
        if ext == "jpeg" { ext = "jpg" }
        if !["jpg", "png", "gif", "webp"].contains(ext) { ext = "jpg" }
        return "\(attachments)/\(hash).\(ext)"
    }

    /// 把还没下的图片下到 dir 下（dir/attachments/xxx.jpg）。deadline 到了就停，没下完的下次接着下。
    /// 公众号原图下不来或太大时退回去下 /640（fallbackURL），文件名不变
    @discardableResult
    static func downloadImages(_ images: [String: String], into dir: URL, deadline: Date = .distantFuture) async -> Int {
        if NetGate.blocked { return 0 }
        let fm = FileManager.default
        try? fm.createDirectory(at: dir.appending(path: attachments), withIntermediateDirectories: true)
        let todo = images.filter { !fm.fileExists(atPath: dir.appending(path: $0.key).path) }.sorted { $0.key < $1.key }
        var done = 0
        await withTaskGroup(of: Bool.self) { group in
            var it = todo.makeIterator()
            func add() -> Bool {
                guard Date() < deadline, let (name, remote) = it.next(), let u = URL(string: remote) else { return false }
                group.addTask {
                    for v in [u, fallbackURL(u)].compactMap({ $0 }) {
                        // http 的图走 https 下（iOS 不让走不加密的连接）；文件名还按原地址算
                        var req = URLRequest(url: ClipLink.secure(v), timeoutInterval: 20)
                        req.setValue(userAgent, forHTTPHeaderField: "User-Agent")
                        guard let (data, resp) = try? await URLSession.shared.data(for: req),
                              (resp as? HTTPURLResponse)?.statusCode ?? 0 < 400, !data.isEmpty, data.count <= maxImageBytes,
                              (resp.mimeType ?? "image/").hasPrefix("image/") else { continue }
                        return (try? data.write(to: dir.appending(path: name), options: .atomic)) != nil
                    }
                    return false
                }
                return true
            }
            for _ in 0..<4 where add() {}
            while let ok = await group.next() {
                if ok { done += 1 }
                _ = add()
            }
        }
        return done
    }

    /// 下好的图里字节一样、确实是同一张的只留一张，正文里的引用改成留下的那张（规则见 ClipImages.mergeIdentical）。没下的图不动
    static func mergeDownloaded(_ a: Article, dir: URL) -> Article {
        var digests: [String: String] = [:]
        for name in a.images.keys {
            guard let data = try? Data(contentsOf: dir.appending(path: name)), !data.isEmpty else { continue }
            digests[name] = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        }
        let merged = ClipImages.mergeIdentical(markdown: a.markdown, images: a.images, digests: digests, imagePost: a.imagesOnly == true)
        // 再把看起来一样的（换了 id、分辨率的重复上传）合并（规则见 ClipImages.mergeLookalikes）
        var looks: [String: ClipImages.Look] = [:]
        for name in merged.images.keys {
            if let data = try? Data(contentsOf: dir.appending(path: name)), let l = ClipImages.look(data) { looks[name] = l }
        }
        let same = ClipImages.mergeLookalikes(markdown: merged.markdown, images: merged.images, looks: looks)
        var out = a
        out.markdown = same.markdown
        out.images = same.images
        return out
    }

    // MARK: 页面信息

    private static func metaContent(_ html: String, _ key: String) -> String? {
        let k = NSRegularExpression.escapedPattern(for: key)
        for p in ["<meta[^>]+(?:property|name)=[\"']\(k)[\"'][^>]*content=[\"']([^\"']*)[\"']",
                  "<meta[^>]+content=[\"']([^\"']*)[\"'][^>]*(?:property|name)=[\"']\(k)[\"']"] {
            if let v = first(p, html), !v.isEmpty { return HTMLToMarkdown.decodeEntities(v) }
        }
        return nil
    }

    static func first(_ pattern: String, _ s: String) -> String? {
        guard let re = try? NSRegularExpression(pattern: pattern, options: [.caseInsensitive]),
              let m = re.firstMatch(in: s, range: NSRange(location: 0, length: (s as NSString).length)),
              m.numberOfRanges > 1, m.range(at: 1).location != NSNotFound else { return nil }
        return (s as NSString).substring(with: m.range(at: 1))
    }

    /// date：发表那天（YYYY-MM-DD，本机时区）；at：知道发表时刻时的 ISO 8601（DocTime.iso），只知道哪天时是空串
    static func metadata(_ html: String, url: URL) -> (title: String, source: String, date: String, at: String) {
        var title = metaContent(html, "og:title") ?? metaContent(html, "twitter:title")
            ?? first("<title[^>]*>([^<]+)</title>", html).map(HTMLToMarkdown.decodeEntities) ?? ""
        title = title.trimmingCharacters(in: .whitespacesAndNewlines)
        // 公众号：作者在 js_name 里，发布时间是 var ct = "秒数"
        var source = first(#"id="js_name"[^>]*>\s*([^<]+?)\s*<"#, html).map(HTMLToMarkdown.decodeEntities)
            ?? first(#"var nickname\s*=\s*htmlDecode\("([^"]+)"\)"#, html)
            ?? metaContent(html, "og:site_name") ?? metaContent(html, "author") ?? ""
        source = source.trimmingCharacters(in: .whitespacesAndNewlines)
        if source.isEmpty || source == "微信公众平台" { source = url.host()?.replacingOccurrences(of: "www.", with: "") ?? "" }
        var when: DocTime.When?
        // 10 位是秒、13 位是毫秒（前后不能再连着数字）；时刻不在合理范围的不要（DocTime.fromEpoch）
        if let ct = first(#"var ct\s*=\s*"(\d{13}|\d{10})""#, html) ?? first(#""create_time"\s*:\s*"?(\d{13}|\d{10})(?!\d)"#, html),
           let secs = TimeInterval(ct), let t = DocTime.fromEpoch(secs) {
            when = .at(t)
        } else if let iso = metaContent(html, "article:published_time") ?? first(#"<time[^>]+datetime="([^"]+)""#, html) {
            // 带时差的 ISO 记到时刻；不带时差的只取日期（不知道是哪个时区的）
            when = DocTime.parse(iso)
        }
        let at = DocTime.date(when).map { DocTime.iso($0) } ?? ""
        return (title.isEmpty ? (url.host() ?? "未命名") : title, source, when.map { DocTime.day($0) } ?? "", at)
    }

    nonisolated(unsafe) static let day: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withFullDate, .withDashSeparatorInDate]
        f.timeZone = .current
        return f
    }()

    /// 正文所在的那段 HTML：公众号是 #js_content，别的网站找 <article>、<main>，都没有就整个 <body>
    static func container(_ html: String) -> String? {
        let ns = html as NSString
        for p in [#"<div[^>]+id="js_content"[^>]*>"#, #"<div[^>]+id="img-content"[^>]*>"#, "<article[\\s>]", "<main[\\s>]", "<body[\\s>]"] {
            guard let re = try? NSRegularExpression(pattern: p, options: .caseInsensitive),
                  let m = re.firstMatch(in: html, range: NSRange(location: 0, length: ns.length)) else { continue }
            let tag = first("^<([a-zA-Z]+)", ns.substring(with: m.range))?.lowercased() ?? "div"
            if let end = matchingClose(ns, tag: tag, from: m.range.location + m.range.length) {
                return ns.substring(with: NSRange(location: m.range.location, length: end - m.range.location))
            }
            return ns.substring(from: m.range.location)
        }
        return nil
    }

    /// <table> 对应的 </table> 结束的位置（HTMLToMarkdown 认简单表格用）
    static func tableClose(_ ns: NSString, from: Int) -> Int? { matchingClose(ns, tag: "table", from: from) }

    /// 从 from 开始数同名标签的开合，找到对应的结束标签，返回它结束的位置
    private static func matchingClose(_ ns: NSString, tag: String, from: Int) -> Int? {
        guard let re = try? NSRegularExpression(pattern: "<(/?)\(tag)(?=[\\s>/])[^>]*>", options: .caseInsensitive) else { return nil }
        var depth = 1
        for m in re.matches(in: ns as String, range: NSRange(location: from, length: ns.length - from)) {
            let closing = m.range(at: 1).length > 0
            let selfClosing = ns.substring(with: m.range).hasSuffix("/>")
            if closing { depth -= 1 } else if !selfClosing { depth += 1 }
            if depth == 0 { return m.range.location + m.range.length }
        }
        return nil
    }
}

/// 够用的 HTML → Markdown：段落、标题、加粗、列表、引用、代码、链接、图片。
/// 样式、脚本、表单一概丢掉；图片先写成 ![](IMG:序号)，地址收在 images 里。
struct HTMLToMarkdown {
    let base: URL
    private(set) var images: [URL] = []
    /// 每张图的形状（序号 → 高宽比、是不是动图），认广告图用
    private(set) var shapes: [Int: Shape] = [:]
    struct Shape { let ratio: Double; let gif: Bool }
    private var out = ""
    private var skipDepth = 0
    private var skipTag = ""
    private var pre = 0
    private var listStack: [String] = []
    private var linkStarts: [(Int, String)] = []
    private var quoteStarts: [Int] = []
    /// 简单表格（格子里只有文字、行内格式）写成 Markdown 表格；别的表格（排版用的）照旧一格一段（同 core/html_markdown）
    private var simpleTables: Set<Int> = []
    private var tableStack: [Bool] = []
    private var cells = 0
    private var headerDone = false
    private var pos = 0
    private var codeStart = -1
    private var mdTable: Bool { tableStack.last ?? false }

    /// Markdown 表格的一行收尾（</tr>，或者省略了 </tr> 时下一个 <tr>、</table>）；第一行后面加分隔行
    private mutating func endRow() {
        if cells > 0 {
            while out.hasSuffix(" ") { out.removeLast() }
            out += " |\n"
            if !headerDone { out += "|" + String(repeating: " --- |", count: cells) + "\n"; headerDone = true }
        }
        cells = 0
    }

    init(base: URL) { self.base = base }

    /// 简单表格的 <table> 起点（UTF-16 位置）：里面没有段落、图片、列表、嵌套表格这类块
    private static func simpleTables(_ ns: NSString) -> Set<Int> {
        guard let open = try? NSRegularExpression(pattern: "<table(?=[\\s>/])[^>]*>", options: .caseInsensitive),
              let blocky = try? NSRegularExpression(
                pattern: "<(?:p|div|ul|ol|li|img|table|pre|h[1-6]|blockquote|figure|section|article)(?=[\\s>/])",
                options: .caseInsensitive) else { return [] }
        var out: Set<Int> = []
        for m in open.matches(in: ns as String, range: NSRange(location: 0, length: ns.length)) {
            let start = m.range.location + m.range.length
            guard let end = Clipper.tableClose(ns, from: start) else { continue }
            if blocky.firstMatch(in: ns as String, range: NSRange(location: start, length: end - start)) == nil {
                out.insert(m.range.location)
            }
        }
        return out
    }

    private static let blockTags: Set<String> = ["p", "div", "section", "article", "header", "footer", "figure", "figcaption",
                                                 "table", "tr", "ul", "ol", "dl", "dd", "dt", "center", "main", "aside", "h1", "h2",
                                                 "h3", "h4", "h5", "h6", "blockquote", "pre", "hr", "li"]
    private static let skipTags: Set<String> = ["script", "style", "noscript", "svg", "iframe", "form", "button", "select",
                                                "textarea", "template", "nav", "mpprofile", "mp-common-profile", "qqmusic", "mpvoice"]

    mutating func convert(_ html: String) -> String {
        let ns = html as NSString
        guard let re = try? NSRegularExpression(pattern: "<!--[\\s\\S]*?-->|<(/?)([a-zA-Z][a-zA-Z0-9-]*)([^>]*)>") else { return "" }
        simpleTables = Self.simpleTables(ns)
        var last = 0
        for m in re.matches(in: html, range: NSRange(location: 0, length: ns.length)) {
            text(ns.substring(with: NSRange(location: last, length: m.range.location - last)))
            last = m.range.location + m.range.length
            guard m.range(at: 2).location != NSNotFound else { continue }   // 注释
            pos = m.range.location
            let closing = m.range(at: 1).length > 0
            let name = ns.substring(with: m.range(at: 2)).lowercased()
            let attrs = ns.substring(with: m.range(at: 3))
            tag(name, closing: closing, attrs: attrs)
        }
        text(ns.substring(from: last))
        return Self.tidy(out)
    }

    private mutating func text(_ raw: String) {
        guard skipDepth == 0, !raw.isEmpty else { return }
        let t = Self.decodeEntities(raw)
        if pre > 0 { out += t; return }
        var s = t.replacingOccurrences(of: #"\s+"#, with: " ", options: .regularExpression)
        if mdTable { s = s.replacingOccurrences(of: "|", with: "\\|") }
        if out.hasSuffix("\n") || out.hasSuffix(" ") || out.isEmpty { s = String(s.drop { $0 == " " }) }
        out += s
    }

    private mutating func block() {
        guard !out.isEmpty else { return }
        if mdTable {   // 表格里的段落、换行都并成一个空格：表格一行就是一行
            if !out.hasSuffix(" ") && !out.hasSuffix("\n") { out += " " }
            return
        }
        while out.hasSuffix(" ") { out.removeLast() }
        if !out.hasSuffix("\n\n") { out += out.hasSuffix("\n") ? "\n" : "\n\n" }
    }

    private static func attr(_ name: String, _ attrs: String) -> String? {
        Clipper.first("\(name)\\s*=\\s*\"([^\"]*)\"", attrs) ?? Clipper.first("\(name)\\s*=\\s*'([^']*)'", attrs)
            // 压缩过的网页属性值常不带引号：href=#x、src=a.jpg
            ?? Clipper.first("(?:^|\\s)\(name)\\s*=\\s*([^\\s\"'>]+)", attrs)
    }

    /// srcset 里最大的一张（w 或 x 数最大；没写数的算 1，同大取靠前的）。地址里常有逗号（Substack 的 CDN），
    /// 候选之间是「逗号加空白」，只在这种逗号处切。没有候选返回 nil
    static func bestSrcset(_ srcset: String) -> String? {
        var best: String?
        var bestN = 0.0
        let text = decodeEntities(srcset).trimmingCharacters(in: .whitespacesAndNewlines)
        for cand in text.replacingOccurrences(of: #",\s+"#, with: "\u{1}", options: .regularExpression).components(separatedBy: "\u{1}") {
            let parts = cand.split(whereSeparator: { $0.isWhitespace }).map(String.init)
            guard let url = parts.first, !url.hasPrefix("data:") else { continue }
            var n = 1.0
            if parts.count > 1, let last = parts[1].last, last == "w" || last == "x", let v = Double(parts[1].dropLast()) { n = v }
            if best == nil || n > bestN { best = url; bestN = n }
        }
        return best
    }

    /// 标题后面跳到本节的小锚点（「#」「¶」「§」「🔗」），不是正文
    private static let anchorGlyphs: Set<String> = ["#", "¶", "§", "🔗", "#️⃣"]

    private mutating func tag(_ name: String, closing: Bool, attrs: String) {
        if skipDepth > 0 {
            if name == skipTag { skipDepth += closing ? -1 : 1 }
            return
        }
        if Self.skipTags.contains(name), !closing, !attrs.hasSuffix("/") {
            skipTag = name; skipDepth = 1
            return
        }
        // 公众号里隐藏的元素（比如原文链接的占位）
        if !closing, attrs.contains("display: none") || attrs.contains("display:none"), Self.blockTags.contains(name) || name == "span" {
            // 只跳过不含图片的隐藏块太麻烦，整块跳过
            skipTag = name; skipDepth = 1
            return
        }
        // 作者栏（头像、名字、认证）不是正文：华为浏览器的 hwb-news__source，各家常见的 avatar、byline
        if !closing, name != "img", let cls = Self.attr("class", attrs),
           cls.range(of: #"(?i)(avatar|byline|author-info|author-card|news__source)"#, options: .regularExpression) != nil {
            skipTag = name; skipDepth = 1
            return
        }
        // 懒加载的图放在 <div data-src="…"> 上，不是 <img>（华为浏览器的 hwb-news__image 等）
        if !closing, name != "img", let ds = Self.attr("data-src", attrs), ds.hasPrefix("http"),
           let cls = Self.attr("class", attrs), cls.range(of: #"(?i)(image|img|picture|photo)"#, options: .regularExpression) != nil {
            tag("img", closing: false, attrs: attrs)
            if Self.blockTags.contains(name) { block() }
            return
        }
        if name == "table" {
            if closing {
                if mdTable { endRow() }
                _ = tableStack.popLast()
                block()
            } else {
                block()
                tableStack.append(simpleTables.contains(pos))
                cells = 0; headerDone = false
            }
            return
        }
        if mdTable {
            if name == "tr" {
                endRow()
                if !closing && !out.isEmpty && !out.hasSuffix("\n") { out += "\n" }
                return
            }
            if name == "td" || name == "th" {
                if !closing {
                    while out.hasSuffix(" ") { out.removeLast() }
                    out += cells == 0 ? "| " : " | "
                    cells += 1
                }
                return
            }
        }
        switch name {
        case "br":
            out += pre > 0 ? "\n" : (mdTable ? " " : "  \n")
        case "code":
            // 行内代码；<pre> 里的 <code> 不加；空的 <code></code> 什么都不留（位置按 UTF-16 数：out.count 每次从头数字形簇，长页面很慢）
            if pre == 0 {
                if !closing {
                    out += "`"; codeStart = out.utf16.count
                } else if codeStart == out.utf16.count {
                    out.removeLast(); codeStart = -1
                } else {
                    out += "`"; codeStart = -1
                }
            }
        case "hr":
            block(); out += "---"; block()
        case "img":
            // 懒加载的占位 src（data:）：真图在 srcset 里，取最大的那一张（电脑 html_markdown._best_srcset 同）。没有 src 的 <img> 照旧不收
            var picked = Self.attr("data-src", attrs) ?? Self.attr("src", attrs)
            if let p = picked, p.hasPrefix("data:") { picked = Self.bestSrcset(Self.attr("srcset", attrs).flatMap { $0.isEmpty ? nil : $0 } ?? Self.attr("data-srcset", attrs) ?? "") }
            guard !closing, let src = picked,
                  !src.hasPrefix("data:"), let u = URL(string: Self.decodeEntities(src), relativeTo: base)?.absoluteURL,
                  ["http", "https"].contains(u.scheme ?? "") else { return }
            // 很小的图（分隔线、图标）不要
            if let w = Self.attr("data-w", attrs) ?? Self.attr("width", attrs), let n = Int(w), n < 60 { return }
            guard images.count < Clipper.maxImages else { return }
            if let i = images.firstIndex(of: u) { block(); out += "![](IMG:\(i))"; block(); return }
            images.append(u)
            var ratio = Self.attr("data-ratio", attrs).flatMap(Double.init) ?? 0
            if ratio == 0, let w = Self.attr("data-w", attrs).flatMap(Double.init), let h = Self.attr("data-h", attrs).flatMap(Double.init), w > 0 {
                ratio = h / w
            }
            let fmt = (URLComponents(url: u, resolvingAgainstBaseURL: false)?.queryItems?.first { $0.name == "wx_fmt" }?.value ?? u.pathExtension).lowercased()
            shapes[images.count - 1] = Shape(ratio: ratio, gif: fmt == "gif" || Self.attr("data-type", attrs) == "gif")
            block(); out += "![](IMG:\(images.count - 1))"; block()
        case "h1", "h2", "h3", "h4", "h5", "h6":
            block()
            if !closing { out += name <= "h2" ? "## " : "### " }
        case "strong", "b":
            out += "**"
        case "pre":
            block()
            if closing { pre = max(0, pre - 1); out += "\n```"; block() } else { pre += 1; out += "```\n" }
        case "ul", "ol":
            if closing { _ = listStack.popLast() } else { listStack.append(name) }
            block()
        case "li":
            if closing { return }
            if !out.hasSuffix("\n") && !out.isEmpty { out += "\n" }
            out += String(repeating: "  ", count: max(0, listStack.count - 1)) + (listStack.last == "ol" ? "1. " : "- ")
        case "blockquote":
            block()
            if closing, let start = quoteStarts.popLast(), start <= out.count {
                let idx = out.index(out.startIndex, offsetBy: start)
                let inner = out[idx...].trimmingCharacters(in: .whitespacesAndNewlines)
                out = String(out[..<idx]) + inner.split(separator: "\n", omittingEmptySubsequences: false).map { "> " + $0 }.joined(separator: "\n")
                block()
            } else if !closing {
                quoteStarts.append(out.count)
            }
        case "a":
            if closing, let (start, href) = linkStarts.popLast(), start <= out.count {
                let idx = out.index(out.startIndex, offsetBy: start)
                let label = out[idx...].trimmingCharacters(in: .whitespaces)
                if Self.anchorGlyphs.contains(label), href.isEmpty || href.contains("#") {
                    out = String(out[..<idx])
                } else if !href.isEmpty, !label.isEmpty, !label.contains("!["), !label.contains("\n"), label != href {
                    out = String(out[..<idx]) + "[\(label)](\(href))"
                }
            } else if !closing {
                let raw = Self.attr("href", attrs).map(Self.decodeEntities) ?? ""
                // 不是网页地址的（javascript:、mailto:）只留文字
                let u = raw.isEmpty ? nil : URL(string: raw, relativeTo: base)?.absoluteURL
                let href = u.flatMap { ["http", "https"].contains($0.scheme ?? "") ? $0.absoluteString : nil } ?? (raw.hasPrefix("#") ? raw : "")
                linkStarts.append((out.count, href))
            }
        case "td", "th":
            if !closing, !out.hasSuffix("\n") { out += "　" }
        default:
            if Self.blockTags.contains(name) { block() }
        }
    }

    /// 收拾一下：去掉空的加粗、行首行尾空白、多余空行
    static func tidy(_ s: String) -> String {
        var t = s
        var lines: [String] = []
        var inCode = false
        for raw in t.split(separator: "\n", omittingEmptySubsequences: false) {
            var line = String(raw)
            if line.hasPrefix("```") { inCode.toggle() }
            if !inCode {
                line = pairBold(line)
                let hard = line.hasSuffix("  ")
                line = line.trimmingCharacters(in: .whitespaces)
                if line == "**" || line == ">" { line = "" }
                if hard, !line.isEmpty { line += "  " }
            }
            lines.append(line)
        }
        t = lines.joined(separator: "\n")
        // 空的标题行；跨了换行的加粗（「**上半句\n\n下半句**」）接成一行
        t = t.replacingOccurrences(of: #"(?m)^#{1,6}[ \t]*$"#, with: "", options: .regularExpression)
        for _ in 0..<3 {
            // 下一行是列表项、标题、引用时不接：「- **A** x\n- **B** y」里 A 的收尾和 B 的开头不是一对
            t = t.replacingOccurrences(of: #"\*\*([^*\n]+)\n+(?![-*+] |\d{1,3}[.)] |#|>)([^*\n]+)\*\*"#, with: "**$1 $2**", options: .regularExpression)
        }
        t = t.replacingOccurrences(of: #"\n{3,}"#, with: "\n\n", options: .regularExpression)
        return t.trimmingCharacters(in: .whitespacesAndNewlines) + "\n"
    }

    /// 一行里的加粗按顺序两两配对：空的加粗去掉；「** 文字 **」里的空格挪到加粗外面，
    /// 不然「A <b>memory store </b>is」会粘成「**memory store**is」。配不成对的（跨行的加粗）不动
    static func pairBold(_ line: String) -> String {
        let parts = line.components(separatedBy: "**")
        guard parts.count >= 3, parts.count % 2 == 1 else { return line }
        var out = parts[0]
        for i in stride(from: 1, to: parts.count, by: 2) {
            let inner = parts[i]
            let core = inner.trimmingCharacters(in: .whitespaces)
            if core.isEmpty {
                out += inner
            } else {
                let lead = String(inner.prefix { $0 == " " || $0 == "\t" })
                let trail = String(inner.reversed().prefix { $0 == " " || $0 == "\t" })
                out += lead + "**" + core + "**" + trail
            }
            out += parts[i + 1]
        }
        return out.replacingOccurrences(of: #"(?<=\S)[ \t]{2,}(?=\S)"#, with: " ", options: .regularExpression)
    }

    static func decodeEntities(_ s: String) -> String {
        guard s.contains("&") else { return s }
        let named = ["&nbsp;": " ", "&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": "\"", "&#39;": "'", "&apos;": "'",
                     "&ldquo;": "“", "&rdquo;": "”", "&lsquo;": "‘", "&rsquo;": "’", "&mdash;": "—", "&hellip;": "…", "&middot;": "·"]
        var out = s
        for (k, v) in named where out.contains(k) { out = out.replacingOccurrences(of: k, with: v) }
        guard out.contains("&#") , let re = try? NSRegularExpression(pattern: "&#(x?)([0-9a-fA-F]+);") else { return out }
        let ns = out as NSString
        var result = "", last = 0
        for m in re.matches(in: out, range: NSRange(location: 0, length: ns.length)) {
            result += ns.substring(with: NSRange(location: last, length: m.range.location - last))
            let hex = m.range(at: 1).length > 0
            let num = ns.substring(with: m.range(at: 2))
            if let v = UInt32(num, radix: hex ? 16 : 10), let sc = Unicode.Scalar(v) { result.append(Character(sc)) }
            last = m.range.location + m.range.length
        }
        return result + ns.substring(from: last)
    }
}

/// 抓下来的正文里排版用的噪音：零宽字符撑起的空段、「•」打头的假列表、空列表项、
/// 轮播图的「01 / 11」、公众号的「01.」章节号、正文开头重复一遍的标题。
/// 抓取时洗一遍再存；以前存的剪藏在手机上打开时也洗一遍再排（只影响显示，不改文件）。
enum ClipTidy {
    private static let invisible = CharacterSet(charactersIn: "\u{2060}\u{200B}\u{200C}\u{200D}\u{FEFF}")

    /// 公众号小绿书的简介写在脚本里：换行是「\x0a」，尖括号是「\x26lt;」，末尾还有一串话题标签的 <a>。
    /// 还原成普通文字，话题标签去掉（文件头已经有标签）
    static func unescapeDescription(_ s: String) -> String {
        guard s.contains("\\x") || s.contains("\\u") || s.contains("&lt;") else { return s }
        var t = s
        if let re = try? NSRegularExpression(pattern: #"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4}))"#) {
            let ns = t as NSString
            var out = "", last = 0
            for m in re.matches(in: t, range: NSRange(location: 0, length: ns.length)) {
                out += ns.substring(with: NSRange(location: last, length: m.range.location - last))
                let hex = ns.substring(with: m.range(at: m.range(at: 1).location != NSNotFound ? 1 : 2))
                if let v = UInt32(hex, radix: 16), let sc = Unicode.Scalar(v) { out.unicodeScalars.append(sc) }
                last = m.range.location + m.range.length
            }
            t = out + ns.substring(from: last)
        }
        t = HTMLToMarkdown.decodeEntities(HTMLToMarkdown.decodeEntities(t))
        t = t.replacingOccurrences(of: #"<a[^>]*wx_topic_link[^>]*>[^<]*</a>"#, with: "", options: .regularExpression)
        t = t.replacingOccurrences(of: #"<[^>]+>"#, with: "", options: .regularExpression)
        // 每行前后的空白、只剩空白的行（原来是「\x0a\t\x0a」）
        t = t.components(separatedBy: "\n").map { $0.trimmingCharacters(in: .whitespaces) }.joined(separator: "\n")
        return t.replacingOccurrences(of: #"\n{3,}"#, with: "\n\n", options: .regularExpression)
            .trimmingCharacters(in: .whitespacesAndNewlines)
    }

    /// title 为空时用文中第一行「# 标题」
    static func clean(_ md: String, title: String = "") -> String {
        let md = md.contains("\\x0a") || md.contains("\\x26") ? unescapeDescription(md) : md
        var lines = md.components(separatedBy: "\n").map { String(String.UnicodeScalarView($0.unicodeScalars.filter { !invisible.contains($0) })) }
        var title = norm(title)
        if title.isEmpty, let h1 = lines.first(where: { $0.hasPrefix("# ") }) { title = norm(String(h1.dropFirst(2))) }
        var inCode = false
        var droppedTitle = false
        var lastText = ""      // 上一个非空行：同一张图紧挨着出现两次（轮播图和正文各一份）只留一张
        for i in lines.indices {
            defer { if !lines[i].trimmingCharacters(in: .whitespaces).isEmpty { lastText = lines[i] } }
            var line = lines[i]
            if line.hasPrefix("```") { inCode.toggle(); continue }
            if inCode { continue }
            line = line.replacingOccurrences(of: "****", with: "")
            let t = line.trimmingCharacters(in: .whitespaces.union(CharacterSet(charactersIn: "\u{3000}")))
            // 只剩空白、斜杠的行；空列表项、公众号单独一行的章节号「01.」；轮播图计数「01 / 11」
            if t.isEmpty || t.range(of: #"^(/|[-*+]|\d{1,3}[.)]|\d{1,2}\s*/\s*\d{1,2})$"#, options: .regularExpression) != nil {
                lines[i] = ""; continue
            }
            // 「① 回复前，先读交接单」这种带圈数字打头的短行是小标题
            if t.range(of: #"^[①-⑳]\s*\S.{0,28}$"#, options: .regularExpression) != nil, !t.hasSuffix("。") {
                lines[i] = "### " + t; continue
            }
            if t.hasPrefix("!["), t == lastText.trimmingCharacters(in: .whitespaces) { lines[i] = ""; continue }
            // 「•文字」「● 文字」→ 列表项
            if let f = t.first, "•●▪︎·".contains(f), t.count > 1 {
                line = "- " + t.dropFirst().trimmingCharacters(in: .whitespaces)
            }
            // 正文开头又写了一遍标题（中英对照稿紧跟着一行「> ## 译名」，一起去掉）
            if !droppedTitle, !title.isEmpty, t.hasPrefix("## "), norm(String(t.dropFirst(3))) == title {
                droppedTitle = true
                lines[i] = ""
                if let j = nextIndex(lines, after: i), lines[j].hasPrefix("> #") { lines[j] = "" }
                continue
            }
            lines[i] = line
        }
        return lines.joined(separator: "\n").replacingOccurrences(of: #"\n{3,}"#, with: "\n\n", options: .regularExpression)
    }

    private static func norm(_ s: String) -> String {
        s.replacingOccurrences(of: #"[\s*_“”"'‘’]"#, with: "", options: .regularExpression).lowercased()
    }

    private static func nextIndex(_ lines: [String], after i: Int) -> Int? {
        lines.indices.dropFirst(i + 1).first { !lines[$0].trimmingCharacters(in: .whitespaces).isEmpty }
    }
}

/// 剪藏的收件箱：App Group 容器里的 clips/<id>/（meta.json + attachments/）。
/// 分享扩展往里放，主 App 收进笔记库后删掉。
#if !os(macOS)
enum ClipInbox {
    struct Entry: Codable, Identifiable {
        var id: String
        var url: String
        var note: String
        var created: Date
        var article: Clipper.Article?
        var error: String?
        var original: String? = nil   // 分享进来的原链接（http 的换成了 https 记在 url）；旧的收件箱条目没有
        var gone: Bool? = nil         // 确定打不开（小红书笔记删了、链接失效）：报一次错就不再自动重试
        var later: Bool? = nil        // 存好后放进稍后再读；正文没抓到时存占位剪藏（Clips.renderStub）
        var paper: Bool? = nil        // 存为论文（arXiv、PDF 链接、论文页签贴的链接、本地 PDF；Papers.swift）。旧条目没有
        var file: String? = nil       // 本地 PDF 的原文件名：文件拷在这个条目的文件夹里（ClipInbox.fileName），url 是空串
    }

    /// 本地 PDF 拷进条目文件夹后的名字（分享扩展只拷不取字，主 App 接手）
    static let fileName = "source.pdf"

    static var dir: URL? {
        guard let base = Fixture.groupContainer(FileManager.default.containerURL(forSecurityApplicationGroupIdentifier: SharedStore.groupID)) else { return nil }
        let d = base.appending(path: "clips", directoryHint: .isDirectory)
        try? FileManager.default.createDirectory(at: d, withIntermediateDirectories: true)
        return d
    }

    static func folder(_ id: String) -> URL? { dir?.appending(path: id, directoryHint: .isDirectory) }

    static func add(url: String, note: String, later: Bool = false) throws -> Entry {
        guard let d = dir else { throw SparkError("收件箱打不开（App Group 没配好）") }
        // http 的链接按 https 记（抓的时候也是 https），判断「已经在剪藏里了」时跟存下的地址一致
        let safe = ClipLink.secure(url)
        let e = Entry(id: UUID().uuidString.lowercased(), url: safe, note: note, created: .now, original: safe == url ? nil : url, later: later ? true : nil)
        try FileManager.default.createDirectory(at: d.appending(path: e.id), withIntermediateDirectories: true)
        try save(e)
        return e
    }

    /// 存为论文的链接（paper: true）
    static func addPaper(url: String, note: String = "", later: Bool = false) throws -> Entry {
        var e = try add(url: url, note: note, later: later)
        e.paper = true
        try save(e)
        return e
    }

    /// 一份本地 PDF（「选 PDF 文件」、分享进来的文件）：只拷进收件箱，取字、写摘要留给主 App。
    /// 先看大小：超过 Paper.maxPDFBytes 的不拷
    static func addFile(_ src: URL, name: String) throws -> Entry {
        guard let d = dir else { throw SparkError("收件箱打不开（App Group 没配好）") }
        let size = (try? src.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0
        guard size <= Paper.maxPDFBytes else { throw SparkError(Paper.tooBigMessage) }
        let e = Entry(id: UUID().uuidString.lowercased(), url: "", note: "", created: .now, paper: true, file: name)
        let f = d.appending(path: e.id, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: f, withIntermediateDirectories: true)
        try FileManager.default.copyItem(at: src, to: f.appending(path: fileName))
        try save(e)
        return e
    }

    static func save(_ e: Entry) throws {
        guard let f = folder(e.id) else { return }
        let enc = JSONEncoder()
        enc.dateEncodingStrategy = .iso8601
        try enc.encode(e).write(to: f.appending(path: "meta.json"), options: .atomic)
    }

    static func entries() -> [Entry] {
        guard let d = dir, let ids = try? FileManager.default.contentsOfDirectory(atPath: d.path) else { return [] }
        let dec = JSONDecoder()
        dec.dateDecodingStrategy = .iso8601
        return ids.compactMap { id in
            guard let data = try? Data(contentsOf: d.appending(path: id).appending(path: "meta.json")) else { return nil }
            return try? dec.decode(Entry.self, from: data)
        }.sorted { $0.created < $1.created }
    }

    static func remove(_ id: String) {
        if let f = folder(id) { try? FileManager.default.removeItem(at: f) }
    }

    /// 抓正文、在 deadline 前尽量把图片下完。抓不到就把原因记下，主 App 里再试。返回下好的图片张数
    @discardableResult
    static func capture(_ e: inout Entry, deadline: Date) async -> Int {
        // 用分享进来的原链接抓：原来是 http 的，https 打不开时才能说清是「只支持不加密的连接」
        guard let u = URL(string: e.original ?? e.url), let f = folder(e.id) else { return 0 }
        if e.article == nil, e.gone != true {
            do {
                e.article = try await Clipper.fetch(u)
                e.error = nil
            } catch is Clipper.PDFLink {
                // 链接是一份 PDF：存为论文，主 App 按带上限的下载再取（Papers.swift）
                e.paper = true
                e.error = nil
            } catch {
                e.error = error.localizedDescription
                if error is XHS.Gone { e.gone = true }
            }
            try? save(e)
        }
        guard var a = e.article else { return 0 }
        var n = await Clipper.downloadImages(a.images, into: f, deadline: deadline)
        // 小红书的图地址带签名，过一阵会失效：还有没下成的（不是时间到了没下），重新打开笔记拿一次新地址再下。
        // 图的文件名按文件编号起（ClipImages.stableName），新旧地址对得上
        let missing = a.images.keys.filter { !FileManager.default.fileExists(atPath: f.appending(path: $0).path) }
        if !missing.isEmpty, Date() < deadline, let au = URL(string: a.url), XHS.isXHS(au), let fresh = try? await XHS.fetch(au) {
            var renewed: [String: String] = [:]
            for name in missing { if let r = fresh.images[name], r != a.images[name] { renewed[name] = r } }
            if !renewed.isEmpty {
                a.images.merge(renewed) { _, new in new }
                n += await Clipper.downloadImages(renewed, into: f, deadline: deadline)
            }
        }
        // 字节一样、确实是同一张的图只留一张
        let merged = Clipper.mergeDownloaded(a, dir: f)
        if merged.images != e.article?.images || merged.markdown != e.article?.markdown {
            e.article = merged
            try? save(e)
        }
        return n
    }
}

#endif
