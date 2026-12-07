import CryptoKit
import Foundation

/// 剪藏推荐到云端广场之前的准备（手机、Mac 共用；Mac 端是软链接）。纯函数，不联网、不读文件。
/// - stripNotes、notesLeft 是 Python core/annotations.strip_notes、notes_left 的移植，必须逐字一致：
///   用例同一个文件 tests/fixtures/strip_notes_cases.json，另有跟 Python 直接对比的用例（tests/test_cloud_clip_share.py）。
/// - Python 按码点数下标；这里全程按 UTF-16 单元（NSRegularExpression 的下标也是 UTF-16）。不用 Character、count、split：
///   "\r\n" 在 Swift 里是一个 Character，表情组合、组合符号的个数也跟 Python 不一样。
/// - 正则都加 useUnixLineSeparators（只认 \n 是换行，同 Python）；Python 的 \Z 写成 ICU 的 \z。
enum CloudShare {
    static let mb = 1024 * 1024
    static let maxMarkdown = 2 * mb
    static let maxImages = 30
    static let maxImage = 20 * mb
    static let maxTotal = 50 * mb
    /// 文件头只留这些键（同 Python SHARE_FRONT_KEYS）
    static let frontKeys: Set<String> = ["title", "source", "url", "author", "date", "published", "lang"]

    private static let maskUnit: UInt16 = 0xE000      // 同 Python CODE_MASK（U+E000）
    private static let nl: UInt16 = 0x0A

    // MARK: 正则（跟 core/annotations.py、cloud/public/square_clips.py 一一对应）

    private static func re(_ p: String, lines: Bool = false, dotAll: Bool = false) -> NSRegularExpression {
        var o: NSRegularExpression.Options = [.useUnixLineSeparators]
        if lines { o.insert(.anchorsMatchLines) }
        if dotAll { o.insert(.dotMatchesLineSeparators) }
        return try! NSRegularExpression(pattern: p, options: o)
    }

    private static let markRe = re(#"(?<!=)==([^=\n](?:=?[^=\n])*)==(?!=)((?:\[\^note-\d+\])*)"#)
    private static let markTextRe = re(#"(?<!=)==([^=\n](?:=?[^=\n])*)==(?!=)"#)
    private static let fenceOpenRe = re(#"^ {0,3}(?:(`{3,})[^`]*|(~{3,}).*)$"#)
    private static let fenceCloseRe = re(#"^ {0,3}(`{3,}|~{3,})[ \t]*$"#)
    private static let inlineCodeRe = re(#"`[^`\n]*`"#)
    private static let dropHeadRe = re(#"^## (?:读后感|以前的划线)[ \t]*$"#, lines: true)
    private static let reflectionRe = re(#"^## 读后感[ \t]*$"#, lines: true)
    private static let sectionEndRe = re(#"^#{1,2} "#, lines: true)
    private static let defRe = re(#"^\[\^note-[^\]\n]*\]:.*(?:\n|\z)(?:[ \t]*\n)*"#, lines: true)
    private static let refRe = re(#"\[\^note-[^\]\n]*\]"#)
    private static let remarkRe = re(#"^- 备注：.*(?:\n|\z)"#, lines: true)
    private static let firstH2Re = re(#"^## "#, lines: true)
    private static let rawNoteLineRe = re(#"^(?:## 读后感[ \t]*$|\[\^note-)"#, lines: true)
    private static let frontRe = re(#"\A---\n(.*?)\n?---[ \t]*(?:\n|\z)"#, dotAll: true)
    private static let stubLineRe = re(#"^stub:[ \t]*true[ \t]*$"#, lines: true)
    /// 同服务端 IMAGE_REF_RE；Python 的 \s 写成显式字符类（ICU 的 \s 跟 Python 的不完全一样）
    private static let imageRefRe = re(#"(?<=\]\()attachments/([0-9a-f]{16}\.(?:jpg|png|gif|webp))(?=[)\t\n\x{0B}\f\r\x{1C}-\x{1F}\x{85}\p{Z}])"#)
    static let imageNameRe = re(#"\A[0-9a-f]{16}\.(?:jpg|png|gif|webp)\z"#)

    // MARK: UTF-16 小工具

    private static func str<C: Collection>(_ u: C) -> String where C.Element == UInt16 { String(decoding: u, as: UTF16.self) }
    private static func whole(_ s: String) -> NSRange { NSRange(location: 0, length: s.utf16.count) }

    /// Python str.isspace() 认的空白
    static func isPySpace(_ c: UInt16) -> Bool {
        switch c {
        case 0x09...0x0D, 0x1C...0x1F, 0x20, 0x85, 0xA0, 0x1680, 0x2000...0x200A, 0x2028, 0x2029, 0x202F, 0x205F, 0x3000: return true
        default: return false
        }
    }

    /// Python s.strip()
    static func pyStrip(_ s: String) -> String {
        let u = Array(s.utf16)
        var a = 0, b = u.count
        while a < b, isPySpace(u[a]) { a += 1 }
        while b > a, isPySpace(u[b - 1]) { b -= 1 }
        return str(u[a..<b])
    }

    /// 按 \n 切成行（同 Python str.split("\n")，空行留着）
    private static func splitLines(_ u: [UInt16]) -> [ArraySlice<UInt16>] {
        var out: [ArraySlice<UInt16>] = []
        var start = 0
        for (i, c) in u.enumerated() where c == nl {
            out.append(u[start..<i]); start = i + 1
        }
        out.append(u[start..<u.count])
        return out
    }

    // MARK: 代码块、行内代码

    /// 同 Python mask_code：代码块、行内代码里的字换成 U+E000（换行不换），长度（UTF-16 单元）不变
    static func maskCode(_ text: String) -> [UInt16] {
        let u = Array(text.utf16)
        let lines = splitLines(u).map { str($0) }
        let code = fencedLines(lines)
        var out = u
        var at = 0
        for (i, ln) in lines.enumerated() {
            let n = ln.utf16.count
            if code.contains(i) {
                for k in at..<(at + n) { out[k] = maskUnit }
            } else {
                for m in inlineCodeRe.matches(in: ln, range: whole(ln)) {
                    for k in (at + m.range.location)..<(at + m.range.location + m.range.length) { out[k] = maskUnit }
                }
            }
            at += n + 1
        }
        return out
    }

    /// 同 Python _fenced_lines：代码块占的行号（含开头行、关闭行）。没关上的开头行不算代码
    static func fencedLines(_ lines: [String]) -> Set<Int> {
        let n = lines.count
        var closes: [UInt16: [Int]] = [0x60: Array(repeating: 0, count: n), 0x7E: Array(repeating: 0, count: n)]
        for (i, ln) in lines.enumerated() {
            if let m = fenceCloseRe.firstMatch(in: ln, options: [.anchored], range: whole(ln)) {
                let f = (ln as NSString).substring(with: m.range(at: 1)).utf16
                closes[f.first!]![i] = f.count
            }
        }
        var later: [UInt16: [Int]] = [:]
        for (ch, cl) in closes {
            var lt = Array(repeating: 0, count: n + 1)
            for i in stride(from: n - 1, through: 0, by: -1) { lt[i] = max(cl[i], lt[i + 1]) }
            later[ch] = lt
        }
        var code = Set<Int>()
        var i = 0
        while i < n {
            let ln = lines[i]
            if let m = fenceOpenRe.firstMatch(in: ln, options: [.anchored], range: whole(ln)) {
                let r = m.range(at: 1).location != NSNotFound ? m.range(at: 1) : m.range(at: 2)
                let fence = (ln as NSString).substring(with: r).utf16
                let ch = fence.first!, k = fence.count
                if later[ch]![i + 1] >= k {
                    let cl = closes[ch]!
                    let j = ((i + 1)..<n).first { cl[$0] >= k }!
                    for x in i...j { code.insert(x) }
                    i = j + 1
                    continue
                }
            }
            i += 1
        }
        return code
    }

    // MARK: 文件头

    /// 同 Python split_front：(文件头那一段，含两条 ---；没有是空串, 后面的正文)
    static func splitFront(_ text: String) -> (front: String, body: String) {
        guard let m = frontRe.firstMatch(in: text, options: [.anchored], range: whole(text)) else { return ("", text) }
        let u = Array(text.utf16), e = m.range.location + m.range.length
        return (str(u[0..<e]), str(u[e...]))
    }

    /// 同 Python share_front：文件头只留 frontKeys（键后面缩进的续行跟着键走）；一个都不剩就整段去掉
    static func shareFront(_ text: String) -> String {
        guard let m = frontRe.firstMatch(in: text, options: [.anchored], range: whole(text)) else { return text }
        let u = Array(text.utf16)
        let g = m.range(at: 1)
        var keep: [String] = []
        var on = false
        for slice in splitLines(Array(u[g.location..<(g.location + g.length)])) {
            let ln = str(slice)
            let first = slice.first
            let dash = slice.count >= 2 && slice[slice.startIndex] == 0x2D && slice[slice.startIndex + 1] == 0x20
            if first == 0x20 || first == 0x09 || (dash && !slice.contains(0x3A)) {
                if on { keep.append(ln) }
                continue
            }
            if let c = slice.firstIndex(of: 0x3A) {
                on = frontKeys.contains(pyStrip(str(slice[slice.startIndex..<c])))
            } else {
                on = false
            }
            if on { keep.append(ln) }
        }
        let e = m.range.location + m.range.length
        var rest = Array(u[e...])
        if keep.isEmpty {
            while rest.first == nl { rest.removeFirst() }
            return str(rest)
        }
        return "---\n" + keep.joined(separator: "\n") + "\n---\n" + str(rest)
    }

    /// 同 Python annotations.is_stub：文件头里 stub: true
    static func isStub(_ text: String) -> Bool {
        guard let m = frontRe.firstMatch(in: text, options: [.anchored], range: whole(text)) else { return false }
        return stubLineRe.firstMatch(in: text, range: m.range(at: 1)) != nil
    }

    // MARK: 去笔记

    private static func stripBody(_ body: String) -> String {
        let bu = Array(body.utf16)
        let ms = str(maskCode(body))
        let len = bu.count
        var drop = Array(repeating: false, count: len)
        func cut(_ a: Int, _ b: Int) { if a < b { for k in a..<b { drop[k] = true } } }

        for h in dropHeadRe.matches(in: ms, range: whole(ms)) {
            let s = h.range.location + h.range.length
            let nxt = sectionEndRe.firstMatch(in: ms, options: [.withoutAnchoringBounds, .withTransparentBounds],
                                              range: NSRange(location: s, length: len - s))
            cut(h.range.location, nxt?.range.location ?? len)
        }
        for m in defRe.matches(in: ms, range: whole(ms)) { cut(m.range.location, m.range.location + m.range.length) }
        let first = firstH2Re.firstMatch(in: ms, range: whole(ms))?.range.location ?? len
        // Python finditer(masked, 0, endpos)：只看前 endpos 个字，\Z 在 endpos 也算（ICU 的范围默认锚在边界上，一样）
        for m in remarkRe.matches(in: ms, range: NSRange(location: 0, length: first)) {
            cut(m.range.location, m.range.location + m.range.length)
        }
        for m in markRe.matches(in: ms, range: whole(ms)) {
            if drop[m.range.location] { continue }
            let g = m.range(at: 1)
            cut(m.range.location, g.location)
            cut(g.location + g.length, m.range.location + m.range.length)
        }
        for m in refRe.matches(in: ms, range: whole(ms)) { cut(m.range.location, m.range.location + m.range.length) }

        var out: [UInt16] = []
        out.reserveCapacity(len)
        for (i, c) in bu.enumerated() where !drop[i] { out.append(c) }
        guard out.contains(where: { !isPySpace($0) }) else { return "" }
        while out.last == nl { out.removeLast() }
        return str(out) + "\n"
    }

    /// 推荐剪藏前去掉自己的笔记（同 Python strip_notes）
    static func stripNotes(_ text: String) -> String {
        let (front, body) = splitFront(shareFront(text))
        return front + stripBody(body)
    }

    /// 同 Python notes_left：服务端会拒收的剩余笔记（mark、note、reflection、raw_line、remark），没有是空
    static func notesLeft(_ text: String) -> [String] {
        let body = splitFront(text).body
        let ms = str(maskCode(body))
        var out: [String] = []
        if markTextRe.firstMatch(in: ms, range: whole(ms)) != nil { out.append("mark") }
        if (ms as NSString).range(of: "[^note-", options: .literal).location != NSNotFound { out.append("note") }
        if reflectionRe.firstMatch(in: ms, range: whole(ms)) != nil { out.append("reflection") }
        if rawNoteLineRe.firstMatch(in: body, range: whole(body)) != nil { out.append("raw_line") }
        let first = firstH2Re.firstMatch(in: ms, range: whole(ms))?.range.location ?? ms.utf16.count
        if remarkRe.firstMatch(in: ms, range: NSRange(location: 0, length: first)) != nil { out.append("remark") }
        return out
    }

    // MARK: 原链接（同 core/clips.frontmatter + square_clips.link_of）

    /// Python str.splitlines() 认的换行
    private static func pySplitLines(_ s: String) -> [String] {
        let u = Array(s.utf16)
        var out: [String] = []
        var start = 0, i = 0
        while i < u.count {
            switch u[i] {
            case 0x0D:
                out.append(str(u[start..<i]))
                i += (i + 1 < u.count && u[i + 1] == 0x0A) ? 2 : 1
                start = i
                continue
            case 0x0A, 0x0B, 0x0C, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029:
                out.append(str(u[start..<i]))
                start = i + 1
            default: break
            }
            i += 1
        }
        if start < u.count { out.append(str(u[start...])) }
        return out
    }

    /// 同 core/clips.frontmatter：没有文件头是空字典；值以 " 开头的按 JSON 字符串解
    static func frontValues(_ text: String) -> [String: String] {
        guard text.hasPrefix("---\n") else { return [:] }
        let ns = text as NSString
        let end = ns.range(of: "\n---\n", options: .literal, range: NSRange(location: 4, length: ns.length - 4)).location
        guard end != NSNotFound else { return [:] }
        var out: [String: String] = [:]
        for line in pySplitLines(ns.substring(with: NSRange(location: 4, length: end - 4))) {
            let lu = Array(line.utf16)
            guard let c = lu.firstIndex(of: 0x3A) else { continue }
            var v = pyStrip(str(lu[(c + 1)...]))
            if v.utf16.first == 0x22, let d = try? JSONSerialization.jsonObject(with: Data(v.utf8), options: .fragmentsAllowed) as? String {
                v = d
            }
            out[pyStrip(str(lu[..<c]))] = v
        }
        return out
    }

    /// 原链接：文件头 url，没有再取 source；都要是 http(s) 网址，否则 nil。
    /// 比服务端略严（只会少放，不会多放）：前缀按 ASCII 比，Python re.I 还认 ſ（U+017F）当 s；JSON 值里的单个代理项这里解不出
    static func link(_ md: String) -> String? {
        let f = frontValues(md)
        for key in ["url", "source"] {
            let v = pyStrip(f[key] ?? "")
            let u = Array(v.utf16)
            // 前缀按 ASCII 不分大小写比（同 Python re.I）；不用 String.hasPrefix：它按字形比，后面跟组合符号时会不一样
            func head(_ p: String) -> Bool {
                let pu = Array(p.utf16)
                return u.count > pu.count && zip(u, pu).allSatisfy { ($0 >= 0x41 && $0 <= 0x5A ? $0 + 0x20 : $0) == $1 }
            }
            let n = head("https://") ? 8 : head("http://") ? 7 : 0
            if n > 0, !u[n...].contains(where: isPySpace) { return v }
        }
        return nil
    }

    // MARK: 推荐前的检查

    struct Prepared: Equatable {
        /// 去完笔记、换行统一成 \n 的全文
        var markdown: String
        /// 正文引用的本篇图片名（按出现的先后，不重复）
        var imageNames: [String]
    }

    /// 能不能推荐、推荐的正文。不能推荐时抛 CloudFormError（文字跟服务端的一致）
    static func prepare(_ raw: String) throws -> Prepared {
        let text = raw.replacingOccurrences(of: "\r\n", with: "\n", options: .literal).replacingOccurrences(of: "\r", with: "\n", options: .literal)
        if isStub(text) { throw CloudFormError("这篇还没抓到正文，不能推荐") }
        let md = stripNotes(text)
        if md.utf16.contains(0) { throw CloudFormError("正文里不能有空字符") }
        if pyStrip(splitFront(md).body).isEmpty { throw CloudFormError("正文是空的，不能推荐") }
        let left = notesLeft(md)
        if left.contains("raw_line") {
            throw CloudFormError("这篇的代码块里有以「## 读后感」或「[^note-」开头的行，服务器不收")
        }
        if !left.isEmpty { throw CloudFormError("先去掉划线和批注再推荐") }
        if link(md) == nil { throw CloudFormError("这篇没有原链接，不能推荐") }
        if md.utf8.count > maxMarkdown { throw CloudFormError("正文最多 2 MB，这篇太长了") }
        return Prepared(markdown: md, imageNames: imageNames(md))
    }

    /// 正文引用的 attachments/<16 位十六进制>.<jpg|png|gif|webp>，按出现的先后，不重复（扫全文，代码块也算，同服务端）
    static func imageNames(_ md: String) -> [String] {
        var seen = Set<String>(), out: [String] = []
        let ns = md as NSString
        for m in imageRefRe.matches(in: md, range: whole(md)) {
            let name = ns.substring(with: m.range(at: 1))
            if seen.insert(name).inserted { out.append(name) }
        }
        return out
    }

    // MARK: 图片

    /// 同服务端 filetypes.magic_ok：文件头跟扩展名对得上
    static func magicOK(_ name: String, _ d: Data) -> Bool {
        let b = [UInt8](d.prefix(12))
        func starts(_ p: [UInt8]) -> Bool { b.count >= p.count && Array(b[0..<p.count]) == p }
        switch (name as NSString).pathExtension.lowercased() {
        case "png": return starts([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A])
        case "jpg", "jpeg": return starts([0xFF, 0xD8, 0xFF])
        case "gif": return starts(Array("GIF87a".utf8)) || starts(Array("GIF89a".utf8))
        case "webp": return b.count >= 12 && Array(b[0..<4]) == Array("RIFF".utf8) && Array(b[8..<12]) == Array("WEBP".utf8)
        default: return false
        }
    }

    static func contentType(_ name: String) -> String {
        switch (name as NSString).pathExtension.lowercased() {
        case "png": return "image/png"
        case "gif": return "image/gif"
        case "webp": return "image/webp"
        default: return "image/jpeg"
        }
    }

    static func sha256(_ d: Data) -> String { SHA256.hash(data: d).map { String(format: "%02x", $0) }.joined() }

    struct Image: Equatable {
        var name: String
        var sha256: String
        var size: Int
    }

    struct Picked {
        var images: [Image] = []
        var data: [String: Data] = [:]
        /// 超过单张、总大小上限没带上的
        var tooBig = 0
        /// 超过张数上限没带上的
        var tooMany = 0
        /// 本机没有、读不出来或文件头跟扩展名对不上的
        var missing = 0

        /// 「2 张图太大没带上」这类提示；都带上了是 nil
        var leftOut: String? {
            let parts = [tooBig > 0 ? "\(tooBig) 张图太大没带上" : nil, tooMany > 0 ? "\(tooMany) 张图超出 \(maxImages) 张的上限，没带上" : nil,
                         missing > 0 ? "\(missing) 张图本机没有，没带上" : nil].compactMap { $0 }
            return parts.isEmpty ? nil : parts.joined(separator: "，")
        }
    }

    /// 按正文里出现的先后挑图：一张超过上限就跳过它，接着看后面的（后面小的还能带上）。
    /// 上限：最多 maxImages 张，每张 maxImage，一篇共 maxTotal。没带上的图正文引用照留
    static func pick(_ names: [String], load: (String) async -> Data?) async -> Picked {
        var p = Picked()
        var total = 0
        for name in names {
            if p.images.count >= maxImages { p.tooMany += 1; continue }       // 张数满了：后面的不再读
            guard imageNameRe.firstMatch(in: name, range: whole(name)) != nil, let d = await load(name), !d.isEmpty, magicOK(name, d) else {
                p.missing += 1; continue
            }
            if d.count > maxImage || total + d.count > maxTotal { p.tooBig += 1; continue }
            total += d.count
            p.images.append(Image(name: name, sha256: sha256(d), size: d.count))
            p.data[name] = d
        }
        return p
    }
}
