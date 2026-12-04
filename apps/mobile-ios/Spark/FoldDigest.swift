import Foundation

/// 折叠组的综述（docs/方案-Spark智能体与折叠综述.md 第 1.3、2 节）：手机读、写笔记库里的 Spark/.fold-digests/<rule_id>.json，
/// 没有或过期（成员集合变了）时用手机自己的模型设置生成。规则照抄电脑 core/fold_digest.py（文件开头那段说明）：
/// 提示词 PROMPT、每篇的写法 ITEM_FORMAT、摘要 tldr_of、给模型哪几篇 select、解析 parse_reply、读回文件 normalize。
/// 只用 Foundation（加 OrganizeRules.swift 的码位工具），tests/test_fold_digest_parity.py 用 swiftc 单独编，
/// 跟 Python 跑同一批输入，提示词和结果要逐字一样。
enum FoldDigest {
    static let folder = "Spark/.fold-digests"
    static let version = 1
    static let writers = ["mac", "iphone", "ipad"]
    static let other = "其他"
    static let maxItems = 60
    static let titleChars = 200
    static let tldrChars = 400
    static let inputMaxChars = 30000
    static let summaryMax = 3
    static let paragraphChars = 800
    static let maxThemes = 6
    static let themeNameChars = 20
    static let blurbChars = 60
    static let blurbEndsCJK = "。！？；"
    static let blurbEndsLatin = ".!?"
    static let prefixMinItems = 3
    static let prefixShare = 0.7
    static let prefixMinWords = 2
    static let prefixMinCJK = 4
    static let noTldr = "（没有摘要）"
    static let noDate = "日期不详"

    /// 跟电脑 core/fold_digest.py 的 PROMPT 逐字一样（tests/test_fold_digest_parity.py 核对）
    static let prompt = """
    你给 Spark 笔记库里的一组文章写综述。这一组叫「{group}」，是用户定的折叠规则收在一起的，共 {count} 篇，下面列出最新的 {shown} 篇，日期从 {first} 到 {last}。你只看得到每篇的编号、日期、标题和摘要，看不到全文。

    每次只输出一个 JSON 对象，不写别的字（不写解释，不加代码块）：
    {"summary": ["第一段", "第二段"], "themes": [{"name": "主题名", "items": [1, 2]}], "blurbs": {"1": "一句话", "2": "一句话"}}

    要求：
    1. summary：2 到 3 段纯文字，不用 Markdown，不加标题。第一段说这一组有多少篇、时间跨度、主要讲哪几个方向；后面一两段说值得注意的文章或变化，提到某篇时写它的名字。不要写哪些读过、哪些没读，程序会另外算。
    2. themes：把下面的文章分成 3 到 6 个主题，每篇只放进一个主题，用编号表示。主题名不超过 12 个字，说清楚这类文章讲什么。实在归不进去的放进名为「其他」的主题。文章少于 6 篇时可以只分 1 到 2 个主题。
    3. blurbs：每篇一句话，键是编号（写成字符串），说这篇讲了什么。不要重复这篇的名字（标题、公司名、产品名已经显示在这一句上面），也不要写这一组共同的来源或发起方（比如每篇都是同一家机构发的，就不要每句都以这家机构开头），直接说这篇讲的东西本身。好的写法：「把企业里的短信和 iMessage 接进客服系统。」不好的写法：「某机构领投某公司的 B 轮，看好它……」。用中文，只写一句，以句号结尾，不超过 40 个字。
    4. 只根据下面给的标题和摘要写，不要编造数字、金额、人名和日期。拿不准就写得概括一些。
    5. 用中文写。公司名、产品名、人名保留原文。

    文章（编号｜日期｜标题，下一行是摘要）：
    {items}

    """

    static func path(_ ruleID: String) -> String { "\(folder)/\(ruleID).json" }

    private typealias R = OrganizeRules

    // MARK: 小工具（同 Python）

    static func nfc(_ s: String) -> String { s.precomposedStringWithCanonicalMapping }

    /// _flat：空白压成一个空格、去首尾，最多 limit 字（码位）
    static func flat(_ s: Any?, _ limit: Int = 0) -> String {
        let t = R.strip(R.squashSpace((s as? String) ?? ""))
        return limit > 0 ? R.string(R.scalars(t).prefix(limit)) : t
    }

    /// _day：前 10 个字是 YYYY-MM-DD 才要
    static func day(_ d: String) -> String {
        let u = R.scalars(d).prefix(10)
        let s = R.string(u)
        let ok = u.count == 10 && u.enumerated().allSatisfy { i, c in i == 4 || i == 7 ? c == "-" : ("0"..."9").contains(c) }
        return ok ? s : ""
    }

    /// Python str.splitlines() 认的换行
    static func splitLines(_ s: String) -> [String] {
        var out: [String] = [], cur: [Unicode.Scalar] = []
        let u = R.scalars(s)
        var i = 0
        while i < u.count {
            let c = u[i]
            switch c.value {
            case 0x0D:
                out.append(R.string(cur)); cur = []
                if i + 1 < u.count && u[i + 1] == "\n" { i += 1 }
            case 0x0A, 0x0B, 0x0C, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029:
                out.append(R.string(cur)); cur = []
            default:
                cur.append(c)
            }
            i += 1
        }
        if !cur.isEmpty { out.append(R.string(cur)) }
        return out
    }

    /// core/clips.frontmatter 里的 tldr
    static func frontTldr(_ text: String) -> String? {
        guard text.hasPrefix("---\n"), let end = text.range(of: "\n---\n", range: text.index(text.startIndex, offsetBy: 4)..<text.endIndex) else { return nil }
        var got: String?
        for line in splitLines(String(text[text.index(text.startIndex, offsetBy: 4)..<end.lowerBound])) {
            guard let colon = line.firstIndex(of: ":") else { continue }
            let k = R.strip(String(line[..<colon]))
            var v = R.strip(String(line[line.index(after: colon)...]))
            if v.hasPrefix("\""), let data = v.data(using: .utf8),
               let s = try? JSONSerialization.jsonObject(with: data, options: [.fragmentsAllowed]) as? String { v = s }
            if k == "tldr" { got = v }
        }
        return got
    }

    static let metaLine = try! NSRegularExpression(pattern: "^- (来源|发布时间|收录时间|原文链接|所属节目|所属会议|作者|链接)[：:]")
    static let image = try! NSRegularExpression(pattern: #"!\[[^\]]*\]\([^)]*\)"#)

    /// core/fold_digest.tldr_of：文件头的 tldr；没有就用「## 摘要」「## 小结」一节；再没有就用正文
    static func tldrOf(_ text: String) -> String {
        if let t = frontTldr(text), !R.strip(t).isEmpty { return flat(t, tldrChars) }
        var body = text
        if body.hasPrefix("---\n"), let end = body.range(of: "\n---\n", range: body.index(body.startIndex, offsetBy: 4)..<body.endIndex) {
            body = String(body[end.upperBound...])
        }
        if let m = body.range(of: #"(?m)^## (?:摘要|小结)[ \t]*$"#, options: .regularExpression) {
            let rest = body[m.upperBound...]
            if let nxt = rest.range(of: #"(?m)^## "#, options: .regularExpression) { body = String(rest[..<nxt.lowerBound]) } else { body = String(rest) }
        }
        let lines = body.components(separatedBy: "\n").filter { ln in
            let trimmed = R.strip(ln)
            let left = R.string(R.scalars(ln).drop { R.pySpace($0) })
            return !left.hasPrefix("#") && metaLine.firstMatch(in: trimmed, range: NSRange(trimmed.startIndex..., in: trimmed)) == nil
        }
        let joined = lines.joined(separator: "\n")
        let noImg = image.stringByReplacingMatches(in: joined, range: NSRange(joined.startIndex..., in: joined), withTemplate: "")
        return flat(noImg.replacingOccurrences(of: "**", with: ""), tldrChars)
    }

    // MARK: 成员、提示词

    struct Member: Equatable {
        /// 相对 Spark/ 的路径（NFC）
        var id: String
        var title: String
        /// YYYY-MM-DD 或空
        var date: String
        var tldr: String
    }

    /// _order：从新到旧；日期一样按路径升序；没有日期的排最后
    static func ordered(_ ms: [Member]) -> [Member] {
        ms.sorted { a, b in
            if a.date != b.date { return R.less(b.date, a.date) }
            return R.less(a.id, b.id)
        }
    }

    /// select：给模型的那几篇和拼好的文章部分
    static func select(_ ordered: [Member]) -> (shown: [Member], items: String) {
        var shown: [Member] = [], blocks: [String] = [], total = 0
        for m in ordered.prefix(maxItems) {
            let title = flat(m.title, titleChars)
            let tldr = flat(m.tldr, tldrChars)
            let block = "[\(shown.count + 1)]｜\(m.date.isEmpty ? noDate : m.date)｜\(title.isEmpty ? m.id : title)\n摘要：\(tldr.isEmpty ? noTldr : tldr)"
            let add = R.count(block) + (blocks.isEmpty ? 0 : 2)
            if !shown.isEmpty && total + add > inputMaxChars { break }
            shown.append(m)
            blocks.append(block)
            total += add
        }
        return (shown, blocks.joined(separator: "\n\n"))
    }

    /// build_prompt：(提示词, 给了模型的那几篇)。ordered 已按 ordered() 排好
    static func buildPrompt(group: String, ordered: [Member]) -> (prompt: String, shown: [Member]) {
        let (shown, items) = select(ordered)
        let days = ordered.map(\.date).filter { !$0.isEmpty }.sorted(by: R.less)
        let fill = ["{group}": flat(group), "{count}": String(ordered.count), "{shown}": String(shown.count),
                    "{first}": days.first ?? "不详", "{last}": days.last ?? "不详", "{items}": items]
        var out = "", rest = Substring(prompt)
        while let r = rest.range(of: #"\{(group|count|shown|first|last|items)\}"#, options: .regularExpression) {
            out += rest[..<r.lowerBound]
            out += fill[String(rest[r])] ?? ""
            rest = rest[r.upperBound...]
        }
        return (out + rest, shown)
    }

    // MARK: 解析

    struct Failure: Error, Equatable { let message: String }

    struct Theme: Equatable {
        var name: String
        var paths: [String]
    }

    struct Parsed: Equatable {
        var summary: [String]
        var themes: [Theme]
        var blurbs: [String: String]
    }

    static func jsonObject(_ text: String) throws -> [String: Any] {
        var s = R.strip(text)
        if let re = try? NSRegularExpression(pattern: "\\A```(?:json)?[ \\t]*\\n(.*)\\n[ \\t]*```\\z", options: [.dotMatchesLineSeparators]),
           let m = re.firstMatch(in: s, range: NSRange(s.startIndex..., in: s)), let r = Range(m.range(at: 1), in: s) {
            s = R.strip(String(s[r]))
        }
        guard R.hasPrefix(s, "{"), R.hasSuffix(s, "}") else { throw Failure(message: "模型回的不只是一个 JSON 对象") }
        guard OrganizePlan.strictJSON(s), let any = try? JSONSerialization.jsonObject(with: Data(s.utf8)) else {
            throw Failure(message: "模型回的 JSON 解析不出来")
        }
        guard let obj = any as? [String: Any] else { throw Failure(message: "模型回的不是 JSON 对象") }
        return obj
    }

    static func summary(_ raw: Any?) -> [String] {
        var list: [Any] = []
        if let s = raw as? String {
            // re.split(r"\n\s*\n", s)
            let re = try! NSRegularExpression(pattern: #"\n\s*\n"#)
            var parts: [Any] = [], last = s.startIndex
            for m in re.matches(in: s, range: NSRange(s.startIndex..., in: s)) {
                guard let r = Range(m.range, in: s) else { continue }
                parts.append(String(s[last..<r.lowerBound]))
                last = r.upperBound
            }
            parts.append(String(s[last...]))
            list = parts
        } else if let a = raw as? [Any] { list = a } else { return [] }
        return Array(list.compactMap { $0 as? String }.map { flat($0, paragraphChars) }.filter { !$0.isEmpty }.prefix(summaryMax))
    }

    static func repairThemes(_ themes: [(name: Any?, paths: [String])], order: [String]) -> [Theme] {
        let allowed = Set(order.map(R.scalars))
        var seen = Set<[Unicode.Scalar]>(), out: [Theme] = [], otherPaths: [String] = []
        for (name, paths) in themes {
            var keep: [String] = []
            for p in paths where allowed.contains(R.scalars(p)) && seen.insert(R.scalars(p)).inserted { keep.append(p) }
            let n = flat(name, themeNameChars)
            if keep.isEmpty { continue }
            if n.isEmpty || n == other || out.count >= maxThemes { otherPaths += keep; continue }
            out.append(Theme(name: n, paths: keep))
        }
        let otherSet = Set(otherPaths.map(R.scalars))
        otherPaths += order.filter { !seen.contains(R.scalars($0)) && !otherSet.contains(R.scalars($0)) }
        if !otherPaths.isEmpty { out.append(Theme(name: other, paths: otherPaths)) }
        return out
    }

    /// cut_blurb：不超过 limit 字原样；超了取前 limit 字，截到其中最后一个句末标点（中文「。！？；」哪里都算；
    /// 英文「.!?」后面紧跟空白或正好是原文末尾才算），截到的标点保留；一个都没有就取前 limit - 1 字加「…」
    static func cutBlurb(_ text: Any?, limit: Int = blurbChars) -> String {
        let b = R.scalars(flat(text))
        if b.count <= limit { return R.string(b) }
        let head = Array(b[0..<limit])
        let cjk = Set(blurbEndsCJK.unicodeScalars), latin = Set(blurbEndsLatin.unicodeScalars)
        var end = -1
        for (i, c) in head.enumerated() where cjk.contains(c) || (latin.contains(c) && (i + 1 == b.count || R.pySpace(b[i + 1]))) {
            end = i
        }
        if end >= 0 { return R.string(head[0...end]) }
        return R.string(head[0..<(limit - 1)]) + "…"
    }

    static func cleanBlurb(_ text: String, title: String) -> String {
        var b = flat(text)
        let t = flat(title)
        if !t.isEmpty, R.hasPrefix(b.folding(options: [.caseInsensitive], locale: nil), t.folding(options: [.caseInsensitive], locale: nil)) {
            let strip = Set(" ：:，,、—-–|｜".unicodeScalars)
            b = R.string(R.scalars(b).dropFirst(R.count(t)).drop { strip.contains($0) })
        }
        return cutBlurb(b)
    }

    // MARK: 显示：标题的共同前缀（core/fold_digest.shared_prefix）

    static let prefixDelims = Set("：:，,、；;。—|｜-".unicodeScalars)
    static func prefixDelim(_ u: Unicode.Scalar) -> Bool { R.pySpace(u) || prefixDelims.contains(u) }
    static func isCJK(_ u: Unicode.Scalar) -> Bool { (0x3400...0x9FFF).contains(u.value) || (0xF900...0xFAFF).contains(u.value) }

    /// 一组标题共同的开头（只用来显示时去掉，不改数据）；没有是空串。规则同 Python：
    /// 至少 3 篇；每个标题切成词（一个词连着后面的空白和中文标点），候选是前 k 个词（k 从 1 到词数 - 1），
    /// 要至少 2 个词或含至少 4 个汉字；以它开头（逐字比）、而且比它长的标题不少于篇数 × 0.7；取最长的（一样长取先出现的）
    static func sharedPrefix(_ titles: [String]) -> String {
        let n = titles.count
        if n < prefixMinItems { return "" }
        var order: [[Unicode.Scalar]] = []
        for t in titles {
            let u = R.scalars(t)
            if let f = u.first, prefixDelim(f) { continue }   // 开头是空白、标点：不切
            var tokens: [[Unicode.Scalar]] = [], i = 0
            while i < u.count {
                var j = i
                while j < u.count && !prefixDelim(u[j]) { j += 1 }
                while j < u.count && prefixDelim(u[j]) { j += 1 }
                tokens.append(Array(u[i..<j]))
                i = j
            }
            if tokens.count < 2 { continue }
            var cand: [Unicode.Scalar] = []
            for k in 1..<tokens.count {
                cand += tokens[k - 1]
                if (k >= prefixMinWords || cand.filter(isCJK).count >= prefixMinCJK) && !order.contains(cand) { order.append(cand) }
            }
        }
        var best: [Unicode.Scalar] = []
        let all = titles.map(R.scalars)
        for cand in order {
            let hits = all.filter { $0.count > cand.count && Array($0[0..<cand.count]) == cand }.count
            if Double(hits) >= Double(n) * prefixShare && cand.count > best.count { best = cand }
        }
        return R.string(best)
    }

    /// 显示用：去掉共同前缀以后的标题（没有前缀、或者去掉以后是空的：原样）
    static func strip(prefix: String, from title: String) -> String {
        guard !prefix.isEmpty, R.hasPrefix(title, prefix), R.count(title) > R.count(prefix) else { return title }
        return R.string(R.scalars(title).dropFirst(R.count(prefix)))
    }

    static func num(_ v: Any) -> Int? {
        if let n = v as? NSNumber {
            if CFGetTypeID(n) == CFBooleanGetTypeID() { return nil }
            let t = String(cString: n.objCType)
            return t == "d" || t == "f" ? nil : n.intValue
        }
        if let s = v as? String {
            let t = R.strip(s)
            let u = R.scalars(t)
            if (1...6).contains(u.count), u.allSatisfy({ ("0"..."9").contains($0) }) { return Int(t) }
        }
        return nil
    }

    /// parse_reply：shown 是给了模型的那几篇（编号从 1 起），ordered 是全部成员（从新到旧）
    static func parseReply(_ text: String, shown: [Member], ordered: [Member]) throws -> Parsed {
        let obj = try jsonObject(text)
        let sm = summary(obj["summary"])
        if sm.isEmpty { throw Failure(message: "模型没写综述") }
        var byNum: [Int: String] = [:]
        for (i, m) in shown.enumerated() { byNum[i + 1] = m.id }
        var themes: [(name: Any?, paths: [String])] = []
        for t in (obj["themes"] as? [Any]) ?? [] {
            guard let d = t as? [String: Any], let items = d["items"] as? [Any] else { continue }
            themes.append((d["name"], items.compactMap(num).compactMap { byNum[$0] }))
        }
        let order = ordered.map(\.id)
        var got: [String: String] = [:]
        for (k, v) in (obj["blurbs"] as? [String: Any]) ?? [:] {
            guard let n = num(k), let p = byNum[n], got[p] == nil, let s = v as? String else { continue }
            let b = cleanBlurb(s, title: shown[n - 1].title)
            if !b.isEmpty { got[p] = b }
        }
        var blurbs: [String: String] = [:]
        for m in ordered {
            let b = got[m.id].flatMap { $0.isEmpty ? nil : $0 } ?? cutBlurb(m.tldr)
            if !b.isEmpty { blurbs[m.id] = b }
        }
        return Parsed(summary: sm, themes: repairThemes(themes, order: order), blurbs: blurbs)
    }

    // MARK: 文件

    struct File: Equatable {
        var ruleID: String
        var ruleName: String
        var members: [String]
        var summary: [String]
        var themes: [Theme]
        var blurbs: [String: String]
        var writtenAt: Int
        var writtenBy: String
    }

    /// load + normalize：没有、坏了、版本更高、rule_id 对不上、summary 一段都没有：nil（当没有综述）
    static func parse(_ data: Data?, ruleID: String) -> File? {
        guard let obj = OrganizeRules.store(data) else { return nil }
        return normalize(obj, ruleID: ruleID)
    }

    static func normalize(_ data: [String: Any], ruleID: String) -> File? {
        guard let rid = data["rule_id"] as? String, R.isRuleID(rid), ruleID.isEmpty || rid == ruleID,
              let raw = data["members"] as? [Any], raw.allSatisfy({ ($0 as? String).map { !$0.isEmpty } ?? false }) else { return nil }
        var seen = Set<[Unicode.Scalar]>()
        let mem = raw.compactMap { $0 as? String }.map(nfc).filter { seen.insert(R.scalars($0)).inserted }.sorted(by: R.less)
        let sm = summary(data["summary"])
        if sm.isEmpty { return nil }
        var themes: [(name: Any?, paths: [String])] = []
        for t in (data["themes"] as? [Any]) ?? [] {
            guard let d = t as? [String: Any], let ps = d["paths"] as? [Any] else { continue }
            themes.append((d["name"], ps.compactMap { $0 as? String }.map(nfc)))
        }
        let allowed = Set(mem.map(R.scalars))
        var blurbs: [String: String] = [:]
        for (k, v) in (data["blurbs"] as? [String: Any]) ?? [:] {
            guard allowed.contains(R.scalars(nfc(k))), let s = v as? String, !flat(s).isEmpty else { continue }
            blurbs[nfc(k)] = cutBlurb(s)
        }
        var at = 0
        if let raw = data["written_at"], !(raw is NSNull) {
            guard let t = okTime(raw) else { return nil }
            at = t
        }
        let by = data["written_by"] as? String ?? ""
        return File(ruleID: rid, ruleName: flat(data["rule_name"], 80), members: mem, summary: sm,
                    themes: repairThemes(themes, order: mem), blurbs: blurbs, writtenAt: at, writtenBy: writers.contains(by) ? by : "")
    }

    /// 同 Python 的 MAX_TIME：written_at 最大 2^53
    static let maxTime: Double = 9007199254740992

    /// _ok_time：有限的数（不是布尔），0 到 2^53；合格给取整后的秒数（同 Python int()，向零取整）
    static func okTime(_ v: Any) -> Int? {
        guard let n = v as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID() else { return nil }
        let d = n.doubleValue
        let t = String(cString: n.objCType)
        if t == "d" || t == "f" {
            guard d.isFinite, d >= 0, d <= maxTime else { return nil }
            return Int(d)
        }
        let i = n.int64Value
        guard i >= 0, i <= 9_007_199_254_740_992, n.stringValue == String(i) else { return nil }
        return Int(i)
    }

    static func encode(_ f: File) -> Data {
        let obj: [String: Any] = ["version": version, "rule_id": f.ruleID, "rule_name": f.ruleName, "members": f.members,
                                  "summary": f.summary, "themes": f.themes.map { ["name": $0.name, "paths": $0.paths] },
                                  "blurbs": f.blurbs, "written_at": f.writtenAt, "written_by": f.writtenBy]
        return (try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys, .withoutEscapingSlashes, .prettyPrinted])) ?? Data()
    }

    /// is_stale：成员集合变了（按 NFC 比）
    static func isStale(_ f: File?, members: [String]) -> Bool {
        guard let f else { return true }
        return Set(f.members.map(R.scalars)) != Set(members.map { R.scalars(nfc($0)) })
    }
}
