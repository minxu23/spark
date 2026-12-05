import CryptoKit
import Foundation

/// 保险箱里每篇解密后的明文是一个「包」（JSON）：规则同电脑端 core/vault_safe.py 的 unpack、check_item、file_bytes、attachment。
/// 手机既解包（显示），也打包（手机发起放进保险箱时：打包、加密、交密文；打包的纯函数在文件后半，读本机文件在 VaultPackGather.swift）。
/// 只用 Foundation 和 CryptoKit，不碰文件、不联网、不写日志；包的内容只在内存里。
enum VaultPackError: Error, Equatable, LocalizedError {
    case unrecognized          // 不是 UTF-8 JSON 对象、format 不对、files 不对
    case newerVersion(Int)     // version 比这个版本认得的高
    case badData(String)       // 某个文件的 base64 不对（带 path）
    case checksum(String)      // 某个文件的 sha256 对不上（带 path）
    case tooLarge(Int)         // 打包后超过上限（带上限的 MB 数）
    case feedRecordUnreadable  // 信息文章的处理记录读不出来
    case recordsUnavailable(String)  // 处理记录、标签、摘录文件有，但手机上读不了或没下载全（带文件名）

    var errorDescription: String? {
        switch self {
        case .unrecognized: return "保险箱里这篇的格式不认识"
        case .newerVersion: return "保险箱里这篇是更新版本的 Spark 放进去的，这个版本打不开"
        case .badData: return "保险箱里这篇的内容不完整"
        case .checksum: return "保险箱里这篇的内容核对不上"
        case .tooLarge(let mb): return "这篇连图片超过 \(mb) MB，放不进保险箱"
        case .feedRecordUnreadable: return "这个订阅的处理记录读不出来，先没放"
        case .recordsUnavailable: return "手机上这篇的附属记录还没下载全，同步后再放"
        }
    }
}

enum VaultPack {
    static let format = "spark-vault-item"
    static let version = 1

    struct File: Sendable, Equatable {
        let path: String
        let role: String
        let data: String        // base64
        let sha256: String?     // 没有或空串就不核对
    }

    struct Item: Sendable, Equatable {
        let kind: String        // paper、clip、feed；总览页等是空串
        let path: String
        let title: String
        let date: String
        let source: String
        let url: String
        let addedAt: String     // 打包时写的，手机不重算
        let files: [File]       // files[0] 是文章，后面是附件
    }

    /// 解密后的明文 → 包。格式不认识、版本更高抛错（错误里不带内容）
    /// 注意：JSON 里有重复的键时，Swift 这边取第一个，Python（json.loads）取最后一个；不改，只记在这里
    static func parse(_ data: Data) throws -> Item {
        // 严格 UTF-8：坏字节、带 BOM（Python 的 json.loads 也不收）都不认
        guard String(data: data, encoding: .utf8) != nil, !data.starts(with: [0xEF, 0xBB, 0xBF]) else { throw VaultPackError.unrecognized }
        guard let obj = try? JSONSerialization.jsonObject(with: data, options: []), let dict = obj as? [String: Any],
              dict["format"] as? String == format else { throw VaultPackError.unrecognized }
        // version 要是整数（不是布尔、不是小数）
        guard let v = dict["version"] as? NSNumber, CFGetTypeID(v) != CFBooleanGetTypeID(), isInteger(v) else { throw VaultPackError.unrecognized }
        // 要能放进非负 Int64（比如 9223372036854775808、-1 都不认）
        guard let vi = Int64(v.stringValue), vi >= 0 else { throw VaultPackError.unrecognized }
        if vi > Int64(version) { throw VaultPackError.newerVersion(Int(clamping: vi)) }
        guard let list = dict["files"] as? [[String: Any]], !list.isEmpty else { throw VaultPackError.unrecognized }
        var files: [File] = []
        for f in list {
            guard let p = f["path"] as? String, let d = f["data"] as? String else { throw VaultPackError.unrecognized }
            let sha: String?
            if let s = f["sha256"] as? String { sha = s } else if f["sha256"] == nil || f["sha256"] is NSNull { sha = nil } else { sha = "\u{0}" }   // 不是字符串：核对时必然对不上
            files.append(File(path: p, role: f["role"] as? String ?? "", data: d, sha256: sha))
        }
        func str(_ k: String) -> String { dict[k] as? String ?? "" }
        return Item(kind: str("kind"), path: str("path"), title: str("title"), date: str("date"), source: str("source"),
                    url: str("url"), addedAt: str("added_at"), files: files)
    }

    private static func isInteger(_ n: NSNumber) -> Bool {
        switch CFNumberGetType(n) {
        case .sInt8Type, .sInt16Type, .sInt32Type, .sInt64Type, .charType, .shortType, .intType, .longType, .longLongType, .cfIndexType, .nsIntegerType:
            return true
        default:
            return false
        }
    }

    /// 一个文件的字节：base64 严格校验（不收空白、不收缺的补位），sha256 有值就核对
    static func fileBytes(_ f: File) throws -> Data {
        guard let data = strictBase64(f.data) else { throw VaultPackError.badData(f.path) }
        if let want = f.sha256, !want.isEmpty {
            let got = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
            if got != want { throw VaultPackError.checksum(f.path) }
        }
        return data
    }

    /// 文章原文的字节（files[0]）
    static func articleBytes(_ item: Item) throws -> Data { try fileBytes(item.files[0]) }

    /// 文章原文，有损解码：坏 UTF-8 变成 U+FFFD，去掉开头的 BOM，CRLF 和单独的 CR 都换成 LF（只用来显示）
    static func displayText(_ item: Item) throws -> String {
        var bytes = [UInt8](try articleBytes(item))
        if bytes.starts(with: [0xEF, 0xBB, 0xBF]) { bytes.removeFirst(3) }
        // 按字节换行（Swift 的 Character 把 \r\n 当一个字符，按字符找会漏）
        if bytes.contains(0x0D) {
            var out: [UInt8] = []
            out.reserveCapacity(bytes.count)
            var i = 0
            while i < bytes.count {
                if bytes[i] == 0x0D {
                    out.append(0x0A)
                    if i + 1 < bytes.count, bytes[i + 1] == 0x0A { i += 1 }
                } else {
                    out.append(bytes[i])
                }
                i += 1
            }
            bytes = out
        }
        return String(decoding: bytes, as: UTF8.self)
    }

    /// 包里 attachments/<name> 那个附件：files[1...] 里 path 最后一段等于 name 的那项。没有返回 nil
    static func attachment(_ item: Item, name: String) throws -> (path: String, data: Data)? {
        for f in item.files.dropFirst() where f.path.split(separator: "/", omittingEmptySubsequences: false).last.map(String.init) == name {
            return (f.path, try fileBytes(f))
        }
        return nil
    }

    /// 同 Python base64.b64decode(validate=True)：只收标准字母表，长度是 4 的倍数，= 只能在末尾（最多 2 个）
    static func strictBase64(_ s: String) -> Data? {
        let u = Array(s.utf8)
        guard u.count % 4 == 0 else { return nil }
        var pad = 0
        for (i, c) in u.enumerated() {
            switch c {
            case 0x41...0x5A, 0x61...0x7A, 0x30...0x39, 0x2B, 0x2F:
                if pad > 0 { return nil }
            case 0x3D:
                pad += 1
                if pad > 2 || i < u.count - 2 { return nil }
            default:
                return nil
            }
        }
        return Data(base64Encoded: s)
    }
}


// MARK: 打包（B8）
//
// 字段名、顺序、records 结构、title/date/source/url 照电脑端草稿 core/vault_safe.py：
//   _gather（files 的拼法：article 在前，附件按路径码点顺序，.pdf 不分大小写是 pdf，其余 image；data 标准 base64，sha256 原字节十六进制）、
//   _put_in 拼 item 的那几行、_meta_of、kind_of、_ATTACH_RE 加 attachment_paths 的取名、_split_excerpts、_take_excerpts、
//   clips.frontmatter、tags._read（只取 docs）、_feed_row。
// 下面的字符串处理一律按 Unicode 码点（Python 的 str），不按 Swift 的 Character（\r\n 在 Swift 里是一个字符）。

extension VaultPack {
    static let maxPackageBytes = 36 * 1024 * 1024

    struct Meta: Equatable {
        var title: String
        var date: String
        var source: String
        var url: String
    }

    /// 信息文章在处理记录里的那一行：id 是 entries 的键，row 是那一行（任意 JSON 值，原样放进 records.feed_row）
    struct FeedRow {
        var id: String
        var row: [String: Any]
    }

    /// 放进时间：en_US_POSIX、公历、yyyy-MM-dd'T'HH:mm:ssZ（同 Python time.strftime("%Y-%m-%dT%H:%M:%S%z")，如 +0800）
    static func addedAt(now: Date = Date(), timeZone: TimeZone = .current) -> String {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.calendar = Calendar(identifier: .gregorian)
        f.timeZone = timeZone
        f.dateFormat = "yyyy-MM-dd'T'HH:mm:ssZ"
        return f.string(from: now)
    }

    /// 拼包。超过 maxBytes（默认 36 MB，按整个包的字节数，同 Python pack_checked）抛 tooLarge
    static func build(rel: String, article: Data, attachments: [(path: String, data: Data)], feedRow: FeedRow?, tags: [String]?,
                      excerpts: [String], meta: Meta, addedAt: String, maxBytes: Int = maxPackageBytes) throws -> Data {
        func entry(_ path: String, _ role: String, _ d: Data) -> String {
            "{\"path\":\(js(path)),\"role\":\(js(role)),\"data\":\(js(d.base64EncodedString())),\"sha256\":\(js(sha256Hex(d)))}"
        }
        var files = [entry(rel, "article", article)]
        for a in attachments.sorted(by: { Array($0.path.unicodeScalars.map(\.value)).lexicographicallyPrecedes($1.path.unicodeScalars.map(\.value)) }) {
            files.append(entry(a.path, a.path.lowercased().hasSuffix(".pdf") ? "pdf" : "image", a.data))
        }
        let feed = feedRow.map { "{\"id\":\(js($0.id)),\"row\":\(jsonValue($0.row))}" } ?? "null"
        let tagText = tags.map { "[" + $0.map(js).joined(separator: ",") + "]" } ?? "null"
        let text = "{\"format\":\(js(format)),\"version\":\(version),\"kind\":\(js(kind(of: rel))),\"path\":\(js(rel)),"
            + "\"title\":\(js(meta.title)),\"date\":\(js(meta.date)),\"source\":\(js(meta.source)),\"url\":\(js(meta.url)),"
            + "\"added_at\":\(js(addedAt)),\"files\":[\(files.joined(separator: ","))],"
            + "\"records\":{\"feed_row\":\(feed),\"tags\":\(tagText),\"excerpts\":[\(excerpts.map(js).joined(separator: ","))]}}"
        let out = Data(text.utf8)
        if out.count > maxBytes { throw VaultPackError.tooLarge(maxBytes / (1024 * 1024)) }
        return out
    }

    static func sha256Hex(_ d: Data) -> String { SHA256.hash(data: d).map { String(format: "%02x", $0) }.joined() }

    // MARK: JSON 输出（同 json.dumps(ensure_ascii=False, separators=(",", ":"))）

    static func js(_ s: String) -> String {
        var out = "\""
        for u in s.unicodeScalars {
            switch u {
            case "\"": out += "\\\""
            case "\\": out += "\\\\"
            case "\n": out += "\\n"
            case "\r": out += "\\r"
            case "\t": out += "\\t"
            case "\u{08}": out += "\\b"
            case "\u{0C}": out += "\\f"
            default:
                if u.value < 0x20 { out += String(format: "\\u%04x", u.value) } else { out.unicodeScalars.append(u) }
            }
        }
        return out + "\""
    }

    /// 处理记录里那一行是任意 JSON：键按字母排（Python 保留文件里的顺序，值相等就行）
    static func jsonValue(_ v: Any) -> String {
        switch v {
        case is NSNull: return "null"
        case let s as String: return js(s)
        case let n as NSNumber:
            if CFGetTypeID(n) == CFBooleanGetTypeID() { return n.boolValue ? "true" : "false" }
            if isInteger(n) { return n.stringValue }
            return "\(n.doubleValue)"
        case let a as [Any]: return "[" + a.map(jsonValue).joined(separator: ",") + "]"
        case let d as [String: Any]: return "{" + d.keys.sorted().map { js($0) + ":" + jsonValue(d[$0]!) }.joined(separator: ",") + "}"
        default: return "null"
        }
    }

    // MARK: Python str 的空白、strip、splitlines

    /// str.isspace（也是 re 的 \s）认的字符
    static func isPySpace(_ u: Unicode.Scalar) -> Bool {
        switch u.value {
        case 0x09...0x0D, 0x1C...0x1F, 0x20, 0x85, 0xA0, 0x1680, 0x2000...0x200A, 0x2028, 0x2029, 0x202F, 0x205F, 0x3000: return true
        default: return false
        }
    }

    static func pyStrip(_ s: String) -> String {
        let u = Array(s.unicodeScalars)
        var a = 0, b = u.count
        while a < b, isPySpace(u[a]) { a += 1 }
        while b > a, isPySpace(u[b - 1]) { b -= 1 }
        var out = String.UnicodeScalarView()
        out.append(contentsOf: u[a..<b])
        return String(out)
    }

    /// str.splitlines()：\n \r \r\n \v \f \x1c \x1d \x1e \x85 \u2028 \u2029
    static func pySplitLines(_ s: [Unicode.Scalar]) -> [String] {
        var out: [String] = []
        var cur = String.UnicodeScalarView()
        var i = 0
        while i < s.count {
            let v = s[i].value
            if v == 0x0A || v == 0x0D || v == 0x0B || v == 0x0C || (0x1C...0x1E).contains(v) || v == 0x85 || v == 0x2028 || v == 0x2029 {
                out.append(String(cur)); cur = String.UnicodeScalarView()
                if v == 0x0D, i + 1 < s.count, s[i + 1].value == 0x0A { i += 1 }
            } else {
                cur.append(s[i])
            }
            i += 1
        }
        if !cur.isEmpty { out.append(String(cur)) }
        return out
    }

    /// 在 hay 里从 from 开始找 needle（码点），没有返回 nil
    static func find(_ needle: String, in hay: [Unicode.Scalar], from: Int = 0) -> Int? {
        let n = Array(needle.unicodeScalars)
        guard !n.isEmpty, hay.count >= n.count, from <= hay.count - n.count else { return nil }
        for i in from...(hay.count - n.count) where hay[i] == n[0] && Array(hay[i..<(i + n.count)]) == n { return i }
        return nil
    }

    // MARK: clips.frontmatter

    static func frontmatter(_ text: String) -> [String: String] {
        let t = Array(text.unicodeScalars)
        guard t.count >= 4, Array(t[0..<4]) == Array("---\n".unicodeScalars), let end = find("\n---\n", in: t, from: 4) else { return [:] }
        var out: [String: String] = [:]
        var body = String.UnicodeScalarView()
        body.append(contentsOf: t[4..<end])
        for line in pySplitLines(Array(body)) {
            guard let colon = line.unicodeScalars.firstIndex(of: ":") else { continue }
            let k = String(line.unicodeScalars[line.unicodeScalars.startIndex..<colon])
            var v = pyStrip(String(line.unicodeScalars[line.unicodeScalars.index(after: colon)...]))
            if v.hasPrefix("\""), let d = decodeJSONString(v) { v = d }   // 值以 " 开头：按 JSON 字符串解，解不开保留原文
            out[pyStrip(k)] = v
        }
        return out
    }

    /// json.loads 一个字符串（Python 默认 strict：原文里不许有控制字符）。不是合法的单个 JSON 字符串返回 nil
    static func decodeJSONString(_ v: String) -> String? {
        if v.unicodeScalars.contains(where: { $0.value < 0x20 }) { return nil }
        guard let obj = try? JSONSerialization.jsonObject(with: Data(v.utf8), options: [.fragmentsAllowed]) else { return nil }
        return obj as? String
    }

    // MARK: 路径规则（core/clips、core/layout；同手机 PathRules）

    static let clipFolders = ["Spark/剪藏", "Spark/论文"]
    static let paperFolder = "Spark/论文"
    static let indexName = "索引.md"
    static let trackDirs = ["信息", "信息跟进"]
    static let briefDir = "简报"

    /// clips.clip_folder
    static func clipFolder(_ path: String) -> String {
        guard path.hasSuffix(".md") else { return "" }
        for folder in clipFolders where path.hasPrefix(folder + "/") {
            let rest = String(path.dropFirst(folder.count + 1))
            return !rest.contains("/") && rest != indexName && !rest.hasPrefix(".") ? folder : ""
        }
        return ""
    }

    private static func normalized(_ path: String) -> String {
        var s = path.replacingOccurrences(of: "\\", with: "/")
        while s.hasPrefix("/") { s.removeFirst() }
        while s.hasSuffix("/") { s.removeLast() }
        return s
    }

    /// layout.spark_rel：「Spark/x/y」→「x/y」；不在 Spark/ 下 nil
    static func sparkRel(_ path: String) -> String? {
        let p = normalized(path)
        if p == "Spark" { return "" }
        return p.hasPrefix("Spark/") ? String(p.dropFirst(6)) : nil
    }

    /// clips.is_feed_article
    static func isFeedArticle(_ path: String) -> Bool {
        guard let rel = sparkRel(path), normalized(path).filter({ $0 == "/" }).count == 3 else { return false }
        let parts = rel.replacingOccurrences(of: "\\", with: "/").split(separator: "/").map(String.init)
        guard parts.count == 3, trackDirs.contains(parts[0]), parts[1] != briefDir, !parts[1].hasPrefix("."),
              parts[2].hasSuffix(".md"), !parts[2].hasPrefix("."), parts[2] != parts[1] + ".md" else { return false }
        return true
    }

    /// vault_safe.kind_of
    static func kind(of rel: String) -> String {
        if clipFolder(rel) == paperFolder { return "paper" }
        if !clipFolder(rel).isEmpty { return "clip" }
        if isFeedArticle(rel) { return "feed" }
        return ""
    }

    /// clips.article_folder
    static func articleFolder(_ rel: String) -> String {
        if isFeedArticle(rel) { return String(normalized(rel).split(separator: "/", omittingEmptySubsequences: false).dropLast().joined(separator: "/")) }
        return clipFolder(rel)
    }

    // MARK: vault_safe._meta_of

    static func meta(text: String, rel: String, feedRow: [String: Any]?) -> Meta {
        let fm = frontmatter(text)
        let base = rel.split(separator: "/", omittingEmptySubsequences: false).last.map(String.init) ?? rel
        var title = fm["title"] ?? ""
        if title.isEmpty {
            // re.search(r"^# (.+)$", text, re.M)：只按 \n 分行，.+ 至少一个字符（\r 也算，所以后面 strip）
            var found: String?
            var line = String.UnicodeScalarView()
            func check() {
                let u = Array(line.map { $0 })
                if found == nil, u.count >= 3, u[0] == "#", u[1] == " " { found = pyStrip(String(String.UnicodeScalarView(u[2...]))) }
            }
            for u in text.unicodeScalars {
                if u == "\n" { check(); line = String.UnicodeScalarView() } else { line.append(u) }
            }
            check()
            title = found ?? String(String.UnicodeScalarView(Array(base.unicodeScalars).dropLast(3)))
        }
        let entry = feedRow?["entry"] as? [String: Any] ?? [:]
        var date = fm["published"].flatMap { $0.isEmpty ? nil : $0 } ?? fm["clipped"].flatMap { $0.isEmpty ? nil : $0 } ?? ""
        func isDigit(_ u: Unicode.Scalar) -> Bool { u.properties.generalCategory == .decimalNumber }
        func ymd(_ d: [Unicode.Scalar]) -> String {
            func s(_ r: Range<Int>) -> String { String(String.UnicodeScalarView(d[r])) }
            return "\(s(0..<4))-\(s(4..<6))-\(s(6..<8))"
        }
        if date.isEmpty, let pd = entry["publish_date"] as? String {
            let d = Array(pd.unicodeScalars)
            if d.count == 8, d.allSatisfy(isDigit) { date = ymd(d) }
        }
        if date.isEmpty {
            let d = Array(base.unicodeScalars)
            if d.count >= 8, d[0..<8].allSatisfy(isDigit) { date = ymd(Array(d[0..<8])) }
        }
        var source = fm["source"] ?? ""
        if source.isEmpty, isFeedArticle(rel) { source = rel.split(separator: "/", omittingEmptySubsequences: false).map(String.init)[2] }
        var url = fm["url"] ?? ""
        if url.isEmpty { url = entry["url"] as? String ?? "" }   // 不是字符串的 url：Python 会 str() 它，这里当没有（处理记录里的 url 都是字符串）
        return Meta(title: title, date: date, source: source, url: url)
    }

    // MARK: 附件名（vault_safe._ATTACH_RE、attachment_paths）

    /// urllib.parse.unquote：%XX 按 UTF-8 解，坏字节换成 U+FFFD，不合格的 % 原样留着
    static func pyUnquote(_ s: String) -> String {
        let u = Array(s.utf8)
        var out: [UInt8] = []
        var i = 0
        func hex(_ c: UInt8) -> UInt8? {
            switch c { case 0x30...0x39: return c - 0x30; case 0x41...0x46: return c - 0x41 + 10; case 0x61...0x66: return c - 0x61 + 10; default: return nil }
        }
        while i < u.count {
            if u[i] == 0x25, i + 2 < u.count, let a = hex(u[i + 1]), let b = hex(u[i + 2]) {
                out.append(a << 4 | b)
                i += 3
            } else {
                out.append(u[i])
                i += 1
            }
        }
        return String(decoding: out, as: UTF8.self)
    }

    /// 正文里提到的附件名（按出现顺序，没去重）：attachments/ 后面连续的不是空白和 )]"'<>|#? 的字符，百分号解码；
    /// 去掉空名、点开头、含 / 或 \ 的
    static func attachmentNames(in text: String) -> [String] {
        let t = Array(text.unicodeScalars)
        let key = Array("attachments/".unicodeScalars)
        let stop = Set(")]\"'<>|#?".unicodeScalars)
        var out: [String] = []
        var i = 0
        while i + key.count <= t.count {
            guard Array(t[i..<(i + key.count)]) == key else { i += 1; continue }
            var j = i + key.count
            while j < t.count, !isPySpace(t[j]), !stop.contains(t[j]) { j += 1 }
            if j == i + key.count { i += 1; continue }   // 一个字符都没有：不算匹配，往后一格接着找
            let name = pyUnquote(String(String.UnicodeScalarView(t[(i + key.count)..<j])))
            if !name.isEmpty, !name.hasPrefix("."), !name.contains("/"), !name.contains("\\"), !name.unicodeScalars.contains("\u{0}") { out.append(name) }
            i = j
        }
        return out
    }

    // MARK: 摘录（vault_safe._split_excerpts、_take_excerpts）

    static func excerptTarget(_ rel: String) -> String { "出处：[[" + String(String.UnicodeScalarView(Array(rel.unicodeScalars).dropLast(3))) + "|" }

    /// 摘录.md（已按 Python 文本模式读：换行统一成 \n）→ 出处是这篇的几条
    static func excerpts(from text: String, rel: String) -> [String] {
        let t = Array(text.unicodeScalars)
        guard let i = find("\n## ", in: t) else { return [] }
        let rest = Array(t[(i + 1)...])
        // re.split(r"(?m)^(?=## )", rest)：在每个「行首且后面是 ## 」的位置切开，空段丢掉
        var cuts = [0]
        let mark = Array("## ".unicodeScalars)
        for p in 0..<rest.count where p > 0 && rest[p - 1] == "\n" && p + 3 <= rest.count && Array(rest[p..<(p + 3)]) == mark { cuts.append(p) }
        cuts.append(rest.count)
        let target = excerptTarget(rel)
        var out: [String] = []
        for k in 0..<(cuts.count - 1) where cuts[k + 1] > cuts[k] {
            let part = String(String.UnicodeScalarView(rest[cuts[k]..<cuts[k + 1]]))
            if part.unicodeScalars.count > 0, find(target, in: Array(part.unicodeScalars)) != nil { out.append(part) }
        }
        return out
    }

    /// Python 文本模式读文件的换行：\r\n 和单独的 \r 都变成 \n
    static func universalNewlines(_ s: String) -> String {
        guard s.unicodeScalars.contains("\r") else { return s }
        var out = String.UnicodeScalarView()
        let u = Array(s.unicodeScalars)
        var i = 0
        while i < u.count {
            if u[i] == "\r" { out.append("\n"); if i + 1 < u.count, u[i + 1] == "\n" { i += 1 } } else { out.append(u[i]) }
            i += 1
        }
        return String(out)
    }

    // MARK: 标签（tags._read 的 docs 部分）

    /// .tags.json 的内容 → 这篇的标签。坏文件、版本不是 1、这篇没有记录、记录不合格：nil
    static func tagDoc(from data: Data?, rel: String) -> [String]? {
        guard let data, String(data: data, encoding: .utf8) != nil,
              let obj = try? JSONSerialization.jsonObject(with: data, options: []), let dict = obj as? [String: Any] else { return nil }
        if let v = dict["version"] {
            guard let n = v as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID(), isInteger(n), n.int64Value == 1 else { return nil }
        }
        guard let key = sparkRel(rel), let docs = dict["docs"] as? [String: Any], let list = docs[key] as? [Any] else { return nil }
        let tags = list.compactMap { $0 as? String }
        return tags.count == list.count ? tags : nil
    }

    // MARK: 处理记录（vault_safe._feed_row）

    /// .manifest.json 的内容 → 这篇在里面的那一行。文件没有（nil）：没有这一行；坏文件、entries 不是对象：抛错。
    /// 与 Python 不同：同一个 relative_path 有几行时，Python 取文件里排最前的，这里 Dictionary 没有顺序，取键最小的
    static func feedRow(from data: Data?, name: String) throws -> FeedRow? {
        guard let data else { return nil }
        guard String(data: data, encoding: .utf8) != nil, let obj = try? JSONSerialization.jsonObject(with: data, options: []),
              let dict = obj as? [String: Any], let entries = dict["entries"] as? [String: Any] else { throw VaultPackError.feedRecordUnreadable }
        for eid in entries.keys.sorted() {
            if let row = entries[eid] as? [String: Any], row["relative_path"] as? String == name { return FeedRow(id: eid, row: row) }
        }
        return nil
    }
}
