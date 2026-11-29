import Foundation

/// 复盘的时间范围和导语。跟电脑 core/review.py 的 zh_date / period_text / lead_* 逐字一致：
/// tests/test_review_lead.py 用 swiftc 单独编这个文件，同样的输入两边比。只依赖 Foundation，日期由调用的一方拆成年月日再传进来。
/// 导语在标题和元信息之后、正文之前，不经过模型；元信息列表在阅读页里默认折叠，这一段不在列表里，打开就看得到。
enum ReviewLead {
    typealias YMD = (y: Int, m: Int, d: Int)

    static func zhDate(_ t: YMD) -> String { "\(t.y)年\(t.m)月\(t.d)日" }

    /// 「2026年11月29日 08:30」：复盘和保存的讨论里「生成时间」的写法
    static func zhStamp(_ t: YMD, hour: Int, minute: Int) -> String {
        "\(zhDate(t)) \(hour < 10 ? "0" : "")\(hour):\(minute < 10 ? "0" : "")\(minute)"
    }

    /// 当前时刻的「生成时间」
    static func zhStamp(_ now: Date) -> String {
        let c = Calendar.current.dateComponents([.year, .month, .day, .hour, .minute], from: now)
        return zhStamp((c.year ?? 0, c.month ?? 0, c.day ?? 0), hour: c.hour ?? 0, minute: c.minute ?? 0)
    }

    /// yyyymmdd → 「2026年3月1日」；不是 8 位数字就返回空串
    static func zhCompact(_ s: String) -> String {
        guard s.range(of: #"^\d{8}$"#, options: .regularExpression) != nil,
              let y = Int(s.prefix(4)), let m = Int(s.dropFirst(4).prefix(2)), let d = Int(s.suffix(2)),
              (1...12).contains(m), (1...31).contains(d) else { return "" }
        return zhDate((y, m, d))
    }

    /// 「2026年11月22日到11月29日（近 7 天）」；跨年两头都写年
    static func period(lo: YMD, hi: YMD, days: Int) -> String {
        let end = lo.y == hi.y ? "\(hi.m)月\(hi.d)日" : zhDate(hi)
        return "\(zhDate(lo))到\(end)（近 \(days) 天）"
    }

    static func reading(period: String, readTotal: Int, unreadTotal: Int) -> String {
        "本复盘回顾 \(period)的阅读：共读 \(readTotal) 篇\(unreadTotal > 0 ? "，另有 \(unreadTotal) 篇新收录的内容未读" : "")。"
    }

    static func clips(period: String, count: Int) -> String {
        "本复盘回顾 \(period)收录的剪藏：共 \(count) 篇。"
    }

    static func tag(_ tag: String, count: Int, written: String, first: String = "", last: String = "") -> String {
        "本综述的主题是「\(tag)」，依据 \(count) 篇材料\(!first.isEmpty && !last.isEmpty ? "（发表于 \(first) 至 \(last)）" : "")，写于 \(written)。"
    }

    /// 「2026-06-05 到 2026-10-27」→「2026年6月5日 至 2026年10月27日」；不是这个样子的部分原样留着
    static func zhSpan(_ span: String) -> String {
        span.components(separatedBy: " 到 ").map { p in
            p.range(of: #"^\d{4}-\d{2}-\d{2}$"#, options: .regularExpression) != nil ? zhCompact(p.replacingOccurrences(of: "-", with: "")) : p
        }.joined(separator: " 至 ")
    }

    static func topic(_ topic: String, count: Int, span: String, written: String) -> String {
        "本复盘的主题是「\(topic)」，依据 \(count) 篇材料（时间跨度 \(zhSpan(span))），写于 \(written)。"
    }

    /// 观点检验。cutoff：「2026年5月30日」这样的写法（zhCompact）
    static func claims(_ topic: String, cutoff: String, old: Int, new: Int, claims: Int, written: String) -> String {
        "本检验取 \(cutoff)以前\(topic.isEmpty ? "的" : "关于「\(topic)」的") \(old) 篇内容，摘出 \(claims) 条判断，对照此后的 \(new) 篇逐条核对，写于 \(written)。"
    }

    static func picked(count: Int, written: String) -> String {
        "本复盘针对选定的 \(count) 篇内容，写于 \(written)。"
    }
}
