import Foundation
import SwiftUI
import UIKit

/// 剪藏：笔记库 Spark/剪藏/ 下一篇文章一个 .md（文件头里记来源、链接、标签、一句话），图片在 attachments/，
/// 另有一篇「索引.md」按标签归组。电脑端存进笔记库时也按同一套规则重写索引（core/clips.py）。
struct ClipMeta: Identifiable, Hashable {
    let path: String
    let title: String
    let source: String
    let url: String
    let published: String     // YYYY-MM-DD 或空
    let clipped: String       // YYYY-MM-DD
    let tags: [String]
    let tldr: String
    let note: String
    var starred = false
    var pinned = false
    /// 发表、收录的时刻：ISO 8601 带时差（文件头 published_at、clipped_at；老文件没有，是空串）
    var publishedAt = ""
    var clippedAt = ""
    /// 稍后再读：文件头 later: 的值（加入的时刻，LaterRule.value）；不在稍后再读里是空串
    var later = ""
    /// 占位剪藏（存链接时正文没抓到，文件头 stub: true）
    var stub = false
    /// 论文：arXiv 编号（不带版本号）、PDF 原件（相对论文文件夹，attachments/<hash>.pdf）；没有是空串。查重用
    var arxiv = ""
    var pdf = ""
    /// 付费文章（信息订阅里只收到前半篇，文件头 paid: true；带引号的 "true" 也算，frontmatter 已去引号）
    var paid = false
    var isLater: Bool { !later.isEmpty }
    var id: String { path }
    var doc: Doc {
        var d = Doc.clip(path: path, source: source, title: title, tldr: tldr)   // 剪藏或论文，跟书架上那份一样（Library.build）
        (d.day, d.instant) = Doc.clipDay(clipped: clipped, clippedAt: clippedAt)
        return d
    }
}

enum Clips {
    static let folder = Clipper.folder
    static let indexName = "索引.md"
    static var indexPath: String { indexPath(folder) }
    /// 一个剪藏式文件夹（剪藏或论文）自己的索引
    static func indexPath(_ folder: String) -> String { "\(folder)/\(indexName)" }

    /// 规则在 PathRules.isClip
    static func isClip(_ path: String) -> Bool { PathRules.isClip(path) }

    // MARK: 文件头

    static func yaml(_ s: String) -> String {
        let data = (try? JSONSerialization.data(withJSONObject: s, options: [.fragmentsAllowed, .withoutEscapingSlashes])) ?? Data("\"\"".utf8)
        return String(decoding: data, as: UTF8.self)
    }

    static func frontmatter(_ text: String) -> [String: String] {
        guard text.hasPrefix("---\n"), let end = text.range(of: "\n---\n", range: text.index(text.startIndex, offsetBy: 4)..<text.endIndex)
        else { return [:] }
        var out: [String: String] = [:]
        for line in text[text.index(text.startIndex, offsetBy: 4)..<end.lowerBound].split(separator: "\n") {
            guard let c = line.firstIndex(of: ":") else { continue }
            let k = line[..<c].trimmingCharacters(in: .whitespaces)
            var v = line[line.index(after: c)...].trimmingCharacters(in: .whitespaces)
            if v.hasPrefix("\""), let data = v.data(using: .utf8),
               let s = try? JSONSerialization.jsonObject(with: data, options: .fragmentsAllowed) as? String { v = s }
            out[k] = v
        }
        return out
    }

    static func tags(_ raw: String) -> [String] {
        if let data = raw.data(using: .utf8), let arr = try? JSONSerialization.jsonObject(with: data) as? [String] { return arr }
        return raw.trimmingCharacters(in: CharacterSet(charactersIn: "[] ")).split(separator: ",")
            .map { $0.trimmingCharacters(in: CharacterSet(charactersIn: " \"'")) }.filter { !$0.isEmpty }
    }

    /// 收录那天（YYYY-MM-DD）：以文件头的 clipped 为准；文件名前面的日期现在是发表那天，只在没有文件头的老文件里当收录日期用
    static func clippedDay(path: String, front f: [String: String]) -> String {
        let stem = ((path as NSString).lastPathComponent as NSString).deletingPathExtension
        let fallbackDate = stem.count >= 8 ? String(stem.prefix(8)) : ""
        return f["clipped"] ?? (fallbackDate.count == 8 ? "\(fallbackDate.prefix(4))-\(fallbackDate.dropFirst(4).prefix(2))-\(fallbackDate.suffix(2))" : "")
    }

    static func meta(path: String, text: String) -> ClipMeta {
        let f = frontmatter(text)
        let stem = ((path as NSString).lastPathComponent as NSString).deletingPathExtension
        let clipped = clippedDay(path: path, front: f)
        return ClipMeta(path: path, title: f["title"] ?? stem, source: f["source"] ?? "", url: f["url"] ?? "",
                        published: f["published"] ?? "", clipped: clipped, tags: tags(f["tags"] ?? ""),
                        tldr: f["tldr"] ?? "", note: f["note"] ?? "", starred: f["starred"] == "true", pinned: f["pinned"] == "true",
                        publishedAt: f["published_at"] ?? "", clippedAt: f["clipped_at"] ?? "",
                        later: LaterRule.value(text), stub: LaterRule.isStub(text), arxiv: f["arxiv"] ?? "", pdf: f["pdf"] ?? "",
                        paid: f["paid"] == "true")
    }

    // MARK: 写一篇

    /// day：发表那天（YYYY-MM-DD，本机时区）；不知道发表时间时用收录那天（nameDay）
    static func fileName(title: String, day: String) -> String {
        // 控制字符（\x0b 这类）也换掉（同电脑 clip_compose.file_name）
        var t = title.replacingOccurrences(of: #"[\\/:*?"<>|\n\r\t#^\[\]\x00-\x1F\x7F]+"#, with: " ", options: .regularExpression)
            .trimmingCharacters(in: .whitespaces)
        // 按 Unicode 码位截（电脑 clip_compose.file_name 按码位，一样）
        if t.unicodeScalars.count > 60 { t = String(String.UnicodeScalarView(t.unicodeScalars.prefix(60))) }
        return "\(day.replacingOccurrences(of: "-", with: ""))_\(t.isEmpty ? "未命名" : t).md"
    }

    /// 文章的发表时间：publishedAt（ISO 带时差）优先，没有用 published（YYYY-MM-DD）
    static func published(_ a: Clipper.Article) -> DocTime.When? {
        DocTime.best(at: a.publishedAt ?? "", day: a.published)
    }

    /// 文件名前面的日期：发表那天，不知道就用收录那天
    static func nameDay(_ a: Clipper.Article, clipped: Date) -> String {
        DocTime.day(published(a) ?? .at(clipped))
    }

    struct Summary { var tldr: String; var tags: [String]; var body: String; var title = ""; var published = ""; var authors: [String] = []
        var model = "" }   // 写这段摘要的模型（文件头 summary_model；同电脑 clip_compose.render）

    /// clipped：收录的那一刻
    static func render(_ a: Clipper.Article, note: String, summary: Summary?, clipped: Date) -> String {
        let pub = published(a)
        var fm = ["---", "title: \(yaml(a.title))", "source: \(yaml(a.source))", "url: \(yaml(a.url))"]
        if let pub {
            fm.append("published: \(DocTime.day(pub))")
            if let t = DocTime.date(pub) { fm.append("published_at: \(yaml(DocTime.iso(t)))") }
        }
        fm.append("clipped: \(DocTime.day(.at(clipped)))")
        fm.append("clipped_at: \(yaml(DocTime.iso(clipped)))")
        if let s = summary {
            fm.append("tags: [" + s.tags.map(yaml).joined(separator: ", ") + "]")
            fm.append("tldr: \(yaml(s.tldr))")
            if !s.model.isEmpty { fm.append("summary_model: \(yaml(s.model))") }
        }
        if let m = a.translateModel, !m.isEmpty { fm.append("translate_model: \(yaml(m))") }
        if !note.isEmpty { fm.append("note: \(yaml(note))") }
        // X 贴文的视频（只存链接）：直链和时长写进文件头，阅读时「下载视频」要用（同电脑 clip_compose.render）
        if (a.videoURL ?? "").isEmpty == false || a.videoLink == true {
            // 没有 mp4 直链（只有 m3u8、webm）：写 video_link: true，菜单照样出「下载视频」，电脑那边走 yt-dlp
            if let v = a.videoURL, !v.isEmpty { fm.append("video_url: \(yaml(v))") } else { fm.append("video_link: true") }
            if let s = a.videoSeconds, s > 0 { fm.append("video_seconds: \(s)") }
            if a.videoGIF == true { fm.append("video_gif: true") }
        }
        fm += Paper.headLines(authors: a.authors ?? [], arxiv: a.arxiv ?? "", pdf: a.pdf ?? "")   // 论文才有（同电脑 clip_compose.render）
        fm.append("---")
        var lines = fm + ["", "# \(a.title)", "", "- 来源：\(a.source)"]
        if let authors = a.authors, !authors.isEmpty { lines.append("- 作者：\(Paper.authorsLine(authors))") }
        lines += DocTime.lines(published: pub, captured: .at(clipped))
        if !note.isEmpty { lines.append("- 备注：\(note.replacingOccurrences(of: "\n", with: " "))") }
        lines.append("")
        if let s = summary {
            lines += ["## 摘要", "", s.tldr, ""]   // 一句话放在最前面，不再加「一句话：」的标签
            if !s.body.isEmpty { lines += [s.body, ""] }
        }
        lines += ["## 正文", "", a.markdown.trimmingCharacters(in: .whitespacesAndNewlines), ""]
        if !a.url.isEmpty { lines += ["[阅读原文](\(a.url))", ""] }
        return lines.joined(separator: "\n")
    }

    /// 占位剪藏（存链接时正文没抓到）：照常写的剪藏，正文是一句说明，文件头多一行 stub: true，再加稍后再读那一行。
    /// 电脑上 core/clip_compose.render_stub 同一套（那边稍后再读由调用方加）
    static func renderStub(url: String, note: String, created: Date) -> String {
        let a = Clipper.Article(url: url, title: LaterRule.stubTitle(url), source: LaterRule.stubSource(url), published: "",
                                markdown: LaterRule.stubNote, images: [:])
        let text = LaterRule.addingStub(render(a, note: note, summary: nil, clipped: created))
        return LaterRule.with(text, on: true, value: DocTime.iso(created))
    }

    // MARK: 摘要

    static let summaryPrompt = """
    你是资讯编辑。下面是我收藏的一篇文章的正文（网页抓取，可能夹杂少量噪音）。只根据正文归纳，不要补充正文里没有的信息。

    来源：{source}
    标题：{title}

    请用中文输出，严格按以下格式（不要输出多余的开场白或解释）：
    写法：每一条直接说内容本身。不要写「作者认为」「文章指出」「文中提到」「这篇文章」「本文」这类引导语和转述套话，也不要写「未核实」之类的编者按；需要区分观点和事实时，再写明是谁的观点。数据、案例、人名、公司名、产品名保留英文原名。

    TLDR: <一句话核心结论，不超过40字，不要markdown>
    TAGS: <2 到 4 个主题标签，用中文逗号分隔，每个 2 到 8 个字，用具体的领域、技术或公司名（比如 具身智能、AI芯片、OpenAI），不要用「科技」「行业动态」这类泛词>
    - <要点1：背景/问题>
    - <要点2：核心方法或观点>
    - <要点3：关键数据、案例或产品名（如有，保留英文原名）>
    - <要点4，如有必要>
    - <要点5，如有必要>
    写 3-5 条要点，每条一句话即可，不用展开。
    {existing}
    正文：
    \"\"\"
    {text}
    \"\"\"

    """

    static let guidePrompt = """
    你是资讯编辑。下面是我收藏的一篇长文章的正文（网页抓取，可能夹杂少量噪音）。只根据正文写导读，不要补充正文里没有的信息。

    来源：{source}
    标题：{title}

    请用中文输出，严格按以下格式（不要输出多余的开场白或解释）：
    写法：每一条直接说内容本身。不要写「作者认为」「文章指出」「文中提到」「这篇文章」「本文」这类引导语和转述套话，也不要写「未核实」之类的编者按；需要区分观点和事实时，再写明是谁的观点。数据、案例、人名、公司名、产品名保留英文原名。

    TLDR: <一句话核心结论，不超过40字，不要markdown>
    TAGS: <2 到 4 个主题标签，用中文逗号分隔，每个 2 到 8 个字，用具体的领域、技术或公司名（比如 具身智能、AI芯片、OpenAI），不要用「科技」「行业动态」这类泛词>
    ### 这篇在讲什么
    <一两段话：背景，以及要解决的问题>
    ### 核心观点或方法
    <一两段话：主要观点或做法，可以用「- 」列几条>
    ### 关键数据和例子
    <一两段话：重要的数字、案例或产品名（如有，保留英文原名）>
    ### 局限与争议
    <一两段话：正文提到的局限、反对意见或没解决的问题；正文没提就写「正文没有提到。」>
    每段两到四句话，四段加起来不超过 800 字。小标题只用上面这四个，写成「### 」开头，不要用「#」「##」，不要加粗，不要另加别的标题。
    {existing}
    正文：
    \"\"\"
    {text}
    \"\"\"

    """
    /// 详细摘要（方案 B，2026-12-06 用户选定）：重写摘要时标准档（导读）再提一档用，自己的一套小节（电脑 clip_compose.DEEP_PROMPT）
    static let deepPrompt = """
    你是资讯编辑。下面是我收藏的一篇长文章的正文（网页抓取，可能夹杂少量噪音）。这篇值得细读，请写一份详细的摘要。只根据正文写，不要补充正文里没有的信息。

    来源：{source}
    标题：{title}

    请用中文输出，严格按下面的格式（不要开场白和解释；各节标题照抄）：
    写法：直接说内容本身。不要写「作者认为」「作者提出」「作者说」「作者承认」「文章指出」「文中提到」「这篇文章」「本文」这类引导语和转述套话，也不要写「未核实」之类的编者按；也不要写「文章的主线是」「文章承认」「文中说」。需要区分观点和事实时，写明是谁的观点（用人名或公司名，不用「作者」）。例：不写「作者认为速度要以天计」，写「速度要以天计，而不是以周计」。数据、案例、人名、公司名、产品名保留英文原名。同一个意思全篇只写一次，不要在不同小节里换个说法再写。

    TLDR: <一句话核心结论，不超过40字，不要markdown>
    TAGS: <2 到 4 个主题标签，用中文逗号分隔，每个 2 到 8 个字，用具体的领域、技术或公司名（比如 具身智能、AI芯片、OpenAI），不要用「科技」「行业动态」这类泛词>

    ### 这篇在讲什么
    <一两段话：背景，以及要回答的问题>

    ### 核心观点
    <3-5 个观点，每个观点一段话：第一句写观点本身并加粗，后面 2-3 句写正文给的依据（数据、案例、做法）>

    ### 关键数据和例子
    <正文里具体的数字、公司、产品、做法，每条以「- 」开头，一条一个>

    ### 值得记下的原文
    <2-3 句原文金句，每句以「- 」开头，格式：「原文」（中文翻译）—— 人名。原文是中文的不用翻译。翻译之外不要再复述或解释这句话。没有值得引用的就省略这一节（连标题一起）>

    ### 局限与争议
    <只写正文自己提到的局限、反对意见或还没解决的问题，每条以「- 」开头，直接写局限本身，不要用「文章承认」「作者坦言」开头。正文没提就省略这一节（连标题一起）。不要写「正文未说明」「正文没有给出」这类指出文章缺了什么的话，也不要自己推测隐含的争议>

    全部加起来不超过 1500 字。
    小标题只用上面这几个「### 」，不要用「#」「##」，不要加粗小标题。
    {existing}
    正文：
    \"\"\"
    {text}
    \"\"\"

    """

    /// 摘要三档：简短（summaryPrompt）、标准（guidePrompt）、详细（deepPrompt）。电脑 clip_compose.BRIEF、STANDARD、DETAILED
    static let brief = 0, standard = 1, detailed = 2

    /// 摘要档位，剪藏、信息文章、论文共用这一个入口（不记在文件里；电脑 clip_compose.summary_level）。
    /// 文章（剪藏、信息文章同一条规则）：去掉图片后不超过 guideMinChars 是简短，超过是标准；
    /// rewrite：点了「重写摘要」，向上提一档（简短→标准，标准→详细），详细仍是详细。
    /// paper：论文固定是详细，重写也不变；论文的详细用 paperPrompt
    static func summaryLevel(chars: Int, rewrite: Bool = false, paper: Bool = false) -> Int {
        if paper { return detailed }
        let level = chars > guideMinChars ? standard : brief
        return rewrite ? min(level + 1, detailed) : level
    }

    /// 文件里还没有整行的「## 摘要」（摘要没写成过也是）：点「重写摘要」等于第一次写，不用高质量模型、不提档。
    /// 电脑 clip_compose.lacks_summary，同一规则（行尾可以有空白和 \r）
    static func lacksSummary(_ text: String) -> Bool {
        text.range(of: #"(?md)^## 摘要[ \t]*\r?$"#, options: .regularExpression) == nil
    }

    /// 译文段（带汉字的「> 」段）：定档时不算（电脑 clip_compose._CJK_QUOTE_RE）。
    /// 结尾写 \z 不写 \Z：ICU 的 \Z 还认最后一个换行前面，跟 Python 不一样
    static let translationQuote = #"(?m)\n\n> [^\n]*[一-鿿][^\n]*(?=\n\n|\z)"#

    /// 正文里有外文段：按空行分段，不是「> 」开头、ASCII 字母超过六成的一段（电脑 clip_compose.has_foreign_paragraph）
    static func hasForeignParagraph(_ text: String) -> Bool {
        text.components(separatedBy: "\n\n").contains { raw in
            let b = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            let latin = b.unicodeScalars.filter { $0.isASCII && $0.properties.isAlphabetic }.count
            return !b.isEmpty && !b.hasPrefix(">") && Double(latin) > Double(b.unicodeScalars.count) * 0.6
        }
    }

    /// 定档用的字数：去掉图片后的正文再去掉译文，按码点数（同电脑 clip_compose.level_chars 的 len）。
    /// 抓取时还没译、重写时已译的同一篇算出来一样；没有外文段的（中文文章）「> 中文」是文章自己的引用，不去
    static func levelChars(_ text: String) -> Int {
        (hasForeignParagraph(text) ? text.replacingOccurrences(of: translationQuote, with: "", options: .regularExpression) : text).unicodeScalars.count
    }

    /// 不写摘要的两种（电脑 clip_compose.summary_skip，2026-12-05 用户定；剪藏和信息文章的三档，论文不管）：
    /// 正文太短（定档字数 levelChars 不到 summaryMinChars；正文里有图片的不按字数算）；信息文章的正文只是订阅源的预告
    /// （末行「Continue reading on … »」这类；以省略号收尾那一种只对外文文章算）。
    /// 抓取不写、「重写摘要」不做，阅读页「更多」里不给「重写摘要」
    static let summaryMinChars = 300
    static let shortSkip = "正文太短，不写摘要"
    static let teaserSkip = "正文只是订阅源的预告，不写摘要"
    /// 订阅源节选的末行（电脑 sources._FEED_EXCERPT_TAIL_RE，IGNORECASE | DOTALL 写成 (?is)）；全文比 feedExcerptMax 长的不当节选
    static let feedExcerptTail = #"(?is)^the (post|article|story|entry) .+ (appeared first on|first appeared on) .+$|(\[(…|\.\.\.)\]|…|\.\.\.)\s*$|^\s*[\(\[]{0,2}(read more|continue reading|read the full (article|story|post))\b.{0,80}$"#
    static let feedExcerptMax = 3000
    /// Markdown 图片（电脑 clip_compose.IMAGE_RE）
    static let imagePattern = #"!\[[^\]]*\]\([^)]*\)"#
    /// 中文正文末尾的省略号（连同空白）：去掉以后再认预告（电脑 clip_compose.ELLIPSIS_TAIL）
    static let ellipsisTail = #"(?:\[(?:…|\.\.\.)\]|[….\s])+$"#

    /// 预告认法用的段落（电脑 clip_compose.teaser_paragraphs）：有外文段的先去掉译文，按空行分段，链接只留文字，
    /// 去掉两头空白和整段加粗的星号
    static func teaserParagraphs(_ text: String) -> [String] {
        let foreign = hasForeignParagraph(text)
        let t = foreign ? text.replacingOccurrences(of: translationQuote, with: "", options: .regularExpression) : text
        var out: [String] = t.components(separatedBy: "\n\n").compactMap { raw in
            let s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
                .replacingOccurrences(of: #"\[([^\]]*)\]\([^)]*\)"#, with: "$1", options: .regularExpression)
                .trimmingCharacters(in: CharacterSet(charactersIn: "*")).trimmingCharacters(in: .whitespacesAndNewlines)
            return s.isEmpty ? nil : s
        }
        // 没有外文段的（中文文章）：最后一段末尾的省略号不算预告的末行
        if !foreign, let last = out.last { out[out.count - 1] = last.replacingOccurrences(of: ellipsisTail, with: "", options: .regularExpression) }
        return out
    }

    /// 订阅源给的节选（电脑 sources._is_feed_excerpt 不带 HTML 的那一半）：段落加起来不超过 feedExcerptMax，最后一段像节选的末行
    static func feedExcerpt(_ paragraphs: [String]) -> Bool {
        guard let last = paragraphs.last, paragraphs.reduce(0, { $0 + $1.unicodeScalars.count }) <= feedExcerptMax else { return false }
        return last.range(of: feedExcerptTail, options: .regularExpression) != nil
    }

    /// 不写摘要的原因（shortSkip、teaserSkip），要写返回 nil（电脑 clip_compose.summary_skip）。
    /// markdown：正文；paper：论文不管；feed：信息文章才认订阅源预告
    static func summarySkip(_ markdown: String, paper: Bool = false, feed: Bool = false) -> String? {
        if paper { return nil }
        var t = markdown.replacingOccurrences(of: #"!\[[^\]]*\]\([^)]*\)"#, with: "", options: .regularExpression)
        t = t.replacingOccurrences(of: #"\n{3,}"#, with: "\n\n", options: .regularExpression)
        if markdown.range(of: imagePattern, options: .regularExpression) == nil && levelChars(t) < summaryMinChars { return shortSkip }
        if feed && feedExcerpt(teaserParagraphs(t).filter { !$0.isEmpty }) { return teaserSkip }
        return nil
    }

    static let titleFromBodyMax = 40

    /// 不写摘要时给猜的、占位的标题换一个（电脑 clip_compose.title_from_body）：正文第一段有字的，去掉 Markdown，
    /// 截到第一句之前，最多 titleFromBodyMax 字（按码点）；一段字都没有返回空串。不调模型
    static func titleFromBody(_ markdown: String) -> String {
        for block in markdown.components(separatedBy: "\n\n") {
            var t = block.replacingOccurrences(of: imagePattern, with: "", options: .regularExpression)
            t = t.replacingOccurrences(of: #"\[([^\]]*)\]\([^)]*\)"#, with: "$1", options: .regularExpression)
            t = t.replacingOccurrences(of: #"[*_`#>]"#, with: "", options: .regularExpression)
            t = t.replacingOccurrences(of: #"\s+"#, with: " ", options: .regularExpression).trimmingCharacters(in: .whitespacesAndNewlines)
            t = String(t.drop { $0 == "-" || $0 == " " }).trimmingCharacters(in: .whitespacesAndNewlines)
            if let r = t.range(of: #"[。！？!?]|\.(?=\s|$)"#, options: .regularExpression) {
                t = String(t[..<r.lowerBound]).trimmingCharacters(in: .whitespacesAndNewlines)
            }
            if !t.isEmpty {
                return String(String.UnicodeScalarView(t.unicodeScalars.prefix(titleFromBodyMax))).trimmingCharacters(in: .whitespacesAndNewlines)
            }
        }
        return ""
    }

    /// 论文不看长短都用这一份：导读加分节摘要，参考文献不送给模型（电脑 clip_compose.PAPER_PROMPT）
    /// 论文没有元数据标题时：让模型照抄原题，不另起、不翻译（电脑 clip_compose.PAPER_TITLE_ASK）
    static let paperTitleAsk = "这篇论文没有标题。第一行先写：TITLE: <论文的原标题，照正文开头的标题原样抄写，保持原文的语言，不要翻译，不要改写，不要写作者名>\n\n"

    /// 论文还缺发表日期或作者（本地 PDF）时，写摘要的这一次调用顺带取（电脑 clip_compose.PAPER_META_ASK）
    static let paperMetaAsk = "这篇论文还缺发表日期或作者。在 TLDR 行前面再多写两行：\nPUBLISHED: <发表日期，写成 YYYY-MM-DD；正文里只有年月就写 YYYY-MM，只有年份就写 YYYY；正文里找不到就写 无>\nAUTHORS: <作者姓名，照原文写法，用英文分号隔开；找不到就写 无>\n只根据正文开头写的信息，不许猜。\n\n"

    static let paperPrompt = """
    你是资讯编辑。下面是我收藏的一篇论文的正文（网页或 PDF 取字，可能夹杂少量噪音，参考文献已去掉）。只根据正文写导读和分节摘要，不要补充正文里没有的信息。

    来源：{source}
    标题：{title}

    请用中文输出，严格按以下格式（不要输出多余的开场白或解释）：

    TLDR: <一句话核心结论，不超过40字，不要markdown>
    TAGS: <2 到 4 个主题标签，用中文逗号分隔，每个 2 到 8 个字，用具体的领域、技术或公司名（比如 具身智能、AI芯片、OpenAI），不要用「科技」「行业动态」这类泛词>
    <一段话：依次说清这篇论文要解决什么问题、用了什么方法、主要结果是什么、有什么局限或适用范围；正文没提局限就写「正文没有提到局限。」>
    ### <论文第一个章节的名字>
    <2 到 4 句话：这一节讲了什么、得出了什么>
    ### <论文第二个章节的名字>
    <2 到 4 句话>
    （按论文自己的章节顺序，每节一个小标题加一段话，一直写到最后一节。）
    开头这一段直接写内容，前面不加小标题，也不要写「导读：」这样的字样。分节摘要的小标题用论文自己的章节名（可以译成中文，专有名词保留英文原名），写成「### 」开头，不要用「#」「##」，不要加粗。不要写「摘要」「正文」这两个小标题，也不要另加别的标题。参考文献、致谢不用写。全部加起来不超过 1500 字。
    {existing}
    正文：
    \"\"\"
    {text}
    \"\"\"

    """

    /// 去掉图片后的正文超过这么多字，摘要写成导读（guidePrompt），否则照旧 3-5 条要点（电脑 clip_compose.GUIDE_MIN_CHARS）
    static let guideMinChars = 5000

    /// images：纯图片的文章（小绿书、小红书），摘要要看图写
    /// paper：这篇是论文（在论文文件夹里），不看长短都写导读加分节摘要（电脑 clip_compose.summarize 的 paper）
    /// rewrite：点了「重写摘要」，档位提一档（summaryLevel；论文固定详细档，不提）（电脑 clip_compose.summarize 的 rewrite）
    static func summarize(_ a: Clipper.Article, images: [Data] = [], existingTags: [String], config: LLM.Config, paper: Bool = false, askMeta: Bool = false,
                          rewrite: Bool = false) async throws -> Summary {
        var text = a.markdown.replacingOccurrences(of: #"!\[[^\]]*\]\([^)]*\)"#, with: "", options: .regularExpression)
        text = text.replacingOccurrences(of: #"\n{3,}"#, with: "\n\n", options: .regularExpression)
        if paper { text = Paper.beforeReferences(text) }
        let level = summaryLevel(chars: levelChars(text), rewrite: rewrite, paper: paper)
        let guide = level != brief   // 标准、详细（论文也是详细）都按导读解析
        let deep = level == detailed && !paper
        let template = paper ? paperPrompt : deep ? deepPrompt : level == standard ? guidePrompt : summaryPrompt
        let limit = paper ? Paper.maxChars : 30000
        if text.count > limit { text = String(text.prefix(limit)) }
        let existing = existingTags.isEmpty ? "" : "\n已经用过的标签（合适就沿用同一个写法，不合适再起新的）：\(existingTags.prefix(40).joined(separator: "、"))\n"
        var prompt = template.replacingOccurrences(of: "{source}", with: a.source)
            .replacingOccurrences(of: "{title}", with: a.title).replacingOccurrences(of: "{existing}", with: existing)
            .replacingOccurrences(of: "{text}", with: text)
        if a.titleGuessed == true { prompt = (paper ? paperTitleAsk : "这篇没有标题。第一行先写：TITLE: <给它起的标题，不超过 24 字，说清内容，不要写作者名>\n\n") + prompt }
        // 论文缺发表时间或作者、且是新收的（askMeta）：多问两行（电脑 clip_compose.summarize 的 ask_meta）
        let askedMeta = paper && askMeta && ((a.published.isEmpty && (a.publishedAt ?? "").isEmpty) || (a.authors ?? []).isEmpty)
        if askedMeta { prompt = paperMetaAsk + prompt }
        if !images.isEmpty { prompt = "这篇文章的内容主要在图片里，附上了图片，请看图归纳。\n\n" + prompt }
        let raw = try await LLM.complete(prompt, images: images, config: config, maxTokens: paper ? 4000 : deep ? 8000 : guide ? 3000 : 1500,
                                     timeout: deep ? 300 : 180)
        var tldr = "", tags: [String] = [], body: [String] = [], title = "", published = "", authors: [String] = []
        for line in raw.components(separatedBy: "\n").map({ $0.trimmingCharacters(in: .whitespaces) }) {
            if askedMeta, let r = line.range(of: #"^\**PUBLISHED\**\s*[:：]\s*"#, options: .regularExpression) {
                published = Paper.parsePublished(String(line[r.upperBound...]))
                continue
            }
            if askedMeta, let r = line.range(of: #"^\**AUTHORS\**\s*[:：]\s*"#, options: .regularExpression) {
                authors = Paper.parseAuthors(String(line[r.upperBound...]))
                continue
            }
            if let r = line.range(of: #"^\**TITLE\**\s*[:：]\s*"#, options: .regularExpression) {
                title = String(line[r.upperBound...]).trimmingCharacters(in: CharacterSet(charactersIn: " *《》\"「」"))
                continue
            }
            if let r = line.range(of: #"^\**TLDR\**\s*[:：]\s*"#, options: .regularExpression) { tldr = String(line[r.upperBound...]); continue }
            if let r = line.range(of: #"^\**TAGS\**\s*[:：]\s*"#, options: .regularExpression) {
                tags = line[r.upperBound...].split(whereSeparator: { "，,、;；".contains($0) })
                    .map { $0.trimmingCharacters(in: CharacterSet(charactersIn: " #`\"")) }.filter { !$0.isEmpty && $0.count <= 12 }
                continue
            }
            if guide {
                if let kept = GuideLine.keep(line) { body.append(kept) }
                continue
            }
            if line.hasPrefix("- ") || line.hasPrefix("* ") { body.append("- " + line.dropFirst(2)) }
        }
        if guide {
            if tldr.isEmpty, let first = body.first(where: { !$0.isEmpty && !$0.hasPrefix("#") }) {
                tldr = String(first.replacingOccurrences(of: #"^[-*] "#, with: "", options: .regularExpression).prefix(40))
            }
            guard !tldr.isEmpty else { throw SparkError("摘要格式不对：\(raw.prefix(60))") }
            let text = body.joined(separator: "\n").replacingOccurrences(of: #"\n{3,}"#, with: "\n\n", options: .regularExpression)
            return Summary(tldr: tldr, tags: Array(tags.prefix(4)), body: text.trimmingCharacters(in: .whitespacesAndNewlines), title: title,
                           published: published, authors: authors)
        }
        // 模型没按格式写「TLDR:」时，用第一条要点顶上，别让整篇没有摘要
        if tldr.isEmpty, let first = body.first { tldr = String(first.dropFirst(2).prefix(40)) }
        guard !tldr.isEmpty else { throw SparkError("摘要格式不对：\(raw.prefix(60))") }
        return Summary(tldr: tldr, tags: Array(tags.prefix(4)), body: body.joined(separator: "\n"), title: title,
                       published: published, authors: authors)
    }

    // MARK: 索引

    /// 按标签归组：两篇以上用到的标签成一组（一篇可能在几组里），剩下的放「其他」；每组里新存的在前
    static func renderIndex(_ clips: [ClipMeta], folder: String = folder) -> String {
        let sorted = ClipSort.descending(clips, by: ClipSort.clippedKey)
        var count: [String: Int] = [:]
        for c in sorted { for t in Set(c.tags) { count[t, default: 0] += 1 } }
        let groups = count.filter { $0.value >= 2 }.sorted { ($0.value, $1.key) > ($1.value, $0.key) }.map(\.key)
        var lines = ["# \(PathRules.kindName(folder))索引", "", "共 \(clips.count) 篇。按主题归组，一篇可能出现在几个主题下；每组里新存的在前。", ""]
        func row(_ c: ClipMeta) -> String {
            let name = (c.path as NSString).lastPathComponent
            let src = [c.source, c.clipped.isEmpty ? "" : "\(c.clipped) 存"].filter { !$0.isEmpty }.joined(separator: "，")
            return "- [\(c.title.replacingOccurrences(of: "]", with: "］"))](<\(name)>)（\(src)）" + (c.tldr.isEmpty ? "" : "：\(c.tldr)")
        }
        for g in groups {
            let members = sorted.filter { $0.tags.contains(g) }
            lines += ["## \(g)（\(members.count)）", ""] + members.map(row) + [""]
        }
        let rest = sorted.filter { !$0.tags.contains(where: groups.contains) }
        if !rest.isEmpty {
            lines += ["## \(groups.isEmpty ? "全部" : "其他")（\(rest.count)）", ""] + rest.map(row) + [""]
        }
        return lines.joined(separator: "\n")
    }
}

/// 把收件箱里的剪藏收进笔记库：抓正文（扩展里没抓到的）、下完图片、写摘要（填了模型 Key 时）、更新索引、交给电脑
@MainActor
@Observable
final class ClipProcessor {
    static let shared = ClipProcessor()
    var running = false   // 补抓正文（StubClip.swift）也要置它
    private(set) var status: String?
    /// 结果提示要不要一直留着：有没存上的、摘要没写成这类失败或部分失败的留着，直到用户点掉或下一次操作；
    /// 全部成功的显示 resultSeconds 秒后自己消失，离开书架、换到别的页签也清掉（LibraryView）
    private(set) var statusSticky = false
    private var statusToken = 0
    static let resultSeconds: Double = 6

    /// 换一条提示。sticky：失败、部分失败（留着）；result 且不 sticky：成功的结果（过几秒自己消失）；别的是进度
    private func say(_ s: String?, sticky: Bool = false, result: Bool = false) {
        status = s
        statusSticky = sticky && s != nil
        statusToken += 1
        guard result, !sticky, s != nil else { return }
        let token = statusToken
        Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(Self.resultSeconds))
            if let self, self.statusToken == token { self.say(nil) }
        }
    }

    /// 用户点掉提示
    func dismissStatus() { say(nil) }

    /// 离开书架时：成功的结果提示不再留着；失败的、正在收的照旧
    func dropFinishedResult() { if !running, !statusSticky, status != nil { say(nil) } }

    var pending: Int { ClipInbox.entries().count }

    func run(vault: Vault) async {
        guard !running else { return }
        let entries = ClipInbox.entries()
        guard !entries.isEmpty else { return }
        running = true
        defer { running = false }
        var saved: [String] = [], failed: [String] = [], notes: [String] = []
        var papers: [String] = []
        var stubs = 0
        let config = LLM.Config.load()
        for (i, entry) in entries.enumerated() {
            var e = entry
            // 论文（arXiv、PDF、论文页签贴的链接、本地 PDF）：手机自己取内容、写摘要（Papers.swift），跟剪藏一样交给电脑
            if e.paper == true || Paper.arxivID(e.url) != nil {
                say("正在收进论文 \(i + 1)/\(entries.count)")
                await storePaper(e, vault: vault, config: config, saved: &papers, failed: &failed, notes: &notes)
                continue
            }
            say("正在收进剪藏 \(i + 1)/\(entries.count)")
            await ClipInbox.capture(&e, deadline: .distantFuture)
            if e.paper == true {   // 打开才知道是一份 PDF（Clipper.PDFLink）：存为论文
                await storePaper(e, vault: vault, config: config, saved: &papers, failed: &failed, notes: &notes)
                continue
            }
            guard var a = e.article, let dir = ClipInbox.folder(e.id) else {
                // 存链接时选了稍后再读、正文又没抓到：先存一篇占位剪藏（之后在阅读页「补抓正文」），不当失败
                if e.later == true {
                    if let old = clipMetas(vault).first(where: { ClipLink.same($0.url, e.url) }) {
                        // 已经有这一篇：不再存，把已有那篇放进稍后再读（跟 pasteLink 一样）
                        if let why = await vault.setLater(path: old.path, on: true) { notes.append("《\(old.title)》没能放进稍后再读：\(why)") }
                        else { notes.append("这篇已经在剪藏里（《\(old.title)》），已放进稍后再读") }
                    } else if let why = await storeStub(e, vault: vault, notes: &notes) {
                        failed.append("\(e.url)：\(why)")
                        continue
                    } else {
                        stubs += 1
                        saved.append(LaterRule.stubTitle(e.url))
                    }
                    ClipInbox.remove(e.id)
                    continue
                }
                failed.append("\(e.url)：\(e.error ?? "没抓到正文")")
                // 抓了三天都不行的就不留了；确定打不开的（笔记删了、链接失效）这次报过错就不再重试
                if e.gone == true || e.created < Date().addingTimeInterval(-3 * 86400) { ClipInbox.remove(e.id) }
                continue
            }
            // 抓下来才知道是哪一篇（小红书每次分享的短链不一样，抓完才有笔记编号）：已经存过的不再存
            // 提示里写明是剪藏里的哪一篇，在「书架 → 剪藏」列表顶上的状态行里看得到
            if let old = clipMetas(vault).first(where: { ClipLink.same($0.url, a.url) }) {
                notes.append("《\(a.title)》跟剪藏里的《\(old.title)》是同一篇，没有再存")
                ClipInbox.remove(e.id)
                continue
            }
            do {
                let title = try await store(&a, note: e.note, created: e.created, dir: dir, vault: vault, config: config, notes: &notes,
                                            later: e.later == true)
                saved.append(title)
            } catch {
                failed.append("《\(a.title)》：\(error.localizedDescription)")
                continue
            }
            ClipInbox.remove(e.id)
        }
        if !saved.isEmpty { try? vault.addGenerated(path: Clips.indexPath, text: Clips.renderIndex(clipMetas(vault))) }
        if !papers.isEmpty {
            let folder = PathRules.paperFolder
            try? vault.addGenerated(path: Clips.indexPath(folder), text: Clips.renderIndex(clipMetas(vault, folder: folder), folder: folder))
        }
        var parts: [String] = []
        if !saved.isEmpty {
            parts.append("存进剪藏 \(saved.count) 篇" + (config == nil ? "（没填模型 Key，没写摘要）" : ""))
        }
        if !papers.isEmpty {
            parts.append("已存为论文 \(papers.count) 篇：" + papers.map { "《\($0)》" }.joined(separator: "、")
                         + (config == nil ? "（没填模型 Key，没写摘要）" : ""))
        }
        if stubs > 0 { parts.append("其中 \(stubs) 篇正文没抓到，先存了占位，打开文章点「补抓正文」再试") }
        if !failed.isEmpty { parts.append("没存成 \(failed.count) 篇：" + failed.joined(separator: "；")) }
        // 有没存上的、摘要没写成之类的说明（notes）：留着；全部存成：过几秒自己消失
        say((parts + notes).joined(separator: "。"), sticky: !failed.isEmpty || !notes.isEmpty, result: true)
    }

    /// 一篇文章存进剪藏：写摘要、翻译（填了模型时）、写文件、交给电脑。返回存下的标题。
    /// folder：存到哪个剪藏式文件夹（默认剪藏；论文传 PathRules.paperFolder，文件和图片都落在那里）。
    /// 索引不在这里重写：调用的人存完一批后用 Vault.rewriteClipIndex 重写那个文件夹的
    func store(_ a: inout Clipper.Article, note: String, created: Date, dir: URL?, vault: Vault,
               config: LLM.Config?, notes: inout [String], later: Bool = false, folder: String = Clips.folder,
               pdfURL: String? = nil) async throws -> String {
        do {
            let summary = await enrich(&a, dir: dir, vault: vault, config: config, notes: &notes, folder: folder)
            // 文件名用发表那天（不知道发表时间用收录那天），文件头记收录的那一刻
            var name = Clips.fileName(title: a.title, day: Clips.nameDay(a, clipped: created))
            // 手机上删了、电脑还没删完的名字也不用（不然新的一篇会被当成删掉的藏起来）
            for n in 2..<100 where vault.exists("\(folder)/\(name)") || vault.deletedPending.contains("\(folder)/\(name)") {
                name = (name as NSString).deletingPathExtension.replacingOccurrences(of: #"_\d+$"#, with: "", options: .regularExpression) + "_\(n).md"
            }
            let path = "\(folder)/\(name)"
            var text = Clips.render(a, note: note, summary: summary, clipped: created)
            // 稍后再读：加入的时刻就是收录的这一刻（文件头 later: 在最后一行，LaterRule.with）
            if later { text = LaterRule.with(text, on: true, value: DocTime.iso(created)) }
            var images: [String: String] = [:]
            do {
                for (local, remote) in a.images {
                    images["\(folder)/\(local)"] = remote
                    if let dir, let data = try? Data(contentsOf: dir.appending(path: local)) {
                        try vault.addGenerated(path: "\(folder)/\(local)", data: data, rebuild: false)
                    }
                }
                // 论文的 PDF 原件：来自链接的交「库内路径 → 网址」，电脑按网址自己下；本地 PDF 不放进任务，之后走数据线交（PDFOutbox）。
                // 两种都在手机上的笔记库里留一份（storePaper 放在条目文件夹里的）；来自链接的先记成 linkPDF，不进发件箱
                if let pdf = a.pdf {
                    if let pdfURL { images["\(folder)/\(pdf)"] = pdfURL }
                    if let dir, let data = try? Data(contentsOf: dir.appending(path: pdf)) {
                        if pdfURL != nil { vault.noteLinkPDF("\(folder)/\(pdf)") }
                        try vault.addGenerated(path: "\(folder)/\(pdf)", data: data, rebuild: false)
                    }
                }
                try vault.addGenerated(path: path, text: text)
            }
            if let msg = await deliver(path: path, content: text, images: images, title: a.title, vault: vault) { notes.append(msg) }
        }
        return a.title
    }

    /// 写摘要、翻译（填了模型时）。新剪藏和补抓占位剪藏共用。改 a 的标题、正文，返回摘要（没写成是 nil），提示加进 notes
    /// folder：这篇所在的剪藏式文件夹，摘要选标签时参考那个文件夹已有的标签（同电脑 clip_capture._process）
    func enrich(_ a: inout Clipper.Article, dir: URL?, vault: Vault, config: LLM.Config?, notes: inout [String],
                folder: String = Clips.folder) async -> Clips.Summary? {
        var summary: Clips.Summary?
        if let config {
            // 正文太短、只是订阅源预告：不写摘要，只翻译（同电脑 clip_capture._process）；纯图片的文章看图写，不按字数算
            let skip = a.imagesOnly == true ? nil
                : Clips.summarySkip(a.markdown, paper: folder == PathRules.paperFolder, feed: !PathRules.clipFolders.contains(folder))
            if let skip { notes.append("《\(a.title)》\(skip)") } else { say("正在写摘要：\(a.title.prefix(20))") }
            // 不写摘要、标题是猜的或占位（网址凑的）：用正文第一句当标题，不调模型（同电脑 clip_capture._process）
            if skip != nil, a.titleGuessed == true || a.title == LaterRule.stubTitle(a.url) {
                let t = Clips.titleFromBody(a.markdown)
                if !t.isEmpty { a.title = t }
            }
            let used = skip != nil ? [] : Array(Set(clipMetas(vault, folder: folder).flatMap(\.tags))).sorted()
            let shots = a.imagesOnly == true && dir != nil ? Self.shots(a, dir: dir!) : []
            var why = ""
            for _ in 0..<(skip == nil ? 2 : 0) where summary == nil {     // 模型偶尔不按格式写或者超时，再试一次
                do {
                    summary = try await Clips.summarize(a, images: shots, existingTags: used, config: config, paper: folder == PathRules.paperFolder,
                                                        askMeta: folder == PathRules.paperFolder)
                    summary?.model = config.model   // 记下是哪个模型写的（文件头 summary_model）
                }
                catch { why = error.localizedDescription }
            }
            if summary == nil && skip == nil { notes.append("《\(a.title)》的摘要没写成（\(why)），正文已经存了，打开文章点「更多」里的「重写摘要」再试") }
            if let t = summary?.title, !t.isEmpty, a.titleGuessed == true { a.title = t }
            // 论文缺发表时间、作者时模型顺带取到的（只补缺的，已有的不动；电脑 clip_capture._process）
            if folder == PathRules.paperFolder, let sm = summary {
                if !sm.published.isEmpty, a.published.isEmpty, (a.publishedAt ?? "").isEmpty { a.published = sm.published }
                if !sm.authors.isEmpty, (a.authors ?? []).isEmpty { a.authors = sm.authors }
            }
            // 全英文的文章逐段译成中文，阅读时能切换中文、英文、对照
            // 论文不自动译（一篇全文译下来调用太多）：要看中文在阅读页点「翻译成中文」（同电脑 clip_capture._process）
            if folder != PathRules.paperFolder, ClipTranslate.needed(a.markdown) {
                let name = String(a.title.prefix(20))
                do {
                    let r = try await ClipTranslate.run(a.markdown, config: config) { n, total in
                        Task { @MainActor in ClipProcessor.shared.setStatus("正在翻译：\(name)（\(n)/\(total)）") }
                    }
                    a.markdown = r.text
                    a.translateModel = config.model
                    if r.missed > 0 { notes.append("《\(a.title)》有 \(r.missed) 段没译成，打开文章点「更多」里的「翻译成中文」补上") }
                } catch {
                    notes.append("《\(a.title)》没翻译：\(error.localizedDescription)")
                }
            }
        }
        return summary
    }

    /// 存链接时正文没抓到：存一篇占位剪藏（格式照电脑 core/clip_compose.render_stub：标题是网址主机名加路径，
    /// 正文一句说明再接「阅读原文」，文件头 stub: true），带稍后再读。成功返回 nil，失败返回原因
    private func storeStub(_ e: ClipInbox.Entry, vault: Vault, notes: inout [String]) async -> String? {
        let text = Clips.renderStub(url: e.url, note: e.note, created: e.created)
        var name = Clips.fileName(title: LaterRule.stubTitle(e.url), day: DocTime.day(.at(e.created)))
        for n in 2..<100 where vault.exists("\(Clips.folder)/\(name)") || vault.deletedPending.contains("\(Clips.folder)/\(name)") {
            name = (name as NSString).deletingPathExtension.replacingOccurrences(of: #"_\d+$"#, with: "", options: .regularExpression) + "_\(n).md"
        }
        let path = "\(Clips.folder)/\(name)"
        do { try vault.addGenerated(path: path, text: text) } catch { return error.localizedDescription }
        if let msg = await deliver(path: path, content: text, images: [:], title: LaterRule.stubTitle(e.url), vault: vault) { notes.append(msg) }
        return nil
    }

    /// 手写的一段文字存进剪藏：没有原文链接，来源记「手写」（或填的出处）
    func saveText(title: String, text: String, source: String, vault: Vault) async -> Bool {
        guard !running else { say("正在收别的剪藏，等一下再存", sticky: true); return false }
        let body = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !body.isEmpty else { return false }
        running = true
        defer { running = false }
        var t = title.trimmingCharacters(in: .whitespacesAndNewlines)
        let guessed = t.isEmpty
        if guessed { t = String(body.split(separator: "\n").first.map(String.init)?.prefix(30) ?? "未命名") }
        let src = source.trimmingCharacters(in: .whitespacesAndNewlines)
        var a = Clipper.Article(url: "", title: t, source: src.isEmpty ? "手写" : src, published: "", markdown: body, images: [:],
                                titleGuessed: guessed ? true : nil)
        var notes: [String] = []
        let config = LLM.Config.load()
        say(config == nil ? "正在存" : "正在写摘要：\(t.prefix(20))")
        do {
            let saved = try await store(&a, note: "", created: Date(), dir: nil, vault: vault, config: config, notes: &notes)
            try? vault.addGenerated(path: Clips.indexPath, text: Clips.renderIndex(clipMetas(vault)))
            say((["存进剪藏：《\(saved)》" + (config == nil ? "（没填模型 Key，没写摘要）" : "")] + notes).joined(separator: "。"),
                sticky: !notes.isEmpty, result: true)
            return true
        } catch {
            say("没存成：\(error.localizedDescription)", sticky: true)
            return false
        }
    }

    /// 纯图片的文章给模型看的图：最多 6 张，缩到长边 1280，太大了模型接口不收
    private static func shots(_ a: Clipper.Article, dir: URL) -> [Data] {
        a.images.keys.sorted().prefix(6).compactMap { name in
            guard let img = UIImage(contentsOfFile: dir.appending(path: name).path) else { return nil }
            let scale = min(1, 1280 / max(img.size.width, img.size.height))
            let size = CGSize(width: img.size.width * scale, height: img.size.height * scale)
            return UIGraphicsImageRenderer(size: size).jpegData(withCompressionQuality: 0.7) { _ in img.draw(in: CGRect(origin: .zero, size: size)) }
        }
    }

    /// 进度（翻译到第几段）或者出错（sticky）
    func setStatus(_ s: String?, sticky: Bool = false) { say(s, sticky: sticky) }

    /// 一个剪藏式文件夹里的各篇（默认剪藏；论文传 PathRules.paperFolder）。
    /// 传一个订阅的文件夹（写摘要时选标签用）：剪藏的各篇，加上这个订阅里手机上有文件的文章（同电脑批次 9 的「剪藏标签并上本文件夹标签」）
    func clipMetas(_ vault: Vault, folder: String = Clips.folder) -> [ClipMeta] {
        let paths: [String]
        if folder == PathRules.paperFolder { paths = vault.library.papers.map(\.path) }
        else if PathRules.isFeedFolder(folder) {
            paths = vault.library.clips.map(\.path) + (vault.library.show(folder)?.episodes.compactMap(\.articlePath) ?? [])
        } else { paths = vault.library.clips.map(\.path) }
        return paths.compactMap { ClipCache.note($0, root: Vault.root)?.meta }
    }

    /// 交给电脑存进笔记库（图片电脑按原地址自己下）。连不上 GitHub 或太长的放发件箱，接数据线时交。
    /// 存到哪个文件夹由 path 定（剪藏或论文，电脑 core/remote_tasks 按路径认），图片键也是那个文件夹的 attachments/
    func deliver(path: String, content: String, images: [String: String], title: String, vault: Vault) async -> String? {
        // 存的过程中（写摘要、翻译要一阵）手机上已经删了：不交了，免得电脑建出来以后它又回到手机
        guard !vault.deletedPending.contains(path) else { return nil }
        // 记一条待确认的修改（手机上新建的一篇，created）：交出去的任务带 new，电脑那边同名的另一篇判 taken 时
        // 手机换个名字重交（Vault.moveNewFile）；电脑收下之前，同步过来的文件盖不掉手机这一篇
        var rec = PendingEdits.Record(content: content, bases: [], editedAt: Int64(Date().timeIntervalSince1970 * 1000), taskIDs: [],
                                      created: true)
        rec.images = images
        vault.setPending(path, rec)
        var spec = vault.pendingTask(path, rec, images: images)
        spec.title = "存进笔记库：\(title)"
        do {
            let (route, id) = try await vault.submitTaskWithID(spec)
            if vault.pending[path]?.editedAt == rec.editedAt { vault.setPending(path, PendingEdits.submitted(rec, taskID: id)) }
            return vault.api != nil && route.fellBack ? "《\(title)》GitHub 交不过去，已放进发件箱，下次接数据线同步时存进电脑" : nil
        } catch {
            return "《\(title)》手机上已经存好；交给电脑时出错：\(error.localizedDescription)"
        }
    }
}

enum ClipSort: String, CaseIterable, Identifiable {
    case clipped, published, name
    var id: String { rawValue }
    var label: String {
        switch self {
        case .clipped: "按收录时间"
        case .published: "按发布时间"
        case .name: "按文章名称"
        }
    }

    /// 按排序键倒序排：每篇的键只算一次。写成 sorted { key($0) > key($1) } 的话每比较一次算两遍键（解析日期），
    /// 几百篇就是上万次，书架会卡
    static func descending(_ metas: [ClipMeta], by key: (ClipMeta) -> String) -> [ClipMeta] {
        metas.map { (key($0), $0) }.sorted { $0.0 > $1.0 }.map(\.1)
    }

    /// 「按收录时间」排（倒序用）：收录那一刻，只知道哪天的排在同一天有时刻的后面，再按路径。
    /// 跟电脑 core/clips.order_clipped、Mac 应用 ClipSort 一样
    static func clippedKey(_ m: ClipMeta) -> String {
        DocTime.sortKey(at: m.clippedAt, day: m.clipped) + "|" + (m.path as NSString).lastPathComponent
    }

    /// 「按发布时间」排（倒序用）：发表那一刻；只知道哪天的排在同一天有时刻的后面；一样的再按收录时间、路径。
    /// 不知道发表时间的按收录时间算
    static func publishedKey(_ m: ClipMeta) -> String {
        let first = m.published.isEmpty && m.publishedAt.isEmpty
            ? DocTime.sortKey(at: m.clippedAt, day: m.clipped) : DocTime.sortKey(at: m.publishedAt, day: m.published)
        return first + "|" + clippedKey(m)
    }
}

/// 综合小结里加入剪藏以外的文章：节目的小结、信息跟进、报告
struct OtherArticlesPicker: View {
    @Binding var picked: [String]
    @Environment(Vault.self) private var vault
    @Environment(\.palette) private var p
    @Environment(\.dismiss) private var dismiss
    @State private var query = ""

    private var rows: [(path: String, title: String, meta: String)] {
        let q = query.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let eps = vault.library.allEpisodes.filter { q.isEmpty || $0.title.lowercased().contains(q) || $0.showName.lowercased().contains(q) }
            .sorted { ($0.date, $0.id) > ($1.date, $1.id) }.compactMap { e -> (String, String, String)? in
                (e.notePath ?? e.articlePath ?? e.speechPath ?? e.transcriptPath).map { ($0, e.title, "\(e.showName)　\(Dates.label(e.date))") }
            }
        let docs = vault.library.reports.filter { q.isEmpty || $0.title.lowercased().contains(q) }.map { ($0.path, $0.title, $0.source) }
        return Array((eps + docs).prefix(120))
    }

    var body: some View {
        NavigationStack {
            List(rows, id: \.path) { r in
                Button {
                    if let i = picked.firstIndex(of: r.path) { picked.remove(at: i) }
                    else if picked.count < ReviewRunner.maxPicked { picked.append(r.path) }
                } label: {
                    HStack(alignment: .top, spacing: 12) {
                        Image(systemName: picked.contains(r.path) ? "checkmark.circle.fill" : "circle")
                            .foregroundStyle(picked.contains(r.path) ? p.accent : p.ink2)
                        VStack(alignment: .leading, spacing: 3) {
                            Text(Markdown.latinQuotes(r.title)).font(.system(size: 15)).foregroundStyle(p.ink).lineLimit(2)
                            Text(r.meta).font(.system(size: 12.5)).foregroundStyle(p.ink2)
                        }
                    }
                }
                .listRowBackground(Color.clear)
            }
            .overlay {
                if rows.isEmpty {
                    let q = query.trimmingCharacters(in: .whitespacesAndNewlines)
                    Text(q.isEmpty ? "还没有节目、信息或报告的文章" : "没找到「\(q)」").font(.system(size: 14)).foregroundStyle(p.ink2)
                }
            }
            .listStyle(.plain)
            .scrollContentBackground(.hidden)
            .background(p.paper.ignoresSafeArea())
            .searchable(text: $query, placement: .navigationBarDrawer(displayMode: .always), prompt: "搜标题或节目")
            .navigationTitle("加入其他文章").navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("完成") { dismiss() } } }
        }
    }
}

/// 书架上的「剪藏」：粘贴链接存一篇、正在收进来的进度、按标签筛、列表
struct ClipShelf: View {
    @Environment(Vault.self) private var vault
    @Environment(ReadState.self) private var readState
    @Environment(LocalJobs.self) private var jobs
    @Environment(\.palette) private var p
    @State private var processor = ClipProcessor.shared
    @State private var tag: String?
    @State private var metas: [ClipMeta] = []
    @State private var adding = false
    /// 挑几篇写综合小结：挑的时候点一篇是勾选，不是打开
    @State private var picking = false
    @State private var picked: [String] = []
    @State private var pickNote: String?
    @State private var addingOthers = false
    @State private var deleting: Doc?
    @State private var writing = false
    @State private var moving: ClipMeta?
    @State private var renaming: ClipMeta?
    @State private var remarking: ClipMeta?
    /// 书架右上角菜单点了「挑几篇写综合小结」
    var pickRequest: Binding<Bool> = .constant(false)
    /// 书架的「星标」分类：只列加了星标的，标签和篇数也只算这些
    var onlyStarred = false
    /// 星标里还有剪藏以外的（列在上面）：没有星标剪藏时不再提示「还没有星标」
    var othersStarred = false
    /// 列哪个剪藏式文件夹：剪藏（默认）或论文（书架的「论文」页签，列表、长按菜单都一样，只是数据换成论文）
    var folder: String = Clips.folder
    private var isPapers: Bool { folder == PathRules.paperFolder }
    /// 星标分类列剪藏和论文里加了星标的；别的时候只列 folder 那个文件夹的
    private func loadMetas() -> [ClipMeta] {
        onlyStarred ? processor.clipMetas(vault) + processor.clipMetas(vault, folder: PathRules.paperFolder) : processor.clipMetas(vault, folder: folder)
    }
    private var pool: [ClipMeta] { onlyStarred ? metas.filter(\.starred) : metas }
    @AppStorage("clips.sort") private var sort = ClipSort.clipped.rawValue

    /// 置顶的排在最前，其余按选的排序
    private var sorted: [ClipMeta] {
        let all = sortedByChoice
        return all.filter(\.pinned) + all.filter { !$0.pinned }
    }

    private var sortedByChoice: [ClipMeta] {
        let name = { (m: ClipMeta) in m.title.lowercased() }
        switch ClipSort(rawValue: sort) ?? .clipped {
        case .clipped: return ClipSort.descending(metas, by: ClipSort.clippedKey)
        case .published: return ClipSort.descending(metas, by: ClipSort.publishedKey)
        case .name: return metas.sorted { NameOrder.less(name($0), name($1)) }
        }
    }

    private var tags: [(String, Int)] {
        var c: [String: Int] = [:]
        for m in pool { for t in Set(m.tags) { c[t, default: 0] += 1 } }
        return c.sorted { ($0.value, $1.key) > ($1.value, $0.key) }
    }

    var body: some View {
        Group {
            // 粘贴、手写、综合小结都在书架右上角的 + 里；这里只在收东西时显示进度
            if processor.running {
                HStack(spacing: 8) { ProgressView(); Text(isPapers ? "正在收进论文" : "正在收进剪藏").font(.system(size: 13)).foregroundStyle(p.ink2) }
                    .listRowBackground(Color.clear).listRowSeparator(.hidden)
            }

            if picking { pickBar }
            if let pickNote {
                Text(pickNote).font(.system(size: 13)).foregroundStyle(p.ink2)
                    .listRowBackground(Color.clear).listRowSeparator(.hidden)
            }

            if let s = processor.status {
                // 失败、部分失败的提示一直留着，点一下关掉；成功的过几秒自己消失
                HStack(alignment: .top, spacing: 8) {
                    Text(s).font(.system(size: 13)).foregroundStyle(p.ink2)
                    if processor.statusSticky {
                        Spacer(minLength: 0)
                        Image(systemName: "xmark").font(.system(size: 11, weight: .semibold)).foregroundStyle(p.ink2).padding(.top, 3)
                    }
                }
                .contentShape(Rectangle())
                .onTapGesture { if processor.statusSticky { processor.dismissStatus() } }
                .accessibilityAddTraits(processor.statusSticky ? .isButton : [])
                .accessibilityHint(processor.statusSticky ? "关掉这条提示" : "")
                .listRowBackground(Color.clear).listRowSeparator(.hidden)
                .animation(.motion(), value: s)
            }

            if metas.isEmpty {
                Text(isPapers ? "还没有论文。点右上角的 +，在「论文」下面粘贴链接（arXiv、PDF 链接）或选 PDF 文件。" : "在微信、Safari 里看到想留的文章：分享 → Spark → 「存到剪藏」。也可以复制链接后点右上角的 +。")
                    .font(.system(size: 13.5)).foregroundStyle(p.ink2).lineSpacing(3)
                    .listRowBackground(Color.clear).listRowSeparator(.hidden)
            } else if pool.isEmpty {
                if !othersStarred {
                    Text("还没有星标。读文章、单集时点底下的星，或者在剪藏列表里把一篇往右滑，就会收到这里。")
                        .font(.system(size: 13.5)).foregroundStyle(p.ink2).lineSpacing(3)
                        .listRowBackground(Color.clear).listRowSeparator(.hidden)
                }
            } else {
                // 标签和排序放一行：排序只是个小图标，不单独占一行
                HStack(spacing: 8) {
                    ScrollView(.horizontal, showsIndicators: false) {
                        HStack(spacing: 8) {
                            chip(nil, "全部 \(pool.count)")
                            ForEach(tags, id: \.0) { t, n in chip(t, "\(t) \(n)") }
                        }
                    }
                    .contentMargins(.horizontal, 0, for: .scrollContent)   // 外面那栏的边距不要再叠一层
                    SortMenu(options: ClipSort.allCases.map { ($0.rawValue, $0.label) }, selection: $sort)
                }
                .listRowBackground(Color.clear).listRowSeparator(.hidden)
                .deleteReviewDialog($deleting) { pickNote = $0 }   // 挂在一行上：挂在整组上会每行各弹一次
                let rows = sorted.filter { (tag == nil || $0.tags.contains(tag!)) && (!onlyStarred || $0.starred) }
                let _ = CrashLog.list(onlyStarred ? "书架·星标" : isPapers ? "书架·论文" : "书架·剪藏", rows.map(\.id))
                ForEach(rows) { m in
                    if picking {
                        Button { toggle(m.path) } label: {
                            HStack(alignment: .top, spacing: 12) {
                                Image(systemName: picked.contains(m.path) ? "checkmark.circle.fill" : "circle")
                                    .font(.system(size: 21)).foregroundStyle(picked.contains(m.path) ? p.accent : p.ink2)
                                    .padding(.top, 2)
                                clipRow(m)
                            }
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .accessibilityAddTraits(picked.contains(m.path) ? .isSelected : [])
                        .listRowBackground(Color.clear).listRowSeparatorTint(p.rule)
                    } else {
                        PlainLink(value: m.doc) { clipRow(m) }
                            .listRowBackground(Color.clear).listRowSeparatorTint(p.rule)
                            // 跟「备忘录」一样：右滑置顶、星标；左滑删除、移到主题、分享
                            .swipeActions(edge: .leading, allowsFullSwipe: true) {
                                Button { Task { await flip(m, "pinned") } } label: {
                                    Label(m.pinned ? "取消置顶" : "置顶", systemImage: m.pinned ? "pin.slash.fill" : "pin.fill")
                                }.tint(.orange)
                                Button { Task { await flip(m, "starred") } } label: {
                                    Label(m.starred ? "取消星标" : "星标", systemImage: m.starred ? "star.slash.fill" : "star.fill")
                                }.tint(.yellow)
                            }
                            .swipeActions(edge: .trailing, allowsFullSwipe: false) {
                                Button(role: .destructive) { deleting = m.doc } label: { Label("删除", systemImage: "trash.fill") }
                                Button { moving = m } label: { Label("移到", systemImage: "folder.fill") }.tint(.purple)
                                share(m) { Label("分享", systemImage: "square.and.arrow.up.fill") }.tint(.blue)
                            }
                            .contextMenu {
                                Button(m.pinned ? "取消置顶" : "置顶", systemImage: m.pinned ? "pin.slash" : "pin") { Task { await flip(m, "pinned") } }
                                Button(m.starred ? "取消星标" : "加星标", systemImage: m.starred ? "star.slash" : "star") { Task { await flip(m, "starred") } }
                                Button(m.isLater ? "移出稍后再读" : "稍后再读", systemImage: m.isLater ? "clock.badge.xmark" : "clock") {
                                    Task { await edit(m) { LaterRule.with($0, on: !m.isLater, value: LaterRule.now()) } }
                                }
                                if DocEdit.editable(m.path) {
                                    Button("改名称", systemImage: "pencil") { renaming = m }
                                    Button(m.note.isEmpty ? "写备注…" : "改备注…", systemImage: "note.text") { remarking = m }
                                }
                                Button("移到主题…", systemImage: "folder") { moving = m }
                                share(m) { Label("分享", systemImage: "square.and.arrow.up") }
                                Button("删除", systemImage: "trash", role: .destructive) { deleting = m.doc }
                            }
                    }
                }
            }
        }
        .task(id: "\(folder)|\(vault.library.clips.count)|\(vault.library.papers.count)") { metas = loadMetas() }
        .onChange(of: pickRequest.wrappedValue) { _, want in
            guard want else { return }
            picking = true; picked = []; pickNote = nil
            pickRequest.wrappedValue = false
        }
        .sheet(isPresented: $addingOthers) { OtherArticlesPicker(picked: $picked) }
        .sheet(item: $renaming) { m in
            RenameSheet(current: m.title) { t in Task { await edit(m) { DocEdit.retitled($0, t) } } }
        }
        .sheet(item: $remarking) { m in
            RemarkSheet(what: "这篇", current: vault.localText(m.path).map(RemarkOps.fileNote) ?? m.note) { raw in
                switch RemarkOps.check(raw) {
                case .tooLong(let c): return RemarkStore.Outcome.tooLong(c).message
                case .ok(let n):
                    guard vault.localText(m.path)?.hasPrefix("---\n") == true else { return "这篇还没下载到手机上，或文件没有文件头，写不了备注" }
                    Task { await edit(m) { DocEdit.noted($0, n) } }
                    return nil
                }
            }
        }
        .sheet(item: $moving) { m in
            MoveToTopicSheet(meta: m, allTags: tags.map(\.0)) { new in Task { await retag(m, new) } }
                .presentationDetents([.medium, .large])
        }
        .sheet(isPresented: $writing) {
            TextClipSheet { title, text, source in
                Task {
                    if await processor.saveText(title: title, text: text, source: source, vault: vault) { metas = loadMetas() }
                }
            }
        }
        .task { await processor.run(vault: vault) }
    }

    private func clipRow(_ m: ClipMeta) -> some View {
                        VStack(alignment: .leading, spacing: 4) {
                            HStack {
                                Text(m.source.isEmpty ? PathRules.kindName(folder) : m.source).font(.system(size: 12.5)).foregroundStyle(p.ink2)
                                if m.pinned {
                                    Image(systemName: "pin.fill").font(.system(size: 11)).foregroundStyle(.orange).accessibilityLabel("置顶")
                                }
                                if m.starred {
                                    Image(systemName: "star.fill").font(.system(size: 11)).foregroundStyle(.orange).accessibilityLabel("星标")
                                }
                                if m.isLater { LaterBadge() }
                                if !m.note.isEmpty { RemarkMark() }
                                if m.stub { StubBadge() }
                                PendingBadge(path: m.path)
                                Spacer()
                                Text(sort == ClipSort.published.rawValue && !m.published.isEmpty
                                     ? "发布于 \(Dates.label(m.published.replacingOccurrences(of: "-", with: "")))"
                                     : Dates.label(m.clipped.replacingOccurrences(of: "-", with: ""))).font(.system(size: 12.5)).foregroundStyle(p.ink2)
                            }
                            Text(Markdown.latinQuotes(m.title)).font(.heading(16.5)).foregroundStyle(p.ink).lineSpacing(3)
                            if !m.tldr.isEmpty {
                                Text(m.tldr).font(.system(size: 13.5)).foregroundStyle(p.ink2).lineLimit(2)
                            }
                        }
                        .padding(.vertical, 4)
    }

    // MARK: 综合小结

    private var pickBar: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(picked.isEmpty ? "点文章勾选，挑 2 到 \(ReviewRunner.maxPicked) 篇放在一起写一份小结。可以先用上面的标签筛。"
                                : "已选 \(picked.count) 篇" + (picked.count < 2 ? "，再挑至少 1 篇" : ""))
                .font(.system(size: 13.5)).foregroundStyle(p.ink2)
            Button { addingOthers = true } label: { Text("加入节目、信息、报告（已选 \(picked.filter { !Clips.isClip($0) }.count) 篇）").tapTarget() }
                .font(.system(size: 14)).foregroundStyle(p.accent).buttonStyle(.borderless)
            HStack(spacing: 10) {
                Button { Task { await summarize() } } label: {
                    Text(jobs.canRun ? "在手机上写" : (vault.api == nil ? "放进发件箱" : "交给电脑写"))
                        .font(.system(size: 15, weight: .semibold)).frame(maxWidth: .infinity, minHeight: 44)
                        .foregroundStyle(p.paper).background(p.accent, in: RoundedRectangle(cornerRadius: 10))
                }
                .buttonStyle(.plain)
                .disabled(picked.count < 2)
                .opacity(picked.count < 2 ? 0.4 : 1)
                Button { picking = false; picked = [] } label: {
                    Text("取消").font(.system(size: 15)).frame(minWidth: 72, minHeight: 44)
                        .foregroundStyle(p.accent).overlay(RoundedRectangle(cornerRadius: 10).stroke(p.accent))
                }
                .buttonStyle(.plain)
            }
        }
        .padding(14)
        .background(p.paper2, in: RoundedRectangle(cornerRadius: 12))
        .overlay(RoundedRectangle(cornerRadius: 12).stroke(p.rule))
        .listRowBackground(Color.clear).listRowSeparator(.hidden)
    }

    private func toggle(_ path: String) {
        if let i = picked.firstIndex(of: path) {
            picked.remove(at: i)
        } else if picked.count < ReviewRunner.maxPicked {
            picked.append(path)
        } else {
            pickNote = "一次最多 \(ReviewRunner.maxPicked) 篇。"
        }
    }

    /// 手机上填了模型就在手机上写（排进「在手机上生成」的队列），不然交给电脑
    private func summarize() async {
        let title = "综合小结：\(picked.count) 篇"
        if jobs.canRun {
            pickNote = (jobs.busy ? "手机上正在生成别的，这份排在后面。" : "开始写了。") + "进度和写好的小结在「复盘」页。"
            jobs.picked(paths: picked, title: title, vault: vault)
        } else {
            do {
                let route = try await vault.submitTask(SparkTask.picked(picked, title: title))
                pickNote = vault.routeNote(route) + "写好后在「复盘」页。"
            } catch {
                pickNote = "没交出去：\(error.localizedDescription)"
                return
            }
        }
        picking = false
        picked = []
    }

    /// 置顶、星标：改文件头里的开关，存好交给电脑
    private func flip(_ m: ClipMeta, _ key: String) async {
        let on = key == "pinned" ? !m.pinned : !m.starred
        await edit(m) { DocEdit.flagged($0, key, on) }
    }

    /// 移到别的主题：换标签，索引跟着重写
    private func retag(_ m: ClipMeta, _ tags: [String]) async {
        await edit(m) { DocEdit.retagged($0, tags) }
        vault.rewriteClipIndex(m.path)   // 这篇所在文件夹（剪藏或论文）的索引
    }

    private func edit(_ m: ClipMeta, _ change: (String) -> String) async {
        guard let text = vault.localText(m.path) else { return }
        do {
            try await vault.saveEdited(path: m.path, text: change(text))
            metas = loadMetas()
        } catch {
            pickNote = "没存上：\(error.localizedDescription)"
        }
    }

    /// 分享：有原文链接分享链接，手写的分享正文
    @ViewBuilder
    private func share<L: View>(_ m: ClipMeta, @ViewBuilder label: @escaping () -> L) -> some View {
        DocShare(title: m.title, url: m.url, tldr: m.tldr,
                 text: { vault.localText(m.path).flatMap { RX.first(#"(?s)\n## 正文\n+(.*)"#, $0) } ?? m.tldr }, label: label)
    }

    private func chip(_ t: String?, _ label: String) -> some View {
        let on = tag == t
        return Button { tag = t } label: {
            Text(label).font(.system(size: 13.5)).padding(.horizontal, 12).frame(minHeight: 34)
                .foregroundStyle(on ? p.paper : p.ink)
                .background(on ? p.accent : .clear, in: Capsule())
                .overlay(Capsule().stroke(on ? p.accent : p.rule))
                .tapTarget()
        }
        .buttonStyle(.plain)
    }

    private func clip(_ text: String) async {
        guard let url = SparkTask.firstURL(in: text) else {
            processor.setStatus("剪贴板里没有链接。先在微信或浏览器里复制文章链接。", sticky: true)
            return
        }
        adding = true
        defer { adding = false }
        do {
            _ = try ClipInbox.add(url: url, note: "")
            await processor.run(vault: vault)
        } catch {
            processor.setStatus(error.localizedDescription, sticky: true)
        }
    }
}

/// 手写一段存进剪藏：标题可空（空着用第一行），出处可空（空着记「手写」）
struct TextClipSheet: View {
    let onSave: (_ title: String, _ text: String, _ source: String) -> Void
    @Environment(\.palette) private var p
    @Environment(\.dismiss) private var dismiss
    @State private var title = ""
    @State private var text = ""
    @State private var source = ""
    @FocusState private var focus: Bool

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    TextField("标题（可不填，用第一行）", text: $title)
                    TextField("出处（可不填，比如书名、谁说的）", text: $source)
                }
                Section {
                    TextField("想存下来的一段文字", text: $text, axis: .vertical)
                        .lineLimit(8...30).focused($focus)
                } footer: {
                    Text("存成一篇剪藏，跟别的剪藏一样能划重点、批注、加星标。填了模型 Key 会写摘要、打标签。")
                }
            }
            .scrollContentBackground(.hidden)
            .background(p.paper.ignoresSafeArea())
            .navigationTitle("手写一段").navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("取消") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("存进剪藏") { onSave(title, text, source); dismiss() }
                        .disabled(text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }
            }
        }
        .onAppear { focus = true }
    }
}

/// 移到主题：勾选这篇归在哪几个主题下（就是标签），也可以新建一个
struct MoveToTopicSheet: View {
    let meta: ClipMeta
    let allTags: [String]
    let onSave: ([String]) -> Void
    @Environment(\.palette) private var p
    @Environment(\.dismiss) private var dismiss
    @State private var picked: [String] = []
    @State private var newTag = ""

    var body: some View {
        NavigationStack {
            List {
                Section {
                    HStack {
                        TextField("新主题", text: $newTag).submitLabel(.done).onSubmit(addNew)
                        Button("添加", action: addNew).disabled(newTag.trimmingCharacters(in: .whitespaces).isEmpty)
                    }
                } footer: {
                    Text("一篇可以归在几个主题下。剪藏列表上方按主题筛，索引也按主题归组。")
                }
                Section("主题") {
                    ForEach(Array(Set(allTags + picked)).sorted { a, b in
                        (allTags.firstIndex(of: a) ?? Int.max, a) < (allTags.firstIndex(of: b) ?? Int.max, b)
                    }, id: \.self) { t in
                        Button {
                            if let i = picked.firstIndex(of: t) { picked.remove(at: i) } else { picked.append(t) }
                        } label: {
                            HStack {
                                Text(t).foregroundStyle(p.ink)
                                Spacer()
                                if picked.contains(t) { Image(systemName: "checkmark").foregroundStyle(p.accent) }
                            }
                            .contentShape(Rectangle())
                        }
                        .accessibilityAddTraits(picked.contains(t) ? .isSelected : [])
                    }
                }
            }
            .scrollContentBackground(.hidden)
            .background(p.paper.ignoresSafeArea())
            .navigationTitle("移到主题").navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("取消") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("完成") { onSave(picked); dismiss() }.disabled(picked == meta.tags)
                }
            }
        }
        .onAppear { picked = meta.tags }
    }

    private func addNew() {
        let t = newTag.trimmingCharacters(in: .whitespaces)
        guard !t.isEmpty else { return }
        if !picked.contains(t) { picked.append(t) }
        newTag = ""
    }
}

/// 信息跟进里的一条右滑「存进剪藏」：按原文链接重新抓全文和图片，跟分享进来的剪藏走同一套
struct SaveToClips: ViewModifier {
    let episode: Episode
    @Environment(Vault.self) private var vault
    @Environment(\.palette) private var p
    @State private var message: String?

    /// 只有信息跟进的文章（网页、公众号）能存；播客、视频不是文章
    private var url: String? {
        guard episode.kind == .track, let u = URL(string: episode.url), ["http", "https"].contains(u.scheme ?? "") else { return nil }
        return episode.url
    }

    func body(content: Content) -> some View {
        if let url {
            content
                .swipeActions(edge: .leading, allowsFullSwipe: true) {
                    Button { save(url) } label: { Label("存进剪藏", systemImage: "bookmark.fill") }.tint(p.accent)
                }
                .contextMenu {
                    Button("存进剪藏", systemImage: "bookmark") { save(url) }
                }
                .alert(message ?? "", isPresented: Binding(get: { message != nil }, set: { if !$0 { message = nil } })) {
                    Button("好", role: .cancel) {}
                }
        } else {
            content
        }
    }

    private func save(_ url: String) {
        let processor = ClipProcessor.shared
        if processor.clipMetas(vault).contains(where: { ClipLink.same($0.url, url) }) {
            message = "这篇已经在剪藏里了"
            return
        }
        do {
            _ = try ClipInbox.add(url: url, note: "")
            message = "已加入剪藏，正在抓全文和图片。进度在「剪藏」里。"
            Task { await processor.run(vault: vault) }
        } catch {
            message = "没存上：\(error.localizedDescription)"
        }
    }
}

extension View {
    func saveToClips(_ e: Episode) -> some View { modifier(SaveToClips(episode: e)) }
}

/// 「最新」「书架」右上角的 +：粘贴链接存进剪藏、论文（粘贴链接、选 PDF 文件）、写一条笔记（随手记）、处理链接、检查订阅
struct AddMenu: View {
    /// 书架上多一项「挑几篇写综合小结」
    var onSummary: (() -> Void)? = nil
    @Environment(Vault.self) private var vault
    @Environment(\.palette) private var p
    @State private var writing = false
    @State private var newTask: Int?
    @State private var message: String?
    @State private var pickingPDF = false

    var body: some View {
        Menu {
            Button("粘贴链接，存进剪藏", systemImage: "doc.on.clipboard") { pasteLink() }
            Button("粘贴链接，稍后再读", systemImage: "clock") { pasteLink(later: true) }
            Section("论文") {
                Button("粘贴链接", systemImage: "link.badge.plus") { pastePaper() }
                Button("选 PDF 文件", systemImage: "doc.badge.plus") { pickingPDF = true }
            }
            Button("写一条笔记", systemImage: "square.and.pencil") { writing = true }
            if let onSummary {
                Button("挑几篇写综合小结", systemImage: "checklist.checked") { onSummary() }
            }
            Divider()
            Button("处理视频或播客…", systemImage: "link") { newTask = 0 }
            Button("检查订阅更新…", systemImage: "arrow.clockwise") { newTask = 1 }
        } label: {
            Image(systemName: "plus").font(.system(size: 17, weight: .semibold))
        }
        .accessibilityLabel("添加")
        .sheet(isPresented: $writing) {
            // 手写的不再存成剪藏：存成一条随手记（Spark/笔记/），以后能改
            JottingEditor(path: nil) { _ in message = "已保存，在「书架 → 随手记」里。" }
        }
        .sheet(item: Binding(get: { newTask.map(TaskKind.init) }, set: { newTask = $0?.id })) { k in
            NewTaskView(initialKind: k.id)
        }
        .alert(message ?? "", isPresented: Binding(get: { message != nil }, set: { if !$0 { message = nil } })) {
            Button("好", role: .cancel) {}
        }
        .sheet(isPresented: $pickingPDF) {
            PDFPicker { url in pickedPDF(url) }.ignoresSafeArea()
        }
    }

    private struct TaskKind: Identifiable { let id: Int }

    /// 论文页签的「粘贴链接」：任何链接都存为论文（已经有的不再存）
    private func pastePaper() {
        guard let url = SparkTask.firstURL(in: UIPasteboard.general.string ?? "") else {
            message = "剪贴板里没有链接。先复制论文的链接（arXiv 或 PDF）。"
            return
        }
        addPaper(url)
    }

    private func addPaper(_ url: String, later: Bool = false) {
        if let old = ClipProcessor.shared.existingPaper(vault, arxiv: Paper.arxivID(url), url: url, pdf: nil) {
            message = "这篇论文已经有了：《\(old.title)》"
            return
        }
        do {
            _ = try ClipInbox.addPaper(url: url, later: later)
            message = "已存为论文，正在取内容。进度在「书架 → 论文」里。"
            Task { await ClipProcessor.shared.run(vault: vault) }
        } catch {
            message = "没存上：\(error.localizedDescription)"
        }
    }

    /// 「选 PDF 文件」选好了：拷进收件箱，取字、写摘要在 ClipProcessor 里做。原件只留在这台手机上，不交给电脑
    private func pickedPDF(_ url: URL) {
        let scoped = url.startAccessingSecurityScopedResource()
        defer { if scoped { url.stopAccessingSecurityScopedResource() } }
        do {
            _ = try ClipInbox.addFile(url, name: url.lastPathComponent)
            message = "已收下这份 PDF，正在取字。进度在「书架 → 论文」里。原件只留在这台手机上。"
            Task { await ClipProcessor.shared.run(vault: vault) }
        } catch {
            message = "没存上：\(error.localizedDescription)"
        }
    }

    /// later：存进剪藏的同时放进稍后再读；正文抓不到时先存一篇占位剪藏（ClipProcessor.run）
    private func pasteLink(later: Bool = false) {
        guard let url = SparkTask.firstURL(in: UIPasteboard.general.string ?? "") else {
            message = "剪贴板里没有链接。先在微信或浏览器里复制文章链接。"
            return
        }
        // arXiv 链接、PDF 链接存为论文（内容是 PDF 的链接抓到后才知道，ClipProcessor.run 里转过去）
        if Paper.isPaperLink(url) { addPaper(url, later: later); return }
        if let old = ClipProcessor.shared.clipMetas(vault).first(where: { ClipLink.same($0.url, url) }) {
            guard later else { message = "这篇已经在剪藏里了"; return }
            // 已经存过的：直接放进稍后再读，不再存第二份
            if old.isLater { message = "这篇已经在稍后再读里了"; return }
            Task {
                message = await vault.setLater(path: old.path, on: true) ?? "这篇已经在剪藏里，已放进稍后再读。"
            }
            return
        }
        do {
            _ = try ClipInbox.add(url: url, note: "", later: later)
            message = later ? "已加入稍后再读，正在抓全文和图片；抓不到时先存一篇占位，之后在阅读页点「补抓正文」。进度在「书架 → 剪藏」里。"
                            : "已加入剪藏，正在抓全文和图片。进度在「书架 → 剪藏」里。"
            Task { await ClipProcessor.shared.run(vault: vault) }
        } catch {
            message = "没存上：\(error.localizedDescription)"
        }
    }
}


/// 分享一篇文档（剪藏列表和阅读页「更多」共用）：有 http(s) 原文网址分享网址，没有就分享「标题 + 正文」
struct DocShare<L: View>: View {
    let title: String
    let url: String
    let tldr: String
    let text: () -> String
    @ViewBuilder let label: () -> L

    /// 正文最多带这么多字，超出截断加「…」
    static var maxChars: Int { 20_000 }

    static func capped(_ s: String) -> String {
        let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
        return t.count > maxChars ? String(t.prefix(maxChars)) + "…" : t
    }

    /// 阅读页用：「## 正文」一节；没有这一节就用去掉文件头后的全文
    static func articleBody(_ text: String) -> String {
        if let b = RX.first(#"(?s)\n## 正文\n+(.*)"#, text) { return b }
        if text.hasPrefix("---\n"), let end = text.range(of: "\n---\n", range: text.index(text.startIndex, offsetBy: 4)..<text.endIndex) {
            return String(text[end.upperBound...])
        }
        return text
    }

    static func webURL(_ url: String) -> URL? {
        guard let u = URL(string: url), u.scheme?.hasPrefix("http") == true else { return nil }
        return u
    }

    var webURL: URL? { Self.webURL(url) }

    /// 阅读页的分享面板用：有网址是 [网址, 一句话摘要（有才带）]，没有网址是 ["标题\n\n正文"]。拼法同 body 里的 ShareLink
    static func activityItems(title: String, url: String, tldr: String, text: () -> String) -> [Any] {
        if let u = webURL(url) { return tldr.isEmpty ? [u] : [u, tldr] }
        return ["\(title)\n\n\(text().trimmingCharacters(in: .whitespacesAndNewlines))"]
    }

    var body: some View {
        if let u = webURL {
            if tldr.isEmpty {
                ShareLink(item: u, subject: Text(title), label: label)
            } else {
                ShareLink(item: u, subject: Text(title), message: Text(tldr), label: label)
            }
        } else {
            ShareLink(item: "\(title)\n\n\(text().trimmingCharacters(in: .whitespacesAndNewlines))", subject: Text(title), label: label)
        }
    }
}


/// 一次分享：交给 ShareSheet 的内容和邮件主题
struct ShareRequest: Identifiable {
    let id = UUID()
    let items: [Any]
    let subject: String
}

/// 系统分享面板（UIActivityViewController）。放在 sheet 里弹，iPad 上是居中的表单，不用锚点
struct ShareSheet: UIViewControllerRepresentable {
    let request: ShareRequest

    func makeUIViewController(context: Context) -> UIActivityViewController {
        let c = UIActivityViewController(activityItems: request.items, applicationActivities: nil)
        c.setValue(request.subject, forKey: "subject")
        return c
    }

    func updateUIViewController(_ c: UIActivityViewController, context: Context) {}
}
