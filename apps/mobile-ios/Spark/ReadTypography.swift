import Foundation

/// 阅读页排版里不依赖 UIKit 的几条规则：正文是不是英文、英文行距收紧多少、标题大小的倍数。
/// 单独成文件，tests/test_mobile_typography.py 用 swiftc 把它单独编出来核对。
/// 判英文的阈值跟电脑阅读页 apps/reader/server.py 的 body_language 一样：
/// 拉丁字母至少 200 个，汉字占（汉字 + 拉丁字母）不到 10%。
enum TextLanguage {
    static let minLatin = 200
    static let maxCJKShare = 0.10
    /// 一段话「主要是拉丁字母」（两端对齐时才开断词连字符）：汉字不到 10%，拉丁字母至少 10 个
    static let paragraphMinLatin = 10

    /// 汉字（基本区 + 扩展 A）和拉丁字母各有多少。不算：开头的 frontmatter、代码块、行内代码、网址
    static func counts(_ text: String) -> (cjk: Int, latin: Int) {
        var cjk = 0, latin = 0
        var inFront = false, inFence = false
        var first = true
        for sub in text.split(separator: "\n", omittingEmptySubsequences: false) {
            let line = sub.trimmingCharacters(in: .whitespaces)
            if first {
                first = false
                if line == "---" { inFront = true; continue }
            }
            if inFront {
                if line == "---" { inFront = false }
                continue
            }
            if line.hasPrefix("```") || line.hasPrefix("~~~") { inFence.toggle(); continue }
            if inFence { continue }
            scan(Array(sub.unicodeScalars), &cjk, &latin)
        }
        return (cjk, latin)
    }

    private static func scan(_ s: [Unicode.Scalar], _ cjk: inout Int, _ latin: inout Int) {
        var i = 0, code = false
        while i < s.count {
            let c = s[i]
            if c == "`" { code.toggle(); i += 1; continue }
            if code { i += 1; continue }
            if (c == "h" || c == "w"), isURLStart(s, i) {
                while i < s.count, !s[i].properties.isWhitespace { i += 1 }
                continue
            }
            switch c.value {
            case 0x41...0x5A, 0x61...0x7A: latin += 1
            case 0x3400...0x4DBF, 0x4E00...0x9FFF: cjk += 1
            default: break
            }
            i += 1
        }
    }

    private static func isURLStart(_ s: [Unicode.Scalar], _ i: Int) -> Bool {
        for p in ["https://", "http://", "www."] {
            let u = Array(p.unicodeScalars)
            if i + u.count <= s.count, Array(s[i..<(i + u.count)]) == u { return true }
        }
        return false
    }

    /// 一篇（或一个页签里显示的）正文主要是不是英文。中英对照稿有中文译文，汉字够多，按中文算
    static func isLatinBody(_ text: String) -> Bool {
        let c = counts(text)
        if c.latin < minLatin || Double(c.cjk) >= maxCJKShare * Double(c.cjk + c.latin) { return false }
        return true
    }

    /// 一段话主要是不是拉丁字母
    static func isMainlyLatin(_ text: String) -> Bool {
        let c = counts(text)
        return c.latin >= paragraphMinLatin && Double(c.cjk) < maxCJKShare * Double(c.cjk + c.latin)
    }
}

enum TypeRule {
    /// 英文正文的行高是设置给的行高的这么多倍（电脑上 1.75 → 1.5）
    static let latinLineRatio = 0.86

    /// 英文正文的行距：整行高度（字体行高 + 行距）收到 0.86 倍，返回对应的行距（不小于 0）
    static func latinLineSpacing(fontLineHeight: Double, lineSpacing: Double) -> Double {
        max(0, latinLineRatio * (fontLineHeight + lineSpacing) - fontLineHeight)
    }

}

/// 标题相对正文字号的倍数
struct HeadingScales: Equatable {
    var title: Double      // 篇名
    var section: Double    // # 和 ##
    var sub: Double        // ###
    var minor: Double      // #### 到 ######：跟正文一样大，靠字重和颜色区分

    /// 各级标题的倍数（level 1…6）
    func scale(level: Int) -> Double { level <= 2 ? section : (level == 3 ? sub : minor) }

    static let small = HeadingScales(title: 1.42, section: 1.22, sub: 1.06, minor: 1.0)
    static let standard = HeadingScales(title: 1.6, section: 1.35, sub: 1.15, minor: 1.0)
    static let large = HeadingScales(title: 1.85, section: 1.52, sub: 1.26, minor: 1.0)
}
