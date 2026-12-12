import SwiftUI

/// 云端公共文章里的笔记记号：私有区字符 U+F8F0–U+F8F6，由 CloudNoteMarkup 插进源文本，Markdown.inline 换成样式。
/// 只依赖 SwiftUI，tests/test_mark_run.py 把 Markdown.inline 摘出来单独编译时要带上它。

/// 一段字的标记：自己的划线、自己的批注、N 人划过
enum CloudMark: Hashable {
    case highlight, note, people(Int)

    var color: Color {
        switch self {
        case .highlight: Color.yellow.opacity(0.35)
        case .note: Color.blue.opacity(0.22)
        case .people: Color.orange.opacity(0.16)
        }
    }
}

/// AttributedString 里记标记种类的属性（Text 不认它，MarkableText 按它画底色、认点按）
enum CloudMarkAttr: AttributedStringKey {
    typealias Value = CloudMark
    static let name = "spark.cloudMark"
}

enum CloudNoteSentinel {
    // 私有区 U+F8F0…U+F8F6。U+E000…U+E003 已被 InlineSource 用掉，这里避开
    static let hlOpen: Unicode.Scalar = "\u{F8F0}"
    static let hlClose: Unicode.Scalar = "\u{F8F1}"
    static let noteOpen: Unicode.Scalar = "\u{F8F2}"
    static let noteClose: Unicode.Scalar = "\u{F8F3}"
    static let peopleOpen: Unicode.Scalar = "\u{F8F4}"      // 后面跟人数的十进制数字，再跟 peopleHead
    static let peopleHead: Unicode.Scalar = "\u{F8F5}"
    static let peopleClose: Unicode.Scalar = "\u{F8F6}"

    static func isSentinel(_ c: Unicode.Scalar) -> Bool { (0xF8F0...0xF8F6).contains(c.value) }

    static func has(_ s: String) -> Bool { s.unicodeScalars.contains(where: isSentinel) }

    /// 去掉所有记号（含人数）。没有记号时原样返回
    static func strip(_ s: String) -> String {
        guard has(s) else { return s }
        var out = String.UnicodeScalarView()
        var inHead = false
        for c in s.unicodeScalars {
            if inHead { if c == peopleHead { inHead = false }; continue }
            if c == peopleOpen { inHead = true; continue }
            if !isSentinel(c) { out.append(c) }
        }
        return String(out)
    }

    /// Markdown.inline 里调：把 markup 插的记号换成带样式的字，记号本身去掉。顺序：N 人划过在最外，我的划线、批注盖在上面
    static func apply(_ a: inout AttributedString) {
        let po = String(peopleOpen), ph = String(peopleHead), pc = String(peopleClose)
        while let open = a.range(of: po) {
            guard let head = a[open.upperBound...].range(of: ph) else { a.removeSubrange(open); continue }
            let n = Int(String(a[open.upperBound..<head.lowerBound].characters)) ?? 0
            if let close = a[head.upperBound...].range(of: pc) {
                paint(&a, head.upperBound..<close.lowerBound, .people(n))
                a.removeSubrange(close)
            }
            if let o = a.range(of: po), let h = a[o.upperBound...].range(of: ph) { a.removeSubrange(o.lowerBound..<h.upperBound) }
        }
        for (o, c, mark) in [(hlOpen, hlClose, CloudMark.highlight), (noteOpen, noteClose, CloudMark.note)] {
            while let open = a.range(of: String(o)) {
                if let close = a[open.upperBound...].range(of: String(c)) {
                    paint(&a, open.upperBound..<close.lowerBound, mark)
                    a.removeSubrange(close)
                }
                if let open = a.range(of: String(o)) { a.removeSubrange(open) }
            }
        }
        // 没配上对的记号（表格一行里跨了格子等）：去掉，不留在字里
        for s in [po, ph, pc, String(hlClose), String(noteClose)] { while let r = a.range(of: s) { a.removeSubrange(r) } }
    }

    private static func paint(_ a: inout AttributedString, _ r: Range<AttributedString.Index>, _ m: CloudMark) {
        a[r][CloudMarkAttr.self] = m
        a[r].backgroundColor = m.color
        if m == .note { a[r].underlineStyle = .single }
    }
}
