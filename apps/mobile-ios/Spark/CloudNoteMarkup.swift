import Foundation

/// 公共文章上的标记：把「我的划线、批注」和「N 人划过」画到正文里的纯逻辑。只依赖 Foundation 和 Shared/PublicSkeleton.swift，
/// 能用 swiftc 单独编译测试（tests/test_cloud_notes_ui_ios.py）。
///
/// 做法：笔记的位置是源文本（NFC）里的标量下标。在源文本里插入几个私有区字符当记号（不改别的字），再交给 Markdown 解析；
/// 排版时 Markdown.inline 把记号换成带样式的字（见 CloudNoteSentinel.swift 的 apply），记号本身不显示。
/// 一处标记按「行」切成几段，每段在同一行内成对出现，所以不会跨块、也不会拆坏加粗和列表。
/// 下标不可信又没有原文可搜的「N 人划过」不画（见 PublicNoteDoc.peopleRange）。
enum CloudNoteMarkup {
    enum Style: Equatable {
        case highlight, note, people(Int)
    }

    /// 一处要标的范围：source（NFC 源文本）里的标量下标
    struct Mark: Equatable {
        let range: Range<Int>
        let style: Style
    }

    private typealias S = CloudNoteSentinel

    private static func open(_ s: Style) -> [Unicode.Scalar] {
        switch s {
        case .highlight: return [S.hlOpen]
        case .note: return [S.noteOpen]
        case .people(let n): return [S.peopleOpen] + Array(String(max(0, n)).unicodeScalars) + [S.peopleHead]
        }
    }

    private static func close(_ s: Style) -> [Unicode.Scalar] {
        switch s {
        case .highlight: return [S.hlClose]
        case .note: return [S.noteClose]
        case .people: return [S.peopleClose]
        }
    }

    /// 一处标记在源文本里的范围，按行切成几段：相邻两个骨架字之间的源文本带换行就断开。
    /// 每一段从第一个字的起点到最后一个字的终点，所以记号永远贴着正文字，不落在行首的 # - > 这类记号前面
    static func segments(_ sk: PublicSkeleton, _ r: Range<Int>, source src: [Unicode.Scalar]) -> [Range<Int>] {
        func firstIndex(atOrAfter x: Int) -> Int {
            var lo = 0, hi = sk.sourceStart.count
            while lo < hi { let mid = (lo + hi) / 2; if sk.sourceStart[mid] >= x { hi = mid } else { lo = mid + 1 } }
            return lo
        }
        let lo = firstIndex(atOrAfter: r.lowerBound), hi = firstIndex(atOrAfter: r.upperBound)
        guard lo < hi, hi <= sk.sourceEnd.count else { return r.isEmpty ? [] : [r] }
        var out: [Range<Int>] = []
        var first = lo
        var i = lo
        while i < hi - 1 {
            let a = sk.sourceEnd[i], b = sk.sourceStart[i + 1]
            if a < b, b <= src.count, src[a..<b].contains(where: { $0 == "\n" || $0 == "\r" }) {
                out.append(sk.sourceStart[first]..<sk.sourceEnd[i])
                first = i + 1
            }
            i += 1
        }
        out.append(sk.sourceStart[first]..<sk.sourceEnd[hi - 1])
        return out
    }

    /// 在 sk.source 里插入记号，返回带记号的源文本。没有标记就原样返回 sk.source
    static func markup(_ sk: PublicSkeleton, marks: [Mark]) -> String {
        guard !marks.isEmpty else { return sk.source }
        let src = Array(sk.source.unicodeScalars)
        var ops: [(at: Int, order: Int, seq: Int, text: [Unicode.Scalar])] = []
        for m in marks {
            for seg in segments(sk, m.range, source: src) where seg.lowerBound >= 0 && seg.upperBound <= src.count && !seg.isEmpty {
                ops.append((seg.upperBound, 0, ops.count, close(m.style)))      // 同一位置：先收后开
                ops.append((seg.lowerBound, 1, ops.count, open(m.style)))
            }
        }
        ops.sort { ($0.at, $0.order, $0.seq) < ($1.at, $1.order, $1.seq) }
        var out = String.UnicodeScalarView()
        var at = 0
        for op in ops {
            if op.at > at { out.append(contentsOf: src[at..<op.at]); at = op.at }
            out.append(contentsOf: op.text)
        }
        out.append(contentsOf: src[at...])
        return String(out)
    }

    // MARK: 选中的字

    /// 选中的几项（每项：第几项、选中的范围，UTF-16）→ 要发给服务端的 quote 和 before。
    /// units 是这个文本框里每一项显示出来的字。quote：几项的选中部分用换行接起来（服务端按骨架找，空白和标点不算）；
    /// before：选中处前面的字转成骨架，最后 40 个。选不出字返回 nil
    static func selection(units: [String], pieces: [(unit: Int, range: NSRange)]) -> (quote: String, before: String)? {
        var parts: [String] = []
        var preceding = ""
        for (k, p) in pieces.enumerated() {
            guard units.indices.contains(p.unit) else { continue }
            let ns = units[p.unit] as NSString
            let r = NSIntersectionRange(p.range, NSRange(location: 0, length: ns.length))
            guard r.length > 0 else { continue }
            if k == 0 || parts.isEmpty {
                preceding = units[..<p.unit].joined(separator: "\n") + (p.unit > 0 ? "\n" : "") + ns.substring(to: r.location)
            }
            parts.append(ns.substring(with: r))
        }
        let quote = parts.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !quote.isEmpty else { return nil }
        return (quote, PublicNoteRules.before(preceding))
    }

    /// 能在本地骨架里唯一找到选中的字时，before 换成骨架里它前面真正的 40 个字（比显示出来的字准）；找不到就照原样，由服务端判
    static func exactBefore(_ sk: PublicSkeleton, quote: String, before: String) -> String {
        guard case .found(let s, _) = PublicSkeleton.locate(quote: quote, before: before, in: sk) else { return before }
        var v = String.UnicodeScalarView()
        v.append(contentsOf: sk.scalars[max(0, s - PublicNoteRules.beforeKeep)..<s])
        return String(v)
    }

    // MARK: 字数

    /// 批注、读后感的字数：转 NFC、去首尾空白后的字（标量）数，跟 CloudNoteRules.textProblem 同一个数法
    static func count(_ text: String) -> Int {
        text.precomposedStringWithCanonicalMapping.trimmingCharacters(in: .whitespacesAndNewlines).unicodeScalars.count
    }
}
