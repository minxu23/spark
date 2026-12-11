import Foundation

/// 全英文的剪藏逐段翻译成中文：每段原文后面跟一段「> 译文」，跟电脑上中英对照的整理稿同一种写法，
/// 阅读时用 Markdown.filter 切换中文、英文、对照。图片、代码、表格、单独成行的公式不动。
enum ClipTranslate {
    static let batchChars = 6000
    static let prompt = """
    把下面编号的英文段落翻译成中文，语言自然、准确，像中文作者写的，不要逐词硬译。人名、公司名、产品名和业内通用术语可以保留英文。保留行内的粗体和链接。

    严格按这个格式输出，每段一行，不要合并、不要漏段、不要解释：
    [编号] 译文

    ===== 原文 =====
    {text}

    """

    /// 中文占比很低、字数够的才算全英文（公众号里夹英文的文章不算）
    static func needed(_ markdown: String) -> Bool {
        let t = RX.sub(#"!\[[^\]]*\]\([^)]*\)|\]\([^)]*\)"#, "", markdown)
        return t.count >= 200 && EpisodeRunner.cjkShare(t) < 0.1
    }

    /// 已经是对照稿了
    static func isBilingual(_ markdown: String) -> Bool {
        Markdown.isBilingual(Markdown.parse(markdown))
    }

    private struct Piece {
        var marker = ""        // 译文那行开头要带的标记：「## 」「- 」「1. 」
        var source = ""        // 给模型的文字
        var original = ""      // 文件里的原文
        var plain = false      // 图片、代码、表格：原样留着
        var translated: String?
        var dupOf: Int?        // 以前补译叠出来的重复译文行：它属于 out 里哪一段原文（原样留着，不再翻译）
    }

    /// 只看英文字母和数字（不分大小写）一样，而且有字母：标点、破折号、空格不算
    static func sameLetters(_ a: String, _ b: String) -> Bool {
        func keep(_ s: String) -> String { String(s.lowercased().unicodeScalars.filter { ($0.value >= 97 && $0.value <= 122) || ($0.value >= 48 && $0.value <= 57) }) }
        let ka = keep(a)
        return ka.unicodeScalars.contains { $0.value >= 97 && $0.value <= 122 } && ka == keep(b)
    }

    /// 去掉空白和 * _ 强调符号以后，a 跟 others 里某一个完全一样（汉字也要一样），而且不是空的
    static func sameText(_ a: String, _ others: [String]) -> Bool {
        func k(_ s: String) -> String { s.replacingOccurrences(of: #"[\s*_]"#, with: "", options: .regularExpression) }
        let ka = k(a)
        return !ka.isEmpty && others.contains { k($0) == ka }
    }

    private static func pieces(_ markdown: String) -> [Piece] {
        var out: [Piece] = [], code: [String]?
        // 连着的列表项在原文里只隔一个换行：拆开，一项一段译文
        let blocks = markdown.components(separatedBy: "\n\n").flatMap { block -> [String] in
            let lines = block.components(separatedBy: "\n")
            let isList = lines.count > 1 && lines.allSatisfy { $0.range(of: #"^([-*+] |\d{1,3}[.)] )"#, options: .regularExpression) != nil }
            return isList ? lines : [block]
        }
        for block in blocks {
            let b = block.trimmingCharacters(in: .whitespacesAndNewlines)
            if b.isEmpty { continue }
            if code != nil {
                code!.append(b)
                if b.hasSuffix("```") { out.append(Piece(original: code!.joined(separator: "\n\n"), plain: true)); code = nil }
                continue
            }
            if b.hasPrefix("```"), !b.dropFirst(3).contains("```") { code = [b]; continue }
            // 前面那段原文已经有译文，这一段「> 」跟那段译文一样（不看空白和 * _ 强调符号）：
            // 是以前补译叠出来的重复译文（12-06 两篇论文的参考文献叠了 34 段），原样留着，不再送去翻译
            if b.hasPrefix("> "), let last = out.indices.last {
                let owner = out[last].dupOf ?? last
                if !out[owner].plain, let tr = out[owner].translated, !tr.isEmpty,
                   sameText(String(b.dropFirst(2)), [out[owner].marker + tr, tr]) {
                    out.append(Piece(original: b, plain: true, dupOf: owner))
                    continue
                }
            }
            // 已经译过的（补译时）：带汉字的「> 」段紧跟在原文后面，就是它的译文，留着不再送去翻译
            if b.hasPrefix("> "), b.range(of: #"\p{Han}"#, options: .regularExpression) != nil,
               let last = out.indices.last, !out[last].plain, out[last].translated == nil {
                let tr = String(b.dropFirst(2))
                let marker = out[last].marker
                out[last].translated = !marker.isEmpty && tr.hasPrefix(marker) ? String(tr.dropFirst(marker.count)) : tr
                continue
            }
            // 译出来跟原文一样、不带汉字的译文（人名、署名：「– Devon Eriksen」译成「> ——Devon Eriksen」）：
            // 只比字母和数字，跟前面那段原文一样就是它的译文，不当成新的英文引用再送去翻译。
            // 前面那段已经有译文了，这一段是以前补译叠出来的重复（12-06 一篇剪藏的署名叠到 8 行）：原样留着，不再翻译
            if b.hasPrefix("> "), let last = out.indices.last {
                let owner = out[last].dupOf ?? last
                // 原文以「33. 」这类编号开头时 source 去掉了编号，译文还带着：连编号一起也比一次
                if !out[owner].plain, sameLetters(String(b.dropFirst(2)), out[owner].source)
                    || sameLetters(String(b.dropFirst(2)), out[owner].marker + out[owner].source) {
                    if out[owner].translated == nil {
                        let tr = String(b.dropFirst(2))
                        let marker = out[owner].marker
                        out[owner].translated = !marker.isEmpty && tr.hasPrefix(marker) ? String(tr.dropFirst(marker.count)) : tr
                    } else {
                        out.append(Piece(original: b, plain: true, dupOf: owner))
                    }
                    continue
                }
            }
            // 图片、代码、表格、单独成行的公式不翻译
            if b.hasPrefix("![") || b.hasPrefix("```") || b.hasPrefix("|") || b.hasPrefix("$$") || b.range(of: #"[A-Za-z]{2}"#, options: .regularExpression) == nil {
                out.append(Piece(original: b, plain: true))
                continue
            }
            // 原文里的引用照样是引用，译文另起一段「> 」跟在后面，阅读时按一对显示（Markdown.pairs）
            let line = b.hasPrefix("> ") ? String(b.dropFirst(2)) : b
            var marker = ""
            if let m = line.range(of: #"^(#{1,6} |[-*+] |\d{1,3}[.)] )"#, options: .regularExpression) { marker = String(line[m]) }
            // 批注号「[^note-3]」不送去翻译，免得译文里也带一个
            let source = String(line.dropFirst(marker.count)).replacingOccurrences(of: #"\[\^note-\d+\]"#, with: "", options: .regularExpression)
            out.append(Piece(marker: marker, source: source, original: b))
        }
        return out
    }

    private static func parse(_ raw: String) -> [Int: String] {
        var out: [Int: String] = [:]
        var cur: Int?
        for line in raw.components(separatedBy: "\n") {
            if let g = RX.groups(#"^\s*\[(\d+)\]\s*(.*)$"#, line), let n = Int(g[1]) {
                cur = n
                out[n] = g[2]
            } else if let c = cur, !line.trimmingCharacters(in: .whitespaces).isEmpty {
                out[c, default: ""] += " " + line.trimmingCharacters(in: .whitespaces)
            }
        }
        return out
    }

    /// 返回对照稿、没译成的段数。一批失败再试一次，还不行那几段留英文。
    /// 传进来的可以是译了一半的对照稿：已经有译文的段落原样留着，只译没译的
    static func run(_ markdown: String, config: LLM.Config, progress: @escaping @Sendable (Int, Int) -> Void) async throws -> (text: String, missed: Int) {
        var items = pieces(markdown)
        var batches: [[Int]] = [[]], size = 0
        for (i, p) in items.enumerated() where !p.plain && p.translated == nil {   // 已经有译文的不再送
            if size + p.source.count > batchChars, !batches[batches.count - 1].isEmpty { batches.append([]); size = 0 }
            batches[batches.count - 1].append(i)
            size += p.source.count
        }
        for (n, batch) in batches.enumerated() where !batch.isEmpty {
            progress(n + 1, batches.count)
            let text = batch.map { "[\($0)] \(items[$0].source)" }.joined(separator: "\n\n")
            for _ in 0..<2 {
                try Task.checkCancellation()
                let left = batch.filter { items[$0].translated == nil }
                if left.isEmpty { break }
                guard let raw = try? await LLM.complete(prompt.replacingOccurrences(of: "{text}", with: text), config: config, maxTokens: 8000, timeout: 300) else { continue }
                let got = parse(raw)
                for i in left { if let t = got[i], !t.isEmpty, TranslationRule.plausible(source: items[i].source, translated: t, heading: items[i].marker.hasPrefix("#")) { items[i].translated = t } }
            }
        }
        let body = items.map { p -> String in
            guard let t = p.translated else { return p.original }
            return "\(p.original)\n\n> \(p.marker)\(t)"
        }.joined(separator: "\n\n")
        return (body, items.filter { !$0.plain && $0.translated == nil }.count)
    }

    /// 文件头写（或换掉）translate_model 一行；model 为空、没有文件头：不动（同电脑 clip_compose.with_translate_model）
    static func withTranslateModel(_ text: String, _ model: String) -> String {
        var lines = text.components(separatedBy: "\n")
        guard !model.isEmpty, lines.first == "---", let end = lines.dropFirst().firstIndex(of: "---") else { return text }
        var head = Array(lines[1..<end]).filter { !$0.hasPrefix("translate_model:") }
        head.append("translate_model: \(Clips.yaml(model))")
        lines.replaceSubrange(1..<end, with: head)
        return lines.joined(separator: "\n")
    }

    /// 已存的一篇：换掉「## 正文」到「[阅读原文]」之间。没有原文链接（上传的 PDF）的论文到「## 追问」为止，追问一节留着
    /// （同电脑 clip_compose.replacing_body）
    /// paper：论文（PathRules.isPaper，调用方按路径传）；剪藏不看「## 追问」
    static func replacingBody(_ text: String, _ body: String, paper: Bool = false) -> String {
        guard let start = text.range(of: "## 正文\n\n") else { return text }
        let rest = text[start.upperBound...]
        var end = rest.range(of: "\n\n[阅读原文](", options: .backwards)?.lowerBound ?? rest.endIndex
        if paper, end == rest.endIndex, PaperRead.hasFollowUp(text) {
            let head = Array(PaperRead.beforeFollowUp(text).unicodeScalars)
            let sv = text.unicodeScalars
            if sv.index(sv.startIndex, offsetBy: head.count) >= start.upperBound {
                var n = head.count
                while n > 0, CharacterSet.whitespacesAndNewlines.contains(head[n - 1]) { n -= 1 }
                end = sv.index(sv.startIndex, offsetBy: n)
            }
        }
        return String(text[..<start.upperBound]) + body + String(text[end...])
    }
}
