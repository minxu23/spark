import Foundation

/// ⌘K 跳到哪里
enum PaletteTarget: Hashable {
    /// 一个来源（rel）
    case source(String)
    /// 阅读侧栏的固定入口和书架：Place.key（latest / later / starred / clips / papers / reports / dir:series …）
    case place(String)
    /// 工作台工具：Tool.rawValue
    case tool(String)
    /// 一篇文章：阅读页路径（read/api/search 的 id）
    case article(String)
}

struct PaletteEntry: Identifiable, Hashable {
    let title: String
    let subtitle: String
    let symbol: String
    let target: PaletteTarget
    /// 来源才有：给封面用
    var rel: String = ""
    var hasCover = false
    var iconV: Int64? = nil

    var id: String {
        switch target {
        case .source(let r): return "s:" + r
        case .place(let k): return "p:" + k
        case .tool(let t): return "t:" + t
        case .article(let a): return "a:" + a
        }
    }
}

struct PaletteSection: Identifiable, Hashable {
    let title: String
    let entries: [PaletteEntry]
    var id: String { title }
}

/// ⌘K 的纯逻辑：空输入时的四组、按名称搜、上下移动高亮。不依赖 SwiftUI，供单元测试直接编译。
enum PaletteLogic {
    static let recentLimit = 5
    static let sourceLimit = 12
    static let articleLimit = 8

    /// 最近访问：每个来源最后一次打开的时刻，从新到旧，只要还在的，最多 5 个
    static func recentRels(stats: [String: [Double]], available: Set<String>, limit: Int = recentLimit) -> [String] {
        stats.compactMap { rel, times -> (String, Double)? in
            guard available.contains(rel), let last = times.max() else { return nil }
            return (rel, last)
        }
        .sorted { $0.1 != $1.1 ? $0.1 > $1.1 : $0.0 < $1.0 }
        .prefix(limit)
        .map(\.0)
    }

    static func kindTitle(_ kind: String) -> String {
        switch kind {
        case "track": return "信息"
        case "summit": return "会议"
        default: return "播客"
        }
    }

    static func sourceEntry(_ s: SourceInfo) -> PaletteEntry {
        let sub = s.unread > 0 ? "\(kindTitle(s.kind)) · \(s.unread) 篇未读" : kindTitle(s.kind)
        return PaletteEntry(title: s.name, subtitle: sub, symbol: "", target: .source(s.rel), rel: s.rel, hasCover: s.hasCover, iconV: s.iconV)
    }

    /// 匹配打分：完全相同 0，开头相同 1，词开头 2，包含 3，不匹配 nil
    static func score(_ name: String, _ query: String) -> Int? {
        let q = fold(query.trimmingCharacters(in: .whitespacesAndNewlines))
        guard !q.isEmpty else { return nil }
        let n = fold(name)
        if n == q { return 0 }
        if n.hasPrefix(q) { return 1 }
        let words = n.split { !$0.isLetter && !$0.isNumber }
        if words.contains(where: { $0.hasPrefix(q) }) { return 2 }
        if n.contains(q) { return 3 }
        return nil
    }

    private static func fold(_ s: String) -> String {
        s.folding(options: [.caseInsensitive, .widthInsensitive, .diacriticInsensitive], locale: nil)
    }

    /// 空输入时：最近访问、固定、常看、书架（入口）
    static func emptySections(
        sources: [SourceInfo],
        stats: [String: [Double]],
        fixed: [String],
        frequent: [String],
        shelf: [PaletteEntry]
    ) -> [PaletteSection] {
        let byRel = Dictionary(sources.map { ($0.rel, $0) }, uniquingKeysWith: { a, _ in a })
        let recent = recentRels(stats: stats, available: Set(byRel.keys))
        var out: [PaletteSection] = []
        let groups: [(String, [String])] = [("最近访问", recent), ("固定", fixed), ("常看", frequent)]
        for (title, rels) in groups {
            let entries = rels.compactMap { byRel[$0] }.map(sourceEntry)
            if !entries.isEmpty { out.append(PaletteSection(title: title, entries: entries)) }
        }
        if !shelf.isEmpty { out.append(PaletteSection(title: "书架", entries: shelf)) }
        return out
    }

    /// 有输入时：来源、入口（书架和固定入口）、工作台、文章。文章由调用方异步查好传进来
    static func searchSections(
        query: String,
        sources: [SourceInfo],
        places: [PaletteEntry],
        tools: [PaletteEntry],
        articles: [PaletteEntry]
    ) -> [PaletteSection] {
        let hits = sources.compactMap { s in score(s.name, query).map { (s, $0) } }
            .sorted { a, b in
                if a.1 != b.1 { return a.1 < b.1 }
                if a.0.latest != b.0.latest { return a.0.latest > b.0.latest }
                return a.0.name.localizedStandardCompare(b.0.name) == .orderedAscending
            }
            .prefix(sourceLimit)
            .map { sourceEntry($0.0) }
        func ranked(_ list: [PaletteEntry]) -> [PaletteEntry] {
            list.compactMap { e in score(e.title, query).map { (e, $0) } }
                .sorted { $0.1 < $1.1 }
                .map(\.0)
        }
        var out: [PaletteSection] = []
        if !hits.isEmpty { out.append(PaletteSection(title: "播客 / 信息 / 会议", entries: Array(hits))) }
        let p = ranked(places)
        if !p.isEmpty { out.append(PaletteSection(title: "书架", entries: p)) }
        let t = ranked(tools)
        if !t.isEmpty { out.append(PaletteSection(title: "工作台", entries: t)) }
        if !articles.isEmpty { out.append(PaletteSection(title: "文章", entries: Array(articles.prefix(articleLimit)))) }
        return out
    }

    /// 全部条目按显示顺序摊平（键盘上下移动用）
    static func flatten(_ sections: [PaletteSection]) -> [PaletteEntry] {
        sections.flatMap(\.entries)
    }

    /// ↑ ↓ 移动高亮：到头不循环，停在两端。没有条目时返回 nil
    static func move(_ index: Int?, by step: Int, count: Int) -> Int? {
        guard count > 0 else { return nil }
        guard let index else { return step > 0 ? 0 : count - 1 }
        return min(max(index + step, 0), count - 1)
    }
}
