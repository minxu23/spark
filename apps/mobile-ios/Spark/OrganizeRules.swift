import Foundation

/// 折叠规则和整理指令（手机这一份）：只用 Foundation，tests/test_fold_match_parity.py 用 swiftc 单独编这个文件，
/// 跟电脑 core/organize_rules.py（row_entry、fold_of、_valid、load）和 core/tag_organize.py（_where、_match、
/// validate_plan、parse_reply）跑同一份用例 tests/fixtures/fold_match_cases.json，结果要一样。
///
/// 跟 Python 对齐的几处细节：
/// - 字符串的相等、包含、前缀、长度都按码位（unicodeScalars）比，不按 Swift 的字素簇和标准等价；
/// - _fold 是 NFKC 再 casefold：这里用 precomposedStringWithCompatibilityMapping 再 folding(.caseInsensitive)；
/// - strip、\s 认的空白是 Python str.isspace 的那一套（pySpace）；
/// - 规则匹配用文件里原样存下的 where（_valid 只要求规范化不出错，匹配不先规范化）；
/// - 主机名照 urllib.parse.urlparse(url).hostname 的拆法（不去掉结尾的点）。
enum OrganizeRules {
    static let fileName = ".organize-rules.json"
    /// 相对笔记库根目录
    static let filePath = "Spark/.organize-rules.json"
    static let kinds = ["fold"]
    static let ruleWhereKeys = ["types", "domains", "source_contains", "folder", "title_contains", "paid"]
    static let whereKeys = ["types", "domains", "source_contains", "folder", "has_tag", "lacks_tag",
                            "title_contains", "date_from", "date_to", "paid"]
    static let types = ["clip", "paper", "episode", "talk", "track"]
    static let typeText = ["clip": "剪藏", "paper": "论文", "episode": "播客", "talk": "演讲", "track": "信息文章"]
    static let maxRules = 100
    static let nameMax = 40
    static let textMax = 200
    static let tagMaxChars = 20
    static let generic: Set<String> = ["ai", "人工智能", "科技", "技术"]
    /// 笔记库第一层文件夹 → 类型（同 core/organize_rules._TOP_TYPES）
    static let topTypes = ["剪藏": "clip", "论文": "paper", "信息": "track", "信息跟进": "track", "播客": "episode", "会议": "talk"]

    struct Failure: Error, Equatable { let message: String }

    // MARK: 码位比较、空白

    /// Python str.isspace 认的空白（也是 re 的 \s）
    static func pySpace(_ u: Unicode.Scalar) -> Bool {
        switch u.value {
        case 0x09...0x0D, 0x1C...0x20, 0x85, 0xA0, 0x1680, 0x2000...0x200A, 0x2028, 0x2029, 0x202F, 0x205F, 0x3000: return true
        default: return false
        }
    }

    static func scalars(_ s: String) -> [Unicode.Scalar] { Array(s.unicodeScalars) }
    static func string(_ u: some Sequence<Unicode.Scalar>) -> String { var v = String.UnicodeScalarView(); v.append(contentsOf: u); return String(v) }
    static func same(_ a: String, _ b: String) -> Bool { scalars(a) == scalars(b) }
    static func count(_ s: String) -> Int { s.unicodeScalars.count }
    static func hasPrefix(_ s: String, _ p: String) -> Bool { let a = scalars(s), b = scalars(p); return a.count >= b.count && Array(a[0..<b.count]) == b }
    static func hasSuffix(_ s: String, _ p: String) -> Bool { let a = scalars(s), b = scalars(p); return a.count >= b.count && Array(a[(a.count - b.count)...]) == b }
    static func contains(_ s: String, _ p: String) -> Bool {
        let a = scalars(s), b = scalars(p)
        if b.isEmpty { return true }
        guard a.count >= b.count else { return false }
        for i in 0...(a.count - b.count) where a[i] == b[0] && Array(a[i..<(i + b.count)]) == b { return true }
        return false
    }
    static func inList(_ s: String, _ list: [String]) -> Bool { list.contains { same($0, s) } }

    /// Python str.strip()
    static func strip(_ s: String) -> String {
        var u = scalars(s)
        while let f = u.first, pySpace(f) { u.removeFirst() }
        while let l = u.last, pySpace(l) { u.removeLast() }
        return string(u)
    }

    /// Python str.strip(chars) / lstrip / rstrip，chars 是 ASCII
    static func strip(_ s: String, chars: String, left: Bool = true, right: Bool = true) -> String {
        let set = Set(chars.unicodeScalars)
        var u = scalars(s)
        if left { while let f = u.first, set.contains(f) { u.removeFirst() } }
        if right { while let l = u.last, set.contains(l) { u.removeLast() } }
        return string(u)
    }

    /// re.sub(r"\s+", " ", s)
    static func squashSpace(_ s: String) -> String {
        var out: [Unicode.Scalar] = [], inSpace = false
        for u in s.unicodeScalars {
            if pySpace(u) { if !inSpace { out.append(" ") }; inSpace = true } else { out.append(u); inSpace = false }
        }
        return string(out)
    }

    /// core/tag_organize._fold：NFKC 再 casefold
    static func fold(_ s: String) -> String {
        s.precomposedStringWithCompatibilityMapping.folding(options: [.caseInsensitive], locale: nil)
    }

    static func hasControl(_ s: String) -> Bool { s.unicodeScalars.contains { $0.value < 32 || $0.value == 127 } }

    /// Python 的 str(v)（报错原因里用；只认 JSON 里会有的几种）
    static func pyStr(_ v: Any?) -> String {
        guard let v, !(v is NSNull) else { return "None" }
        if let s = v as? String { return s }
        if let n = v as? NSNumber {
            if CFGetTypeID(n) == CFBooleanGetTypeID() { return n.boolValue ? "True" : "False" }
            return n.stringValue
        }
        return "\(v)"
    }

    static func isString(_ v: Any?) -> Bool { v is String }

    // MARK: 列表行 → 条目

    struct Entry: Hashable {
        var path: String
        var title: String
        var source: String
        var host: String
        var type: String
        var tags: [String] = []
        /// YYYY-MM-DD 开头（只看前 10 个字）
        var date: String = ""
        /// 付费文章（文件头 paid: true，只有前半篇）；只有信息文章会是真
        var paid: Bool = false
        /// tags 里 Mac 去不掉的那几个（来自来源文件夹自带的标签、处理记录里的分类）；合并标签的预览用
        var fixed: [String] = []
    }

    /// 相对 Spark/ 的路径 → 类型；认不出来是空的
    static func typeOf(_ path: String) -> String {
        let first = path.split(separator: "/", maxSplits: 1, omittingEmptySubsequences: false).first.map(String.init) ?? ""
        return topTypes.first { same($0.key, first) }?.value ?? ""
    }

    /// urllib.parse.urlparse(url).hostname 的小写；拆不开（ValueError）或没有：空的
    static func hostOf(_ url: Any?) -> String {
        guard let raw = url as? String else { return "" }
        var u = scalars(raw)
        // 只去掉开头的 C0 控制字符和空格；再去掉所有 \t \r \n
        while let f = u.first, f.value <= 0x20 { u.removeFirst() }
        u.removeAll { $0 == "\t" || $0 == "\r" || $0 == "\n" }
        let schemeChars = Set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+-.".unicodeScalars)
        if let i = u.firstIndex(of: ":"), i > 0, u[0].isASCII, u[0].properties.isAlphabetic,
           u[0..<i].allSatisfy({ schemeChars.contains($0) }) {
            u = Array(u[(i + 1)...])
        }
        guard u.count >= 2, u[0] == "/", u[1] == "/" else { return "" }
        var netloc = Array(u[2...])
        if let end = netloc.firstIndex(where: { $0 == "/" || $0 == "?" || $0 == "#" }) { netloc = Array(netloc[..<end]) }
        let open = netloc.contains("["), close = netloc.contains("]")
        if open != close { return "" }
        var hostinfo = netloc
        if let at = netloc.lastIndex(of: "@") { hostinfo = Array(netloc[(at + 1)...]) }
        if open {
            // 方括号里的 IPv6（同 _check_bracketed_netloc、_check_bracketed_host）：括号前不能有字，括号后只能接 :端口
            guard let lb = hostinfo.firstIndex(of: "[") else { return "" }
            if lb != 0 { return "" }
            let rest = Array(hostinfo[(lb + 1)...])
            let rb = rest.firstIndex(of: "]") ?? rest.count
            let inner = Array(rest[..<rb])
            let after = rb < rest.count ? Array(rest[(rb + 1)...]) : []
            if !after.isEmpty && after.first != ":" { return "" }
            if !bracketedHostOK(string(inner)) { return "" }
            hostinfo = inner
        } else if let colon = hostinfo.firstIndex(of: ":") {
            hostinfo = Array(hostinfo[..<colon])
        }
        if !netloc.allSatisfy(\.isASCII) {
            let n = netloc.filter { !["@", ":", "#", "?"].contains($0) }
            let n2 = scalars(string(n).precomposedStringWithCompatibilityMapping)
            if n != n2 && n2.contains(where: { ["/", "?", "#", "@", ":"].contains($0) }) { return "" }
        }
        guard !hostinfo.isEmpty else { return "" }
        var host = hostinfo, zone: [Unicode.Scalar] = []
        if let pct = hostinfo.firstIndex(of: "%") { host = Array(hostinfo[..<pct]); zone = Array(hostinfo[pct...]) }
        return string(host).lowercased() + string(zone)
    }

    /// 方括号里的主机名：v 开头的未来写法，或者 IPv6 地址（可以带 %区号），IPv4 不算
    static func bracketedHostOK(_ h: String) -> Bool {
        if h.hasPrefix("v") { return h.range(of: #"\Av[a-fA-F0-9]+\..+\z"#, options: .regularExpression) != nil }
        let addr = h.split(separator: "%", maxSplits: 1, omittingEmptySubsequences: false)
        guard let a = addr.first, !a.isEmpty, a.allSatisfy(\.isASCII), !(addr.count == 2 && addr[1].isEmpty) else { return false }
        var buf = in6_addr()
        return inet_pton(AF_INET6, String(a), &buf) == 1
    }

    /// core/organize_rules.row_entry：剪藏、论文的来源用文件头里的；别的用所在那一层文件夹名。网址只对剪藏、论文、信息文章算
    static func rowEntry(path: String, title: String = "", source: String = "", url: String = "", paid: Bool = false) -> Entry {
        let typ = typeOf(path)
        let parts = path.split(separator: "/", omittingEmptySubsequences: false).map(String.init)
        let src = (typ == "clip" || typ == "paper") ? source : (parts.count > 2 ? parts[1] : "")
        let host = ["clip", "paper", "track"].contains(typ) ? hostOf(url) : ""
        return Entry(path: path, title: title, source: src, host: host, type: typ, paid: paid && typ == "track")
    }

    // MARK: 匹配（core/tag_organize._match）

    static func match(_ e: Entry, _ w: [String: Any], resolve: (String) -> String = { strip($0) }) -> Bool {
        if let t = w["types"] {
            guard let list = t as? [Any], list.contains(where: { ($0 as? String).map { same($0, e.type) } ?? false }) else { return false }
        }
        if let d = w["domains"] {
            let h = e.host
            guard !h.isEmpty, let list = d as? [Any],
                  list.contains(where: { ($0 as? String).map { same(h, $0) || hasSuffix(h, "." + $0) } ?? false }) else { return false }
        }
        if let s = w["source_contains"] as? String, !contains(fold(e.source), fold(s)) { return false }
        if let f = w["folder"] as? String, !hasPrefix(e.path, f + "/") { return false }
        if let t = w["has_tag"] as? String, !inList(resolve(t), e.tags) { return false }
        if let t = w["lacks_tag"] as? String, inList(resolve(t), e.tags) { return false }
        if let s = w["title_contains"] as? String, !contains(fold(e.title), fold(s)) { return false }
        if w["paid"] != nil && !e.paid { return false }
        let day = string(scalars(e.date).prefix(10))
        if let from = w["date_from"] as? String, !(!day.isEmpty && !less(day, from)) { return false }
        if let to = w["date_to"] as? String, !(!day.isEmpty && !less(to, day)) { return false }
        return true
    }

    /// 按码位比大小（同 Python 字符串比较）
    static func less(_ a: String, _ b: String) -> Bool { a.unicodeScalars.lexicographicallyPrecedes(b.unicodeScalars) }

    // MARK: 规则文件

    struct Rule: Equatable {
        let id: String
        let name: String
        /// 原样存下的条件（JSON 对象）
        let whereJSON: [String: Any]
        let raw: [String: Any]
        static func == (a: Rule, b: Rule) -> Bool { a.id == b.id && a.name == b.name && NSDictionary(dictionary: a.whereJSON).isEqual(to: b.whereJSON) }
    }

    static func isRuleID(_ v: Any?) -> Bool {
        guard let s = v as? String else { return false }
        let u = scalars(s)
        return u.count == 12 && u.allSatisfy { ("0"..."9").contains($0) || ("a"..."f").contains($0) }
    }

    /// core/organize_rules._valid
    static func valid(_ any: Any) -> Bool {
        guard let r = any as? [String: Any], isRuleID(r["id"]), let kind = r["kind"] as? String, inList(kind, kinds),
              let name = r["name"] as? String, !strip(name).isEmpty,
              let w = r["where"] as? [String: Any], !w.isEmpty, w.keys.allSatisfy({ inList($0, ruleWhereKeys) }) else { return false }
        return (try? normalizedWhere(w, action: "fold")) != nil
    }

    /// 文件内容 → 读得出来的 JSON 对象；没有、坏了、版本更高：nil（同 core/tag_chats.read_store）
    static func store(_ data: Data?) -> [String: Any]? {
        guard let data, let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        if let v = obj["version"] {
            guard let n = v as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID(),
                  String(cString: n.objCType) != "d", String(cString: n.objCType) != "f", n.intValue == 1 else { return nil }
        }
        return obj
    }

    /// core/organize_rules.load：合格的规则，按先后
    static func load(_ data: Data?) -> [Rule] {
        guard let obj = store(data), let list = obj["rules"] as? [Any] else { return [] }
        return list.filter(valid).compactMap { any in
            guard let r = any as? [String: Any] else { return nil }
            return Rule(id: r["id"] as! String, name: r["name"] as! String, whereJSON: r["where"] as! [String: Any], raw: r)
        }
    }

    /// core/organize_rules.fold_of：归第一条命中的
    static func foldOf(_ e: Entry, _ rules: [Rule]) -> Rule? {
        rules.first { match(e, $0.whereJSON) }
    }

    /// 综述成员（core/fold_digest.members）：tag_organize._entries 认的条目（entryType 是五种类型之一；随手记、简报、报告不算），
    /// 按列表行的条目归进 ruleID 这一组（命中几条归第一条）。是成员返回 NFC 的路径，不是 nil
    static func digestMember(row: Entry, entryType: String, rules: [Rule], ruleID: String) -> String? {
        guard inList(entryType, types), foldOf(row, rules)?.id == ruleID else { return nil }
        return row.path.precomposedStringWithCanonicalMapping
    }

    // MARK: 条件校验（core/tag_organize._where）

    static func domainOK(_ d: String) -> Bool {
        let u = scalars(d)
        guard u.count <= 253 else { return false }
        return d.range(of: #"\A(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}\z"#, options: .regularExpression) != nil
    }

    static func badText(_ v: Any?) -> Bool {
        guard let s = v as? String else { return true }
        let t = strip(s)
        return t.isEmpty || count(t) > textMax || hasControl(s)
    }

    static func text(_ v: Any?, _ field: String) throws -> String {
        if badText(v) { throw Failure(message: "条件 \(field) 要是一段不超过 \(textMax) 字的文字") }
        return strip(v as! String)
    }

    static func validDate(_ s: String) -> Bool {
        let u = scalars(s)
        guard u.count == 10, u[4] == "-", u[7] == "-",
              u.enumerated().allSatisfy({ $0.offset == 4 || $0.offset == 7 || ("0"..."9").contains($0.element) }) else { return false }
        let y = Int(string(u[0..<4]))!, m = Int(string(u[5..<7]))!, d = Int(string(u[8..<10]))!
        guard y >= 1, (1...12).contains(m), d >= 1 else { return false }
        let leap = (y % 4 == 0 && y % 100 != 0) || y % 400 == 0
        let days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
        return d <= days
    }

    /// tags._name_ok
    static func tagNameOK(_ tag: String) -> Bool {
        let t = strip(tag)
        if generic.contains(t.lowercased()) { return false }
        return !t.isEmpty && count(t) <= tagMaxChars && !t.unicodeScalars.contains("|") && !t.unicodeScalars.contains("｜") && !hasControl(tag)
    }

    static func tagArg(_ v: Any?, _ field: String) throws -> String {
        if v == nil || v is NSNull || (v as? String) == "" { throw Failure(message: "要给 \(field)") }
        guard let s = v as? String, tagNameOK(strip(s)) else {
            throw Failure(message: "「\(pyStr(v))」不能当标签：标签不超过 \(tagMaxChars) 个字，不能带竖线、换行，"
                          + "也不能是「AI」「人工智能」「科技」「技术」这类泛词")
        }
        return strip(s)
    }

    /// 条件 → 规范化的条件；不合格抛 Failure。键按 whereKeys 的顺序检查（Python 按 JSON 里的顺序；只有一处出错时结果一样）
    static func normalizedWhere(_ raw: Any?, action: String) throws -> [String: Any] {
        let rawObj: [String: Any]
        if raw == nil || raw is NSNull { rawObj = [:] } else if let o = raw as? [String: Any] { rawObj = o } else {
            throw Failure(message: "where 要是一个对象")
        }
        let unknown = rawObj.keys.filter { !inList($0, whereKeys) }.sorted(by: less)
        if !unknown.isEmpty { throw Failure(message: "不认识的条件：\(unknown.joined(separator: "、"))") }
        var out: [String: Any] = [:]
        for k in whereKeys {
            guard let v = rawObj[k] else { continue }
            switch k {
            case "types":
                guard let list = v as? [Any], !list.isEmpty,
                      list.allSatisfy({ ($0 as? String).map { inList($0, types) } ?? false }) else {
                    throw Failure(message: "types 要从 \(types.joined(separator: "、")) 里选，不能是空的")
                }
                let got = Set(list.compactMap { $0 as? String })
                out[k] = types.filter { got.contains($0) }
            case "domains":
                guard let list = v as? [Any], !list.isEmpty else { throw Failure(message: "domains 要是不空的域名列表") }
                var ds: [String] = []
                for d in list {
                    var d2 = (d as? String).map { strip(strip($0).lowercased(), chars: ".", left: false) } ?? ""
                    if hasPrefix(d2, "*.") { d2 = string(scalars(d2).dropFirst(2)) }
                    d2 = strip(d2, chars: ".", right: false)
                    if !domainOK(d2) { throw Failure(message: "域名写法不对：\(pyStr(d))") }
                    if !inList(d2, ds) { ds.append(d2) }
                }
                out[k] = ds
            case "source_contains", "title_contains":
                out[k] = try text(v, k)
            case "folder":
                var f = strip(try text(v, k), chars: "/")
                if hasPrefix(f, "Spark/") { f = string(scalars(f).dropFirst(6)) }
                let parts = f.split(separator: "/", omittingEmptySubsequences: false).map(String.init)
                if parts.contains(where: { $0.isEmpty || $0 == "." || $0 == ".." }) || f.unicodeScalars.contains("\\") {
                    throw Failure(message: "文件夹写法不对：\(pyStr(v))")
                }
                out[k] = parts.joined(separator: "/")
            case "has_tag", "lacks_tag":
                out[k] = try tagArg(v, k)
            case "paid":
                // Python 的 v is True：只认 JSON 的 true，1 和 "true" 都不算
                guard let n = v as? NSNumber, CFGetTypeID(n) == CFBooleanGetTypeID(), n.boolValue else { throw Failure(message: "paid 只能是 true") }
                out[k] = true
            default:
                let s = (v as? String).map(strip) ?? ""
                if !validDate(s) { throw Failure(message: "\(k) 要写成 YYYY-MM-DD：\(pyStr(v))") }
                out[k] = s
            }
        }
        if let a = out["date_from"] as? String, let b = out["date_to"] as? String, !a.isEmpty, !b.isEmpty, less(b, a) {
            throw Failure(message: "date_from 比 date_to 晚")
        }
        if out.isEmpty && action != "query" { throw Failure(message: "没有筛选条件：会命中整个笔记库，没有采用") }
        return out
    }

    /// core/organize_rules.check_name
    static func checkName(_ name: Any?) throws -> String {
        let n = (name as? String).map { strip(squashSpace($0)) } ?? ""
        if n.isEmpty { throw Failure(message: "折叠要给一个组名（name）") }
        if count(n) > nameMax { throw Failure(message: "组名最多 \(nameMax) 字") }
        return n
    }

    /// core/organize_rules.check_where
    static func checkWhere(_ w: [String: Any]) throws -> [String: Any] {
        let bad = w.keys.filter { !inList($0, ruleWhereKeys) }
        if !bad.isEmpty {
            let sortedBad = whereKeys.filter { bad.contains($0) }
            throw Failure(message: "折叠规则的条件只能用 \(ruleWhereKeys.joined(separator: "、"))，不能用 \(sortedBad.joined(separator: "、"))")
        }
        if w.isEmpty { throw Failure(message: "折叠规则要有条件，不然整个列表都折起来了") }
        return w
    }

    // MARK: 条件说给人听（core/tag_organize.describe_where）

    static func describe(_ w: [String: Any]) -> String {
        var parts: [String] = []
        if let t = w["types"] as? [String] { parts.append("类型：" + t.compactMap { typeText[$0] }.joined(separator: "、")) }
        if let d = w["domains"] as? [String] { parts.append("域名：" + d.joined(separator: "、")) }
        if let s = w["source_contains"] as? String { parts.append("来源名含「\(s)」") }
        if let s = w["folder"] as? String { parts.append("文件夹：\(s)") }
        if let s = w["has_tag"] as? String { parts.append("有标签「\(s)」") }
        if let s = w["lacks_tag"] as? String { parts.append("没有标签「\(s)」") }
        if let s = w["title_contains"] as? String { parts.append("标题含「\(s)」") }
        if w["paid"] != nil { parts.append("付费文章（只有前半篇）") }
        if w["date_from"] != nil || w["date_to"] != nil {
            let s = "日期：\(w["date_from"] as? String ?? "") 到 \(w["date_to"] as? String ?? "")"
            parts.append(s.replacingOccurrences(of: "： 到", with: "：到").trimmingCharacters(in: .whitespaces))
        }
        return parts.isEmpty ? "全部" : parts.joined(separator: "；")
    }

    // MARK: 卡片上的人话条件（core/tag_organize.plain_where，用例 tests/fixtures/organize_plain_cases.json）

    /// 「a」「a和b」「a、b和c」
    private static func joinAnd(_ words: [String]) -> String {
        words.count == 1 ? words[0] : words.dropLast().joined(separator: "、") + "和" + words[words.count - 1]
    }

    /// 条件和命中篇数写成一句话。例：来源名里有「a16z」、标题里有「Investing in」的 16 篇信息文章
    static func plainWhere(_ where: [String: Any], matched: Int) -> String {
        var parts: [String] = []
        if let d = `where`["domains"] as? [String] { parts.append("来自 " + d.joined(separator: " 或 ")) }
        if let s = `where`["source_contains"] as? String { parts.append("来源名里有「\(s)」") }
        if let s = `where`["folder"] as? String { parts.append("在「\(s)」文件夹里") }
        if let s = `where`["title_contains"] as? String { parts.append("标题里有「\(s)」") }
        if let s = `where`["has_tag"] as? String { parts.append("带标签「\(s)」") }
        if let s = `where`["lacks_tag"] as? String { parts.append("没有标签「\(s)」") }
        if `where`["paid"] != nil { parts.append("是付费文章（只有前半篇）") }
        let from = (`where`["date_from"] as? String).flatMap { $0.isEmpty ? nil : $0 }
        let to = (`where`["date_to"] as? String).flatMap { $0.isEmpty ? nil : $0 }
        if let f = from, let t = to { parts.append("\(f) 到 \(t) 之间") }
        else if let f = from { parts.append("\(f) 以后") }
        else if let t = to { parts.append("\(t) 以前") }
        var noun = "文章"
        if let t = `where`["types"] as? [String], !t.isEmpty { noun = joinAnd(t.compactMap { typeText[$0] }) }
        if parts.isEmpty { return "全部 \(matched) 篇\(noun)" }
        let head = parts.joined(separator: "、")
        let gap = head.last.map { $0.isASCII && ($0.isLetter || $0.isNumber) } == true ? " " : ""   // 英文、数字和中文之间空一格
        return "\(head)\(gap)的 \(matched) 篇\(noun)"
    }

    // MARK: 改规则文件（纯函数：旧内容 → 新内容）

    /// 新的 12 位十六进制 id（规则 id、op_id 共用）
    static func newID() -> String { String(UUID().uuidString.lowercased().replacingOccurrences(of: "-", with: "").prefix(12)) }

    /// 规则文件里的全部条目（不管合不合格），文件坏了是空的
    static func rawRules(_ data: Data?) -> [[String: Any]] {
        ((store(data)?["rules"] as? [Any]) ?? []).compactMap { $0 as? [String: Any] }
    }
}

/// 整理指令（手机这一份）：校验同 core/tag_organize.validate_plan，但手机第一版只收
/// add_tag、remove_tag、query、fold、delete_rule（merge 留给 Mac）。解析模型回复同 parse_reply。
enum OrganizePlan {
    static let actions = ["add_tag", "remove_tag", "merge", "query", "fold", "delete_rule"]
    /// 手机上能出卡片的动作
    static let phoneActions = ["add_tag", "remove_tag", "query", "fold", "delete_rule"]
    static let ruleActions = ["fold", "delete_rule"]
    static let planKeys = ["action", "tag", "where", "src", "dst", "suggest", "name", "rule"]
    static let maxPlans = 8
    static let modelSuggestMax = 3
    static let replyChars = 1000
    static let mergeOnMac = "合并标签这一版只能在 Mac 上做"

    typealias Failure = OrganizeRules.Failure
    private typealias R = OrganizeRules

    static func empty(_ v: Any?) -> Bool {
        guard let v, !(v is NSNull) else { return true }
        if let s = v as? String { return s.isEmpty }
        if let a = v as? [Any] { return a.isEmpty }
        if let d = v as? [String: Any] { return d.isEmpty }
        return false
    }

    /// 校验一条（同 Python validate_plan；phone 为 true 时 merge 也拒绝）。返回规范化的指令
    static func validate(_ any: Any?, phone: Bool = true) throws -> [String: Any] {
        guard let raw = any as? [String: Any] else { throw Failure(message: "指令要是一个 JSON 对象") }
        let unknown = raw.keys.filter { !R.inList($0, planKeys) }.sorted(by: R.less)
        if !unknown.isEmpty { throw Failure(message: "不认识的字段：\(unknown.joined(separator: "、"))") }
        guard let action = raw["action"] as? String, R.inList(action, actions) else {
            throw Failure(message: "不认识的动作：\(R.pyStr(raw["action"]))")
        }
        var sug: [String] = []
        if let s = raw["suggest"] {
            guard let list = s as? [Any] else { throw Failure(message: "suggest 要是标签列表") }
            for x in list {
                guard let t = x as? String else { continue }
                let n = R.strip(t)
                if R.tagNameOK(n), !R.inList(n, sug) { sug.append(n) }
            }
            sug = Array(sug.prefix(modelSuggestMax))
        }
        if ruleActions.contains(action) { return try validateRule(raw, action) }
        for k in ["name", "rule"] where raw.keys.contains(k) { throw Failure(message: "\(action) 不带 \(k)") }
        if action == "merge" {
            if phone { throw Failure(message: mergeOnMac) }
            throw Failure(message: "merge 这里不校验")
        }
        for k in ["src", "dst"] where raw.keys.contains(k) { throw Failure(message: "\(action) 不带 \(k)") }
        var out: [String: Any] = ["action": action, "where": try R.normalizedWhere(raw["where"], action: action)]
        if action == "query" {
            if let t = raw["tag"], !(t is NSNull), (t as? String) != "" { throw Failure(message: "query 不带 tag") }
            return out
        }
        out["tag"] = try R.tagArg(raw["tag"], "tag")
        out["suggest"] = sug
        return out
    }

    private static func validateRule(_ raw: [String: Any], _ action: String) throws -> [String: Any] {
        let allowed = action == "fold" ? ["action", "name", "where"] : ["action", "rule"]
        let extra = planKeys.filter { k in raw.keys.contains(k) && !allowed.contains(k) && !empty(raw[k]) }
        if !extra.isEmpty { throw Failure(message: "\(action) 不带 \(extra.joined(separator: "、"))") }
        if action == "delete_rule" {
            guard R.isRuleID(raw["rule"]) else { throw Failure(message: "delete_rule 要给 rule（规则 id，12 位十六进制）") }
            return ["action": action, "rule": raw["rule"] as! String]
        }
        let name = try R.checkName(raw["name"])
        let w = try R.checkWhere(try R.normalizedWhere(raw["where"], action: action))
        return ["action": action, "name": name, "where": w]
    }

    struct Reply {
        let reply: String
        let plans: [Any]
        let dropped: Int
    }

    /// JSONSerialization 收尾逗号（Python json 不收）：字符串外面有「, 再接 } 或 ]」就算解析不出来
    static func strictJSON(_ s: String) -> Bool {
        var inString = false, escaped = false, comma = false
        for u in s.unicodeScalars {
            if inString {
                if escaped { escaped = false } else if u == "\\" { escaped = true } else if u == "\"" { inString = false }
                continue
            }
            switch u {
            case "\"": inString = true; comma = false
            case ",": comma = true
            case "}", "]": if comma { return false }
            case " ", "\t", "\n", "\r": break
            default: comma = false
            }
        }
        return true
    }

    /// 同 core/tag_organize.parse_reply：整个回复必须就是一个 JSON 对象（可以包在一个代码块里）
    static func parse(_ text: String) throws -> Reply {
        var s = R.strip(text)
        if let re = try? NSRegularExpression(pattern: "\\A```(?:json)?[ \\t]*\\n(.*)\\n[ \\t]*```\\z", options: [.dotMatchesLineSeparators]),
           let m = re.firstMatch(in: s, range: NSRange(s.startIndex..., in: s)), let r = Range(m.range(at: 1), in: s) {
            s = R.strip(String(s[r]))
        }
        guard R.hasPrefix(s, "{"), R.hasSuffix(s, "}") else { throw Failure(message: "模型回的不只是一个 JSON 对象，没有采用") }
        guard strictJSON(s), let any = try? JSONSerialization.jsonObject(with: Data(s.utf8)) else {
            throw Failure(message: "模型回的 JSON 解析不出来，没有采用")
        }
        guard let obj = any as? [String: Any] else { throw Failure(message: "模型回的不是 JSON 对象，没有采用") }
        let reply = (obj["reply"] as? String).map { R.string(R.scalars(R.strip($0)).prefix(replyChars)) } ?? ""
        var plans: [Any] = []
        if let p = obj["plans"], !(p is NSNull) {
            guard let list = p as? [Any] else { throw Failure(message: "模型回的 plans 不是列表，没有采用") }
            plans = list
        }
        if reply.isEmpty && plans.isEmpty { throw Failure(message: "模型没给回复，也没给指令") }
        return Reply(reply: reply, plans: Array(plans.prefix(maxPlans)), dropped: max(0, plans.count - maxPlans))
    }
}
