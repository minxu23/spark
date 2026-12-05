import SwiftUI
import WebKit

/// 带公式的文章：原生的 Text 排不了公式，整篇正文换成网页，用打包进 App 的 KaTeX 排版（跟电脑阅读页同一套）。
/// 认公式的规则跟 apps/read/server.py 的 _take_math 一字不差（tests/test_mobile_math_parity.py 对比）。
enum MathHTML {
    // MARK: 认公式

    static let pattern = #"(?<code>^```.*?^```[ \t]*$|`[^`\n]+`)|\$\$(?<block>[^$]+?)\$\$|(?<![\w.$\\])\$(?<inline>[^\s$](?:[^$\n]{0,298}[^\s$\\])?)\$(?![\w$])"#
    private static let re = try! NSRegularExpression(pattern: pattern, options: [.dotMatchesLineSeparators, .anchorsMatchLines])
    private static let mathy = #"[\\^_={]"#
    private static let shortVar = #"^[A-Za-z0-9 ,+\-*/<>()|.']{1,10}$"#

    static func looksMath(_ tex: String) -> Bool {
        if tex.range(of: #"[\x{4e00}-\x{9fff}]"#, options: .regularExpression) != nil { return false }
        if tex.range(of: mathy, options: .regularExpression) != nil { return true }
        return tex.range(of: shortVar, options: .regularExpression) != nil && tex.range(of: "[A-Za-z]{3}", options: .regularExpression) == nil
    }

    /// 公式换成占位符 SPARKMATH0X……，返回换好的文字和公式（是否单独成块、公式内容）
    static func take(_ body: String) -> (String, [(display: Bool, tex: String)]) {
        let ns = body as NSString
        var out = "", maths: [(display: Bool, tex: String)] = [], last = 0
        for m in re.matches(in: body, range: NSRange(location: 0, length: ns.length)) {
            out += ns.substring(with: NSRange(location: last, length: m.range.location - last))
            last = m.range.location + m.range.length
            let whole = ns.substring(with: m.range)
            func group(_ name: String) -> String? {
                let r = m.range(withName: name)
                return r.location == NSNotFound ? nil : ns.substring(with: r)
            }
            if group("code") != nil { out += whole; continue }
            let block = group("block")
            let tex = block ?? group("inline") ?? ""
            if tex.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || tex.contains("\n\n") || (block == nil && !looksMath(tex)) {
                out += whole
                continue
            }
            maths.append((block != nil, tex.trimmingCharacters(in: .whitespacesAndNewlines)))
            let key = "SPARKMATH\(maths.count - 1)X"
            if block != nil, alone(ns, m.range) { out += "\n\n\(key)\n\n" } else { out += key }
        }
        out += ns.substring(from: last)
        return (out, maths)
    }

    private static func alone(_ s: NSString, _ r: NSRange) -> Bool {
        let before = s.range(of: "\n", options: .backwards, range: NSRange(location: 0, length: r.location))
        let start = before.location == NSNotFound ? 0 : before.location + 1
        let afterStart = r.location + r.length
        let after = s.range(of: "\n", range: NSRange(location: afterStart, length: s.length - afterStart))
        let end = after.location == NSNotFound ? s.length : after.location
        let head = s.substring(with: NSRange(location: start, length: r.location - start))
        let tail = s.substring(with: NSRange(location: afterStart, length: end - afterStart))
        return head.trimmingCharacters(in: .whitespaces).isEmpty && tail.trimmingCharacters(in: .whitespaces).isEmpty
    }

    static func hasMath(_ blocks: [MDBlock]) -> Bool {
        blocks.contains { b in
            switch b {
            case .heading(_, let t), .paragraph(let t), .bullet(let t, _, _), .quote(let t): !take(t).1.isEmpty
            case .table(let h, let rows): !take((h + rows.flatMap { $0 }).joined(separator: "\n")).1.isEmpty
            default: false
            }
        }
    }

    // MARK: 拼网页

    private static func esc(_ s: String) -> String {
        s.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;")
            .replacingOccurrences(of: ">", with: "&gt;").replacingOccurrences(of: "\"", with: "&quot;")
    }

    private static func mathHTML(_ m: (display: Bool, tex: String)) -> String {
        m.display ? "<div class=\"math\">$$\(esc(m.tex))$$</div>" : "<span class=\"math\">\\(\(esc(m.tex))\\)</span>"
    }

    /// 行内的粗体、斜体、链接、图片、行内代码、高亮；公式和行内代码先换成占位符，里面的 * _ 不动
    static func inline(_ s: String) -> String {
        let (text, maths) = take(s)
        var codes: [String] = []
        var t = RX.sub(#"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]+))?\]\]"#, "$2", text)   // [[笔记|别名]] 只留字
        t = (try! NSRegularExpression(pattern: "`([^`\n]+)`")).matches(in: t, range: NSRange(location: 0, length: (t as NSString).length))
            .reversed().reduce(t) { acc, m in
                let ns = acc as NSString
                codes.append(ns.substring(with: m.range(at: 1)))
                return ns.replacingCharacters(in: m.range, with: "SPARKCODE\(codes.count - 1)X")
            }
        t = esc(t)
        t = RX.sub(#"!\[([^\]]*)\]\(&lt;?([^)\s]+?)(?:&gt;)?(?:\s+&quot;[^)]*&quot;)?\)"#, #"<img alt="$1" src="$2">"#, t)
        t = RX.sub(#"\[([^\]]+)\]\(&lt;?([^)\s]+?)(?:&gt;)?(?:\s+&quot;[^)]*&quot;)?\)"#, #"<a href="$2">$1</a>"#, t)
        t = RX.sub(#"\*\*(?=\S)(.+?)(?<=\S)\*\*"#, "<strong>$1</strong>", t)
        t = RX.sub(#"(?<![*\w])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![*\w])"#, "<em>$1</em>", t)
        t = RX.sub("~~(.+?)~~", "<del>$1</del>", t)
        t = RX.sub(MarkRule.pattern, "<mark>$1</mark>", t)
        // 批注号：上标小记号，批注的字在文末「批注」里（notesSection）
        t = RX.sub(#"\[\^note-(\d+)\]"#, "<sup class=\"fn\">$1</sup>", t)
        for (i, c) in codes.enumerated() { t = t.replacingOccurrences(of: "SPARKCODE\(i)X", with: "<code>\(esc(c))</code>") }
        for (i, m) in maths.enumerated() { t = t.replacingOccurrences(of: "SPARKMATH\(i)X", with: mathHTML(m)) }
        return t
    }

    /// 每个顶层块的网页 id：b + 块号（跟 MarkdownView 里的块号一样，目录、笔记跳转按它找）
    static func blockID(_ i: Int) -> String { "b\(i)" }

    /// 在一块的开头标签上加 id（不改版式）
    private static func tagged(_ html: String, _ i: Int) -> String {
        guard html.hasPrefix("<"), let end = html.firstIndex(where: { $0 == " " || $0 == ">" }) else { return html }
        return String(html[..<end]) + " id=\"\(blockID(i))\"" + String(html[end...])
    }

    /// hyphenate：两端对齐时，主要是拉丁字母的段和列表项标 lang="en"，CSS 才会断词加连字符。
    /// refs：参考文献一节的块范围（Markdown.referencesRange）：包进默认合上的 <details>，标题那块当 <summary>。
    /// notes：这篇的批注，接在文末（不占块号）
    static func body(_ blocks: [MDBlock], hyphenate: Bool = false, refs: Range<Int>? = nil, notes: [DocEdit.Note] = []) -> String {
        var parts = blocks.indices.map { tagged(block(blocks[$0], hyphenate: hyphenate), $0) }
        if let r = refs, r.lowerBound < parts.count, r.upperBound <= parts.count, !r.isEmpty {
            parts[r.lowerBound] = "<details class=\"refs\"><summary>" + parts[r.lowerBound] + "</summary>"
            parts[r.upperBound - 1] += "</details>"
        }
        return parts.joined(separator: "\n") + notesSection(notes)
    }

    /// 文末的「批注」：每条批注的号、批注的那段字、批注的话。只读
    static func notesSection(_ notes: [DocEdit.Note]) -> String {
        guard !notes.isEmpty else { return "" }
        let items = notes.map { n -> String in
            let quote = n.quote.isEmpty ? "" : "<div class=\"nq\">\(inline(n.quote))</div>"
            return "<li value=\"\(n.id)\">\(quote)<div>\(inline(n.text))</div></li>"
        }.joined()
        return "\n<section class=\"notes\"><h3>批注</h3><ol>\(items)</ol></section>"
    }

    private static func block(_ b: MDBlock, hyphenate: Bool) -> String {
        func lang(_ t: String) -> String { hyphenate && TextLanguage.isMainlyLatin(t) ? " lang=\"en\"" : "" }
        switch b {
        case .heading(let level, let text):
            return "<h\(level)>\(inline(text))</h\(level)>"
        case .paragraph(let text):
            let html = inline(text)
            return html.hasPrefix("<div class=\"math\">") && html.hasSuffix("</div>") ? html : "<p\(lang(text))>\(html)</p>"
        case .bullet(let text, let ordered, let depth):
            let mark = ordered.map { "\(esc($0))." } ?? (depth == 0 ? "•" : "◦")
            return "<div class=\"li\" style=\"margin-left:\(Double(depth) * 1.2)em\"><span class=\"mk\">\(mark)</span><div\(lang(text))>\(inline(text))</div></div>"
        case .quote(let text):
            // 引用里面的块不加 id（块号是顶层的）
            return "<blockquote>\(Markdown.parse(text).map { block($0, hyphenate: false) }.joined(separator: "\n"))</blockquote>"
        case .code(let text):
            return "<pre><code>\(esc(text))</code></pre>"
        case .table(let header, let rows):
            let head = header.map { "<th>\(inline($0))</th>" }.joined()
            let trs = rows.map { "<tr>" + $0.map { "<td>\(inline($0))</td>" }.joined() + "</tr>" }.joined()
            return "<div class=\"table\"><table><thead><tr>\(head)</tr></thead><tbody>\(trs)</tbody></table></div>"
        case .rule:
            return "<hr>"
        case .image(let alt, let src):
            return "<p><img alt=\"\(esc(alt))\" src=\"\(esc(src))\"></p>"
        case .caption(let text):
            return "<p class=\"cap\">\(inline(text))</p>"
        }
    }

    /// 样例库模式：网页只许读 App 里的 KaTeX 和笔记库里的文件（sparkdoc:），正文里的网络图片一律不加载
    static let fixtureCSP = #"<meta http-equiv="Content-Security-Policy" content="default-src sparkdoc: data:; "#
        + #"script-src sparkdoc: 'unsafe-inline'; style-src sparkdoc: 'unsafe-inline'; img-src sparkdoc: data:; font-src sparkdoc: data:">"#

    /// 阅读设置里的正文字体、标题字体换成网页能用的 CSS：
    /// 网页在另一个进程里，看不到 App 里注册的字体（自带的霞鹜文楷、思源黑体和自己添加的字体），这几种用 @font-face
    /// 从 sparkdoc://font/<PostScript 名> 取文件（DocFiles 供应）；苹方、宋体、楷体等系统字体直接写 CSS 家族名
    /// （宋体、楷体、仿宋等「可下载」的字体，下载过的能不能被网页按家族名找到未验证，找不到就退到后面的苹方）
    static func cssFonts(_ prefs: ReadPrefs) -> (faces: String, body: String, heading: String) {
        let system = ["pingfang": "PingFang SC", "songti": "Songti SC", "kaiti": "Kaiti SC", "fangsong": "STFangsong",
                      "yuanti": "Yuanti SC", "lantinghei": "Lantinghei SC", "libian": "Libian SC", "weibei": "Weibei SC",
                      "xingkai": "Xingkai SC"]
        func one(_ f: BodyFont, family: String, fallback: String) -> (face: String, stack: String) {
            if let ps = f.fontName, system[f.id] == nil, Fonts.shared.fileURL(postScript: ps) != nil {
                let enc = ps.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? ps
                let face = "@font-face { font-family: \"\(family)\"; src: url(\"sparkdoc://font/\(enc)\"); font-weight: 100 900; }"
                return (face, "\"\(family)\", \(fallback)")
            }
            if let name = system[f.id] { return ("", "\"\(name)\", \(fallback)") }
            return ("", fallback)
        }
        let b = one(prefs.bodyFont, family: "SparkBody", fallback: #""Songti SC", "PingFang SC", -apple-system, serif"#)
        let h = one(prefs.headingFontChoice, family: "SparkHeading", fallback: #""PingFang SC", -apple-system, sans-serif"#)
        return ([b.face, h.face].filter { !$0.isEmpty }.joined(separator: "\n        "), b.stack, h.stack)
    }

    /// offline：保险箱里的文章（MarkdownView 的 mdOfflineOnly）。跟样例库模式一样加 fixtureCSP，网页不许联网
    static func page(_ blocks: [MDBlock], prefs: ReadPrefs, palette p: Palette, refs: Range<Int>? = nil, notes: [DocEdit.Note] = [],
                     offline: Bool = false) -> String {
        func css(_ c: Color) -> String {
            var r: CGFloat = 0, g: CGFloat = 0, b: CGFloat = 0, a: CGFloat = 0
            UIColor(c).getRed(&r, green: &g, blue: &b, alpha: &a)
            return String(format: "#%02x%02x%02x", Int(r * 255), Int(g * 255), Int(b * 255))
        }
        let size = prefs.size
        let latin = TextLanguage.isLatinBody(MarkdownView.shownText(blocks))
        // 行高跟原生一样算：正文字体行高 + 行距（英文正文收到 0.86 倍），除以字号
        let line = (prefs.bodyUIFont.lineHeight + prefs.lineSpacing(latin: latin)) / size
        let justify = prefs.align == .justify
        let fonts = cssFonts(prefs)
        // 标题上下的空隙跟原生（ReaderSpacing.heading）一样：总间距 = 段间距 + 加减量，上方约是下方的 2.3 倍。
        // 上方的 margin 跟前一段的 margin-bottom 合并取大，所以直接写总间距
        func gap(_ level: Int) -> (top: Double, bottom: Double) {
            let h = ReaderSpacing.heading(level: level, line: prefs.lineStep, para: prefs.paraSpacing, first: false)
            return (h.top + prefs.paraSpacing, h.bottom + prefs.paraSpacing)
        }
        let headings = (1...6).map { lv -> String in
            let g = gap(lv)
            return "h\(lv) { font-size: \(prefs.headingPoints(lv))px; color: \(css(prefs.levelColor(lv, p))); margin: \(g.top)px 0 \(g.bottom)px; }"
        }.joined(separator: "\n        ")
        let align = justify
            ? "p, .li > div { text-align: justify; } p[lang=en], .li > div[lang=en] { hyphens: auto; -webkit-hyphens: auto; }\n        blockquote p { text-align: left; }"
            : ""
        return """
        <!DOCTYPE html><html><head><meta charset="utf-8">\(Fixture.isOn ? fixtureCSP : (offline ? fixtureCSP : ""))
        <meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=3">
        <link rel="stylesheet" href="sparkdoc://katex/katex.min.css">
        <style>
        \(fonts.faces)
        html, body { margin: 0; padding: 0; background: transparent; -webkit-text-size-adjust: 100%; }
        body { color: \(css(p.ink)); font: \(size)px/\(line) \(fonts.body); overflow-wrap: anywhere; }
        body > *:first-child { margin-top: 0; }
        p, .li, blockquote, pre, .table, div.math { margin: 0 0 \(prefs.paraSpacing)px; }
        \(align)
        h1, h2, h3, h4, h5, h6 { font-family: \(fonts.heading); font-weight: 600; line-height: \(ReaderSpacing.headingLineRatio); }
        \(headings)
        body > h1:first-child, body > h2:first-child, body > h3:first-child, body > h4:first-child, body > h5:first-child, body > h6:first-child { margin-top: 0; }
        a { color: \(css(p.accent)); text-decoration: none; }
        .li { display: flex; gap: 8px; } .li .mk { color: \(css(p.ink2)); flex: none; }
        p.cap { color: \(css(p.ink2)); font-size: 0.78em; text-align: center; margin-top: -0.4em; }
        blockquote { color: \(css(p.ink2)); border-left: 2px solid \(css(p.rule)); padding-left: 14px; margin-left: 0; font-size: 0.95em; }
        blockquote > :last-child { margin-bottom: 0; }
        code { font: 0.85em ui-monospace, Menlo, monospace; background: \(css(p.paper2)); padding: 1px 4px; border-radius: 4px; }
        pre { background: \(css(p.paper2)); padding: 12px; border-radius: 8px; overflow-x: auto; }
        pre code { background: none; padding: 0; font-size: 0.78em; }
        img { max-width: 100%; height: auto; border-radius: 6px; }
        hr { border: 0; border-top: 1px solid \(css(p.rule)); }
        mark { background: \(css(p.chip)); color: inherit; }
        .table { overflow-x: auto; } table { border-collapse: collapse; font-size: 0.9em; }
        th, td { font-variant-numeric: tabular-nums; border: 1px solid \(css(p.rule)); padding: 6px 8px; text-align: left; vertical-align: top; }
        div.math { overflow-x: auto; overflow-y: hidden; }
        .katex { font-size: 1.08em; } .katex-display { margin: 0.4em 0; }
        sup.fn { font-size: 0.7em; color: \(css(p.accent)); margin-left: 1px; }
        details.refs > summary { list-style: none; display: flex; align-items: center; gap: 6px; cursor: pointer; }
        details.refs > summary::-webkit-details-marker { display: none; }
        details.refs > summary::after { content: "\\25B8"; color: \(css(p.ink2)); font-size: 0.8em; }
        details.refs[open] > summary::after { content: "\\25BE"; }
        .notes { margin-top: 1.6em; border-top: 1px solid \(css(p.rule)); }
        .notes ol { padding-left: 1.6em; margin: 0; color: \(css(p.ink2)); font-size: 0.95em; }
        .notes li { margin: 0 0 0.6em; } .notes .nq { color: \(css(p.ink)); }
        </style>
        <script src="sparkdoc://katex/katex.min.js"></script>
        </head><body>
        \(body(blocks, hyphenate: justify, refs: refs, notes: notes))
        <script src="sparkdoc://katex/math.js"></script>
        <script>
        (() => {
          const post = () => webkit.messageHandlers.height.postMessage(document.documentElement.scrollHeight);
          new ResizeObserver(post).observe(document.body);
          addEventListener("load", post);
          document.querySelectorAll("img").forEach(i => i.addEventListener("load", post));
          post();
        })();
        </script>
        </body></html>
        """
    }
}

/// 正文网页：高度跟着内容变，外面的 ScrollView 负责滚动
struct MathArticle: View {
    let blocks: [MDBlock]
    /// 参考文献一节的块范围：网页里折成默认合上的 <details>
    var refs: Range<Int>? = nil
    /// 这篇的批注（只读，文末「批注」里列出）
    var notes: [DocEdit.Note] = []
    /// 目录、笔记要跳到第几块：ReaderShell 发这个通知，object 是块号（Int）
    static let scrollToBlock = Notification.Name("MathArticle.scrollToBlock")
    @Environment(ReadPrefs.self) private var prefs
    @Environment(\.palette) private var p
    @Environment(\.mdBaseDir) private var base
    @Environment(Vault.self) private var vault
    @Environment(\.mdOfflineOnly) private var offline
    @State private var height: CGFloat = 600

    var body: some View {
        MathWebView(html: MathHTML.page(blocks, prefs: prefs, palette: p, refs: refs, notes: notes, offline: offline), base: base, vault: vault,
                    offline: offline, height: $height)
            .frame(height: height)
    }
}

private struct MathWebView: UIViewRepresentable {
    let html: String
    let base: String?
    let vault: Vault
    /// 保险箱里的文章：网页数据不落盘（同样例库模式）
    var offline = false
    @Binding var height: CGFloat

    func makeCoordinator() -> Coordinator { Coordinator(height: $height) }

    func makeUIView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        config.setURLSchemeHandler(DocFiles(vault: vault, offline: offline), forURLScheme: "sparkdoc")
        if Fixture.isOn { config.websiteDataStore = .nonPersistent() }   // 样例库模式：不碰 App 容器里网页的数据
        if offline { config.websiteDataStore = .nonPersistent() }   // 保险箱里的文章：网页缓存不落盘
        config.userContentController.add(context.coordinator, name: "height")
        let web = WKWebView(frame: .zero, configuration: config)
        web.isOpaque = false
        web.backgroundColor = .clear
        web.scrollView.isScrollEnabled = false
        web.scrollView.bounces = false
        web.navigationDelegate = context.coordinator
        context.coordinator.attach(web, evaluate: { [weak web] js, done in
            web?.evaluateJavaScript(js) { result, _ in done(result) }
        })
        return web
    }

    func updateUIView(_ web: WKWebView, context: Context) {
        guard context.coordinator.loaded != html else { return }
        context.coordinator.loaded = html
        // 图片的相对地址按文章所在的文件夹找：sparkdoc://vault/<文件夹>/
        let dir = (base ?? "").split(separator: "/").map { String($0).addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? "" }
        web.loadHTMLString(html, baseURL: URL(string: "sparkdoc://vault/" + dir.map { $0 + "/" }.joined()))
    }

    static func dismantleUIView(_ web: WKWebView, coordinator: Coordinator) {
        web.configuration.userContentController.removeScriptMessageHandler(forName: "height")
        coordinator.detach()
    }

    final class Coordinator: NSObject, WKScriptMessageHandler, WKNavigationDelegate {
        var height: Binding<CGFloat>
        var loaded = ""
        init(height: Binding<CGFloat>) { self.height = height }

        private weak var web: UIView?
        private var evaluate: ((String, @escaping (Any?) -> Void) -> Void)?
        private var observer: NSObjectProtocol?

        /// web：网页那块视图；evaluate：在网页里跑一段 JS 取结果（makeUIView 里接上，这里只管滚动）
        func attach(_ web: UIView, evaluate: @escaping (String, @escaping (Any?) -> Void) -> Void) {
            self.web = web
            self.evaluate = evaluate
            observer = NotificationCenter.default.addObserver(forName: MathArticle.scrollToBlock, object: nil, queue: .main) { [weak self] n in
                guard let block = n.object as? Int else { return }
                MainActor.assumeIsolated { self?.scroll(toBlock: block) }
            }
        }

        func detach() {
            if let observer { NotificationCenter.default.removeObserver(observer) }
            observer = nil
        }

        /// 滚到第 block 块：先在网页里量那个元素离网页顶多远（它在合上的 <details> 里就先打开），
        /// 再把外面那层 SwiftUI 的 ScrollView（UIScrollView）滚到「网页顶 + 这段距离」
        @MainActor
        private func scroll(toBlock block: Int) {
            guard let evaluate else { return }
            let js = """
            (() => { const e = document.getElementById("\(MathHTML.blockID(block))"); if (!e) return null;
              const d = e.closest("details"); const opened = !!d && !d.open; if (opened) d.open = true;
              return [e.getBoundingClientRect().top + window.scrollY, opened]; })()
            """
            evaluate(js) { [weak self] result in
                guard let a = result as? [Any], a.count == 2, let y = (a[0] as? NSNumber)?.doubleValue else { return }
                let opened = (a[1] as? NSNumber)?.boolValue ?? false
                // 刚打开的 <details> 让网页变高：等高度报上来、外面的内容撑开了再滚
                DispatchQueue.main.asyncAfter(deadline: .now() + (opened ? 0.3 : 0)) {
                    MainActor.assumeIsolated { self?.driveOuter(CGFloat(y)) }
                }
            }
        }

        @MainActor
        private func driveOuter(_ y: CGFloat) {
            guard let web else { return }
            var v = web.superview
            while let s = v, !(s is UIScrollView) { v = s.superview }
            guard let outer = v as? UIScrollView else { return }
            let inContent = web.convert(CGPoint(x: 0, y: y), to: outer).y
            let minY = -outer.adjustedContentInset.top
            let maxY = max(minY, outer.contentSize.height + outer.adjustedContentInset.bottom - outer.bounds.height)
            outer.setContentOffset(CGPoint(x: outer.contentOffset.x, y: min(max(inContent + minY, minY), maxY)), animated: true)
        }

        func userContentController(_ c: WKUserContentController, didReceive message: WKScriptMessage) {
            if let h = message.body as? Double, h > 0, abs(CGFloat(h) - height.wrappedValue) > 1 { height.wrappedValue = CGFloat(h) }
        }

        func webView(_ web: WKWebView, decidePolicyFor action: WKNavigationAction) async -> WKNavigationActionPolicy {
            // 正文里的链接在系统浏览器里开，不在这块网页里跳走
            if action.navigationType == .linkActivated, let url = action.request.url {
                await UIApplication.shared.open(url)
                return .cancel
            }
            return .allow
        }
    }
}

/// sparkdoc://katex/<文件> 读 App 里的 KaTeX；sparkdoc://vault/<路径> 读笔记库里的图片（没下载的先下载）
private final class DocFiles: NSObject, WKURLSchemeHandler {
    let vault: Vault
    /// 保险箱里的文章：不给 host == vault 的请求（不读笔记库里的文件）
    let offline: Bool
    private var stopped = Set<ObjectIdentifier>()
    init(vault: Vault, offline: Bool = false) { self.vault = vault; self.offline = offline }

    func webView(_ web: WKWebView, start task: WKURLSchemeTask) {
        guard let url = task.request.url else { return }
        let id = ObjectIdentifier(task)
        Task { @MainActor in
            var file: URL?
            if url.host == "katex" {
                let name = url.lastPathComponent as NSString
                file = Bundle.main.url(forResource: name.deletingPathExtension, withExtension: name.pathExtension)
            } else if url.host == "font" {
                // 字体文件：按 PostScript 名取 Fonts 登记过的或打包在 App 里的
                let ps = url.path.removingPercentEncoding?.trimmingCharacters(in: CharacterSet(charactersIn: "/")) ?? ""
                // 名字只认一段（PostScript 名里没有 /），不让它带着路径去找别的文件
                if !ps.isEmpty, !ps.contains("/"), !ps.contains("..") { file = Fonts.shared.fileURL(postScript: ps) }
            } else if url.host == "vault", !offline {
                let path = url.path.removingPercentEncoding?.trimmingCharacters(in: CharacterSet(charactersIn: "/")) ?? ""
                if !path.isEmpty, !path.split(separator: "/").contains("..") { file = await vault.fileURL(forDownloading: path) }
            }
            guard !stopped.contains(id) else { stopped.remove(id); return }
            guard let file, let data = try? Data(contentsOf: file) else {
                task.didFailWithError(URLError(.fileDoesNotExist))
                return
            }
            let types = ["js": "text/javascript", "css": "text/css", "woff2": "font/woff2", "png": "image/png",
                         "ttf": "font/ttf", "otf": "font/otf", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp", "svg": "image/svg+xml"]
            let mime = types[file.pathExtension.lowercased()] ?? "application/octet-stream"
            task.didReceive(URLResponse(url: url, mimeType: mime, expectedContentLength: data.count, textEncodingName: nil))
            task.didReceive(data)
            task.didFinish()
        }
    }

    func webView(_ web: WKWebView, stop task: WKURLSchemeTask) {
        stopped.insert(ObjectIdentifier(task))
    }
}
