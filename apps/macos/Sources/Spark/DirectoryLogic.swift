import Foundation

/// /api/v1/sources 的一项（第 1 批、第 3a 批的字段）。
struct SourceInfo: Codable, Identifiable, Hashable {
    let rel: String
    let name: String
    let kind: String
    let count: Int
    let latest: Double
    let unread: Int
    let category: String
    let source_type: String
    let year: Int?
    /// 第 3a 批加的：本机服务有没有缓存好的封面。老服务没有这个字段，当成没有
    let cover: Bool?
    /// 有备注才有（服务 list_sources 的 note，规格 §3.3）；老服务没有这个字段，当成没有
    var note: Bool?
    /// 有自选图标才有（服务 icon_v，毫秒整数，每次换图标、撤销都变大）；封面地址带 &v=，缓存键含它
    var icon_v: Int64?

    var id: String { rel }
    var hasNote: Bool { note == true }
    var iconV: Int64? { icon_v }
    var hasCover: Bool { cover == true }
}

struct SourceList: Codable {
    let sources: [SourceInfo]
}

/// 目录页的排序（设计文档 4.3）
enum DirectorySort: String, CaseIterable, Identifiable {
    case latest, unread, count, name
    var id: String { rawValue }

    var title: String {
        switch self {
        case .latest: return "最近更新"
        case .unread: return "未读优先"
        case .count: return "篇数"
        case .name: return "名称"
        }
    }
}

/// 目录页的筛选条件。filter 为 nil 是「全部」。
struct DirectoryQuery: Equatable {
    var search = ""
    var sort = DirectorySort.latest
    var filter: String? = nil
    var unreadOnly = false
}

/// 一个年份分组（会议）
struct DirectoryYearGroup: Equatable {
    let year: Int?
    let sources: [SourceInfo]

    var title: String {
        guard let year else { return "年份不明 — \(sources.count) 场会议" }
        return "\(year) 年 — \(sources.count) 场会议"
    }
}

/// 目录页的纯逻辑：筛选项、搜索、排序、按年份分组。不依赖 SwiftUI，供单元测试直接编译。
enum DirectoryLogic {
    static let uncategorized = "未分类"

    /// SourceKind.rawValue（series / track / summit）对应哪些服务端 kind
    static func matches(_ source: SourceInfo, kind: String) -> Bool {
        switch kind {
        case "series": return source.kind == "series" || source.kind == "other"
        default: return source.kind == kind
        }
    }

    /// 一个来源的筛选键。播客按分类；信息按分类，没有分类时按来源类型；会议按年份。
    static func filterKey(_ source: SourceInfo, kind: String) -> String {
        switch kind {
        case "summit":
            return source.year.map(String.init) ?? uncategorized
        case "track":
            if !source.category.isEmpty { return source.category }
            if !source.source_type.isEmpty { return source.source_type }
            return uncategorized
        default:
            return source.category.isEmpty ? uncategorized : source.category
        }
    }

    /// 筛选条的选项：从数据里汇总，不自己发明。会议按年份从新到旧，其余按来源数从多到少、同数按名称。
    /// 「未分类」总在最后。返回 (键, 来源数)。
    static func filterOptions(_ sources: [SourceInfo], kind: String) -> [(String, Int)] {
        var counts: [String: Int] = [:]
        for s in sources where matches(s, kind: kind) {
            counts[filterKey(s, kind: kind), default: 0] += 1
        }
        let named = counts.filter { $0.key != uncategorized }
        let sorted: [(String, Int)]
        if kind == "summit" {
            sorted = named.sorted { $0.key > $1.key }.map { ($0.key, $0.value) }
        } else {
            sorted = named.sorted { a, b in
                a.value != b.value ? a.value > b.value
                    : a.key.localizedStandardCompare(b.key) == .orderedAscending
            }.map { ($0.key, $0.value) }
        }
        if let n = counts[uncategorized] { return sorted + [(uncategorized, n)] }
        return sorted
    }

    /// 按名称搜（不分大小写、不分全半角、去掉首尾空白）。空搜索词全部匹配。
    static func nameMatches(_ name: String, _ search: String) -> Bool {
        let q = fold(search.trimmingCharacters(in: .whitespacesAndNewlines))
        guard !q.isEmpty else { return true }
        return fold(name).contains(q)
    }

    private static func fold(_ s: String) -> String {
        s.folding(options: [.caseInsensitive, .widthInsensitive, .diacriticInsensitive], locale: nil)
    }

    static func sorted(_ sources: [SourceInfo], by sort: DirectorySort) -> [SourceInfo] {
        func byName(_ a: SourceInfo, _ b: SourceInfo) -> Bool {
            a.name.localizedStandardCompare(b.name) == .orderedAscending
        }
        switch sort {
        case .latest:
            return sources.sorted { $0.latest != $1.latest ? $0.latest > $1.latest : byName($0, $1) }
        case .unread:
            return sources.sorted { a, b in
                if a.unread != b.unread { return a.unread > b.unread }
                if a.latest != b.latest { return a.latest > b.latest }
                return byName(a, b)
            }
        case .count:
            return sources.sorted { $0.count != $1.count ? $0.count > $1.count : byName($0, $1) }
        case .name:
            return sources.sorted(by: byName)
        }
    }

    /// 目录页显示的来源：类别 → 筛选 → 仅看有未读 → 搜索 → 排序
    static func visible(_ sources: [SourceInfo], kind: String, query: DirectoryQuery) -> [SourceInfo] {
        let picked = sources.filter { s in
            matches(s, kind: kind)
                && (query.filter == nil || filterKey(s, kind: kind) == query.filter)
                && (!query.unreadOnly || s.unread > 0)
                && nameMatches(s.name, query.search)
        }
        return sorted(picked, by: query.sort)
    }

    /// 会议按年份分组，年份从新到旧，组内保持传进来的顺序；没有年份的放最后
    static func yearGroups(_ sources: [SourceInfo]) -> [DirectoryYearGroup] {
        var order: [Int?] = []
        var buckets: [Int?: [SourceInfo]] = [:]
        for s in sources {
            if buckets[s.year] == nil { order.append(s.year) }
            buckets[s.year, default: []].append(s)
        }
        let years = order.sorted { a, b in
            switch (a, b) {
            case let (x?, y?): return x > y
            case (_?, nil): return true
            default: return false
            }
        }
        return years.map { DirectoryYearGroup(year: $0, sources: buckets[$0] ?? []) }
    }

    /// 卡片下面那行：「12 篇未读」或「已读完」；会议写篇数
    static func subtitle(_ source: SourceInfo, kind: String) -> String {
        if kind == "summit" { return "\(source.count) 篇" }
        return source.unread > 0 ? "\(source.unread) 篇未读" : "已读完"
    }
}

/// 拼进网址查询串的值：只留 ASCII 字母、数字和 - . _ ~，其余（含 & + = # 空格和中文）都百分号编码。
/// .urlQueryAllowed 和 URLComponents.queryItems 都不编码 & 或 +，服务端会把「C++」读成「C  」、把「a&b」截成「a」
/// 封面的地址和缓存键。自选图标（iconV 不为空）换图后键和地址都变，旧图不残留
enum CoverKey {
    static func cacheKey(rel: String, iconV: Int64?) -> String {
        iconV.map { "\(rel)|v\($0)" } ?? rel
    }

    static func path(rel: String, iconV: Int64?) -> String {
        var q = [("rel", rel)]
        if let iconV { q.append(("v", String(iconV))) }
        return QueryText.path("api/v1/sources/cover", q)
    }
}

enum QueryText {
    private static let allowed = CharacterSet(charactersIn:
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")

    static func encode(_ value: String) -> String {
        value.addingPercentEncoding(withAllowedCharacters: allowed) ?? ""
    }

    /// path?k1=v1&k2=v2，值都按 encode 编码
    static func path(_ path: String, _ items: [(String, String)]) -> String {
        guard !items.isEmpty else { return path }
        return path + "?" + items.map { $0.0 + "=" + encode($0.1) }.joined(separator: "&")
    }
}
