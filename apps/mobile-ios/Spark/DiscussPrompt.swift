import Foundation

/// 复盘里的「讨论」：提检索词的提示词、回答的提示词（普通、列全两种）、检索词那一步回答的解析（检索词、列全、日期）、
/// 原文链接的比法（同一篇存了几份时只算一篇）、存成复盘的文档格式。
/// 跟电脑 core/discuss.py 逐字一致：tests/test_review_discuss.py 用 swiftc 单独编这个文件，同样的输入两边比。
/// 只依赖 Foundation，所以出处（《标题》（来源，日期））、写法要求（style）靠调用的一方先算好再传进来。
enum DiscussPrompt {
    static let maxDocs = 12           // 材料最多几篇
    static let maxPerDoc = 2          // 同一篇最多留几个片段
    static let snippetChars = 600     // 每个片段截到多长
    static let maxTerms = 6           // 检索词最多几个
    static let maxTermChars = 20
    static let maxHistoryTurns = 6    // 提示词里带最近几轮问答
    static let historyAnswerChars = 800
    static let queryTurns = 3         // 提检索词时带最近几轮
    static let queryAnswerChars = 200
    static let tagMinDocs = 3         // 标签范围内命中少于这么多篇，用最近几篇的一句话补
    static let tagFillDocs = 6        // 补到这么多篇
    static let maxQuestionChars = 500
    static let maxSaveTurns = 30
    static let listMax = 150          // 列全：最多列几篇
    static let listTldrChars = 80     // 列全：每篇的一句话截到多长
    static let listMaxTokens = 8000   // 列全：回答要逐篇写，给长一些
    static let headChars = 4000       // 找正文里的「- 链接：」只看文件开头这么多字
    static let maxSources = listMax   // 一轮最多几条出处（电脑 clean_turns 同一个上限）
    static let notFound = "笔记库里没找到相关内容，换个说法试试。"

    struct Turn: Codable, Hashable { let q: String; let a: String }

    /// 一篇材料：类型（剪藏、单集小结…）、出处、一句话、摘录（已截断）
    struct Material { let type: String; let source: String; let tldr: String; let snippets: [String] }

    /// 回答下面列的一条出处（n 是回答里的 [n]）
    struct Source: Codable, Hashable {
        let n: Int
        let title: String
        let path: String     // 相对笔记库
        let kind: String
        let date: String     // yyyy-MM-dd 或空
        let source: String
    }

    struct SavedTurn: Codable, Hashable { let q: String; let a: String; let sources: [Source] }

    // MARK: 小工具（同 core/review._cut 和 core/discuss）

    static func cut(_ text: String, _ n: Int) -> String {
        let t = text.replacingOccurrences(of: #"\n{3,}"#, with: "\n\n", options: .regularExpression)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return t.count <= n ? t : String(t.prefix(n)).trimmingCharacters(in: .whitespacesAndNewlines) + "……"
    }

    /// 历史回答里的 [n] 是上一轮材料的编号，这一轮重新排，带进提示词只会混淆
    static func stripCites(_ text: String) -> String {
        text.replacingOccurrences(of: #"\[\d+\]"#, with: "", options: .regularExpression)
    }

    static func flat(_ text: String) -> String {
        text.components(separatedBy: .whitespacesAndNewlines).filter { !$0.isEmpty }.joined(separator: " ")
    }

    static func safe(_ name: String) -> String {
        let s = String(name.replacingOccurrences(of: #"[\\/:*?"<>|\s]+"#, with: "_", options: .regularExpression)
            .trimmingCharacters(in: CharacterSet(charactersIn: "_")).prefix(40))
        return s.isEmpty ? "未命名" : s
    }

    // MARK: 提示词

    private static func turns(_ history: [Turn], _ keep: Int, _ chars: Int) -> String {
        history.suffix(keep).map { "问：\($0.q)\n答：\(cut(stripCites($0.a), chars))" }.joined(separator: "\n\n")
    }

    /// today：yyyy-MM-dd，模型据此把「今年以来」「最近一个月」换成具体日期
    static func queryPrompt(question: String, history: [Turn], today: String) -> String {
        let past = history.isEmpty ? "" : "\n===== 之前的对话（要点） =====\n\(turns(history, queryTurns, queryAnswerChars))\n"
        return """
        我在笔记库里提问。今天是 \(today)。请把我最新的问题变成 \(maxTerms - 3) 到 \(maxTerms) 个检索词，用来在笔记库里全文搜索。

        规则：
        - 检索词是名词性的短词，每个 2 到 8 个字：人名、公司、产品、技术、概念。英文词和缩写原样写。
        - 不写「什么」「怎么样」「为什么」这类疑问词，不写整句话。
        - 问题里的「它」「这个」「那家公司」，用之前对话里说到的具体名词代替。
        - 同一个意思有常见的另一种写法（中英文、简称全称）时，补一两个。

        第一行写检索词：检索词之间用一个空格分开。不写标点，不写解释，不写编号。
        下面两行只在用得上时写，用不上就不写：
        - 问题要的是一份完整清单（「有哪些」「都投了谁」「列出全部」这类）时，另起一行写：列全：是
          这时检索词只写清单的主体（公司、人名、产品、节目或订阅的名字），不写「投资」「文章」「公司」这类泛泛的词。
        - 问题里有时间范围时，另起一行写：日期：起始日期..结束日期
          日期写成 YYYY-MM-DD，起止都要写。「今年以来」是今年 1 月 1 日到今天，「最近一个月」是往前 30 天到今天，「去年」是去年 1 月 1 日到 12 月 31 日。
        \(past)
        ===== 我最新的问题 =====
        \(question)

        """
    }

    static func block(_ i: Int, _ m: Material) -> String {
        var part = ["[\(i)] \(m.type)　\(m.source)"]
        if !m.tldr.isEmpty { part.append("一句话：\(m.tldr)") }
        part += m.snippets.map { "摘录：\n\($0)" }
        return part.joined(separator: "\n")
    }

    static func answerPrompt(question: String, history: [Turn], materials: [Material], tag: String, style: String) -> String {
        let scope = tag.isEmpty ? "" : "（范围限定在「\(tag)」这个主题下的文章）"
        let past = history.isEmpty ? "" : "\n===== 之前的对话 =====\n\(turns(history, maxHistoryTurns, historyAnswerChars))\n"
        let blocks = materials.enumerated().map { "\n" + block($0.offset + 1, $0.element) }.joined(separator: "\n")
        return """
        下面是我笔记库里的材料\(scope)，以及我们之前的对话。请只根据这些材料，回答我最后的问题。

        \(style)

        这次回答的补充要求（和上面冲突时，以这里为准）：
        - 只用材料里写的。材料里没有的，直接说笔记库里没有这方面的内容，不要用常识补，不要编。
        - 出处只写材料编号：每条结论后面写 [编号]，比如 [2]；一条结论用了几篇就连着写几个，比如 [1][3]。编号只能用下面材料里有的，不要自己造。
        - 不分节，不加标题，用短段落或列表。先给结论，再说依据。
        - 材料之间说法不一致的，直接指出来，各自写明出处。
        \(past)
        ===== 材料（共 \(materials.count) 篇）=====
        \(blocks)

        ===== 我最后的问题 =====
        \(question)

        """
    }

    /// 列全时一篇一行：[n] 种类　《标题》（来源，日期）　一句话：…（截到 listTldrChars 字），不带摘录
    static func listLine(_ i: Int, _ m: Material) -> String {
        let line = "[\(i)] \(m.type)　\(m.source)"
        let tldr = flat(m.tldr)
        return tldr.isEmpty ? line : "\(line)　一句话：\(cut(tldr, listTldrChars))"
    }

    /// 列全时的回答提示词。total：按条件列出的一共几篇（超过 listMax 时 materials 只有最新的 listMax 篇）
    static func listPrompt(question: String, history: [Turn], materials: [Material], total: Int, tag: String, style: String) -> String {
        let scope = tag.isEmpty ? "" : "（范围限定在「\(tag)」这个主题下的文章）"
        let past = history.isEmpty ? "" : "\n===== 之前的对话 =====\n\(turns(history, maxHistoryTurns, historyAnswerChars))\n"
        let k = materials.count
        let count = total > k ? "这是按条件从笔记库里列出的文章，共 \(total) 篇，下面是最新的 \(k) 篇。" : "这是按条件从笔记库里列出的全部 \(k) 篇。"
        let head = total > k ? "共 \(total) 篇，下面是最新的 \(k) 篇" : "共 \(k) 篇"
        let lines = materials.enumerated().map { listLine($0.offset + 1, $0.element) }.joined(separator: "\n")
        return """
        下面是按条件从我笔记库里列出的文章\(scope)，以及我们之前的对话。请只根据这些材料，回答我最后的问题。

        \(style)

        这次回答的补充要求（和上面冲突时，以这里为准）：
        - \(count)每篇一行，只有种类、出处和一句话。
        - 逐篇都要写进回答，不要只挑几篇。可以按主题或时间分组归纳，每条后面写 [编号]。
        - 只用材料里写的。材料里没有的，直接说笔记库里没有这方面的内容，不要用常识补，不要编。
        - 出处只写材料编号：每条结论后面写 [编号]，比如 [2]；一条结论用了几篇就连着写几个，比如 [1][3]。编号只能用下面材料里有的，不要自己造。
        - 不分节，不加标题，用短段落或列表。先给结论，再说依据。
        - 材料之间说法不一致的，直接指出来，各自写明出处。
        \(past)
        ===== 材料（\(head)）=====
        \(lines)

        ===== 我最后的问题 =====
        \(question)

        """
    }

    // MARK: 检索词

    private static let splitChars: Set<Unicode.Scalar> = Set(" \t\r\n，,、;；。！!？?：:（）()【】「」《》\"“”".unicodeScalars)

    private static func pieces(_ text: String) -> [[Unicode.Scalar]] {
        var out: [[Unicode.Scalar]] = [], cur: [Unicode.Scalar] = []
        for ch in text.unicodeScalars {
            if splitChars.contains(ch) { out.append(cur); cur = [] } else { cur.append(ch) }
        }
        return out + [cur]
    }

    private static func str(_ s: [Unicode.Scalar]) -> String { var v = String.UnicodeScalarView(); v.append(contentsOf: s); return String(v) }

    private static func cleanTerms(_ ps: [[Unicode.Scalar]]) -> [String] {
        var seen = Set<String>(), out: [String] = []
        for p in ps {
            let t = str(p).trimmingCharacters(in: .whitespacesAndNewlines)
            let n = t.unicodeScalars.count
            if n < 2 || n > maxTermChars || !seen.insert(t.lowercased()).inserted { continue }
            out.append(t)
        }
        return Array(out.prefix(maxTerms))
    }

    /// 检索词那一步的回答：检索词、要不要列全、日期范围（start、end 是 yyyy-MM-dd，没写或写得不对是空串）
    struct Reply: Equatable { let terms: [String]; let full: Bool; let start: String; let end: String }

    private static func match(_ pattern: String, _ s: String, options: NSRegularExpression.Options = []) -> [String]? {
        guard let re = try? NSRegularExpression(pattern: pattern, options: options) else { return nil }
        let ns = s as NSString
        guard let m = re.firstMatch(in: s, range: NSRange(location: 0, length: ns.length)) else { return nil }
        return (0..<m.numberOfRanges).map { m.range(at: $0).location == NSNotFound ? "" : ns.substring(with: m.range(at: $0)) }
    }

    /// 手写的公历日期校验（电脑 discuss._valid_day 同一条）
    static func validDay(_ y: Int, _ m: Int, _ d: Int) -> Bool {
        guard (1...12).contains(m), y >= 1 else { return false }
        let leap = y % 4 == 0 && (y % 100 != 0 || y % 400 == 0)
        let days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
        return (1...days).contains(d)
    }

    /// 检索词是第一个不是「列全：」「日期：」的非空行；「列全：是」才算要列全；「日期：YYYY-MM-DD..YYYY-MM-DD」
    /// 格式不对、日期不合法、起大于止，都当没写。用例 tests/fixtures/discuss_query_cases.json，两端对照
    static func parseReply(_ raw: String, question: String) -> Reply {
        var line: String?, full = false, start = "", end = ""
        for ln in raw.components(separatedBy: .newlines) where !ln.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            if let m = match(#"^[ \t]*(?:[-*][ \t]*)?列全[ \t]*[:：][ \t]*(.*?)[ \t]*$"#, ln) {
                full = full || m[1] == "是"
                continue
            }
            if let m = match(#"^[ \t]*(?:[-*][ \t]*)?日期[ \t]*[:：][ \t]*(.*?)[ \t]*$"#, ln) {
                if start.isEmpty, let g = match(#"^([0-9]{4})-([0-9]{2})-([0-9]{2})[ \t]*\.\.[ \t]*([0-9]{4})-([0-9]{2})-([0-9]{2})$"#, m[1]) {
                    let n = g.dropFirst().map { Int($0) ?? 0 }
                    let a = String(m[1].prefix(10)), b = String(m[1].suffix(10))
                    if validDay(n[0], n[1], n[2]) && validDay(n[3], n[4], n[5]) && a <= b { start = a; end = b }
                }
                continue
            }
            if line == nil { line = ln }
        }
        return Reply(terms: terms(from: line ?? "", question: question), full: full, start: start, end: end)
    }

    static func parseTerms(_ raw: String, question: String) -> [String] { parseReply(raw, question: question).terms }

    /// 进度里带的日期范围：「（2026-01-01 到 2026-12-05）」；没有日期筛选是空串
    static func dateSpan(_ start: String, _ end: String) -> String { start.isEmpty ? "" : "（\(start) 到 \(end)）" }

    /// 检索词那一行按空格和标点拆成检索词；拆不出来就用问题本身拆（长的一段每 4 个字切一个）
    private static func terms(from line: String, question: String) -> [String] {
        let terms = cleanTerms(pieces(line))
        if !terms.isEmpty { return terms }
        var out: [[Unicode.Scalar]] = []
        for p in pieces(question) {
            if p.count > 8 { stride(from: 0, to: p.count, by: 4).forEach { out.append(Array(p[$0..<min($0 + 4, p.count)])) } } else { out.append(p) }
        }
        return cleanTerms(out)
    }

    // MARK: 原文链接（同一篇存了几份的，按它只算一篇；电脑 discuss.link_key、body_link、doc_link、keep_rank）

    /// 去掉 # 后面的、utm_* 和 fbclid、gclid、spm 参数、路径末尾的斜杠，主机名小写，http、https 当一样，去掉 :80、:443，
    /// 不是 ASCII 的字按 UTF-8 写成 %XX。认得 <网址> 和 [字](网址) 两种包法。不是 http(s) 网址返回空串
    static func linkKey(_ url: String) -> String {
        var t = url.trimmingCharacters(in: .whitespacesAndNewlines)
        if t.count >= 2, t.hasPrefix("<"), t.hasSuffix(">") { t = String(t.dropFirst().dropLast()).trimmingCharacters(in: .whitespacesAndNewlines) }
        if let m = match(#"^\[[^\]]*\]\((.*)\)$"#, t) { t = m[1].trimmingCharacters(in: .whitespacesAndNewlines) }
        guard let m = match(#"^(?i:https?)://([^/?#\s]+)([^?#\s]*)(\?[^#\s]*)?(#\S*)?$"#, t) else { return "" }
        var host = m[1].lowercased()
        for p in [":80", ":443"] where host.hasSuffix(p) { host.removeLast(p.count) }
        var path = m[2]
        while path.hasSuffix("/") { path.removeLast() }
        let query = m[3].dropFirst().split(separator: "&").filter { q in
            let k = q.split(separator: "=", maxSplits: 1, omittingEmptySubsequences: false).first.map { $0.lowercased() } ?? ""
            return !k.hasPrefix("utm_") && !["fbclid", "gclid", "spm"].contains(k)
        }
        let out = "https://" + host + path + (query.isEmpty ? "" : "?" + query.joined(separator: "&"))
        var enc = ""
        for sc in out.unicodeScalars {
            if sc.isASCII { enc.unicodeScalars.append(sc) } else { for b in String(sc).utf8 { enc += String(format: "%%%02X", b) } }
        }
        return enc
    }

    /// 正文开头的「- 链接：」「- 原文链接：」「- 视频链接：」（整理稿、文字记录、老的信息文章没有文件头，链接写在这里）
    static func bodyLink(_ head: String) -> String {
        match(#"^- (?:链接|原文链接|视频链接)[：:][ \t]*(\S+)"#, head, options: .anchorsMatchLines)?[1] ?? ""
    }

    /// 一篇的原文链接（已经 linkKey 过）：文件头的 url、链接，没有就看正文开头。都没有是空串（不去重）
    static func docLink(front: [String: String], head: String) -> String {
        for raw in [front["url"] ?? "", front["链接"] ?? "", bodyLink(head)] {
            let k = linkKey(raw)
            if !k.isEmpty { return k }
        }
        return ""
    }

    /// 同一链接有几份时留哪份：数小的优先。剪藏写法 / 新格式的在前，其次单集小结，其次整理稿，最后文字记录
    static func keepRank(_ kind: String) -> Int { ["单集小结": 1, "整理稿": 2, "文字记录": 3][kind] ?? 0 }

    /// 回答里写到的材料编号（按第一次出现的先后，去重，只留 1 到 count 的）
    static func cited(_ answer: String, count: Int) -> [Int] {
        guard let re = try? NSRegularExpression(pattern: #"\[(\d+)\]"#) else { return [] }
        let ns = answer as NSString
        var out: [Int] = []
        for m in re.matches(in: answer, range: NSRange(location: 0, length: ns.length)) {
            if let n = Int(ns.substring(with: m.range(at: 1))), n >= 1, n <= count, !out.contains(n) { out.append(n) }
        }
        return out
    }

    // MARK: 存成复盘

    static func shortQuestion(_ q: String, _ n: Int = 30) -> String {
        let f = flat(q)
        return f.count <= n ? f : String(f.prefix(n)) + "…"
    }

    static func sourceLabel(_ s: Source) -> String {
        let day = s.date.range(of: #"^\d{4}-\d{2}-\d{2}$"#, options: .regularExpression) != nil ? s.date : "日期不详"
        return "《\(flat(s.title))》（\(flat(s.source.isEmpty ? day : "\(s.source)，\(day)"))）"
    }

    static func sourceLine(_ s: Source) -> String {
        let label = sourceLabel(s)
        if s.path.contains(where: { "|[]\n\r".contains($0) }) || !s.path.hasSuffix(".md") { return "- [\(s.n)] \(label)" }
        let target = String(s.path.dropLast(3))
        return "- [\(s.n)] [[\(target)|\(label.replacingOccurrences(of: "|", with: "｜").replacingOccurrences(of: "]", with: "］"))]]"
    }

    /// 标题（第一问）、正文（每一轮「## 问：…」加回答加出处）、元信息。generated 是「生成时间：」后面的整段
    static func document(turns: [SavedTurn], tag: String, generated: String) -> (title: String, body: String, meta: [String]) {
        let meta = ["生成时间：\(generated)", tag.isEmpty ? "范围：整个笔记库" : "范围：主题「\(tag)」", "共 \(turns.count) 轮"]
        let blocks = turns.map { t -> String in
            var part = ["## 问：\(flat(t.q))", t.a.trimmingCharacters(in: .whitespacesAndNewlines)]
            if !t.sources.isEmpty { part.append("出处：\n" + t.sources.map(sourceLine).joined(separator: "\n")) }
            return part.joined(separator: "\n\n")
        }
        return ("讨论：\(shortQuestion(turns[0].q))", blocks.joined(separator: "\n\n"), meta)
    }

    /// 整篇文字（同 core/review._write）
    static func render(title: String, meta: [String], body: String) -> String {
        "# \(title)\n\n" + meta.map { "- \($0)" }.joined(separator: "\n") + "\n\n" + body.trimmingCharacters(in: .whitespacesAndNewlines) + "\n"
    }

    /// stamp：yyyyMMddHHmm。日期放最后：书架按文件名里最后一个 8 位数字认日期
    static func fileName(firstQuestion: String, stamp: String) -> String {
        "复盘_讨论_\(safe(shortQuestion(firstQuestion)))_\(stamp).md"
    }
}
