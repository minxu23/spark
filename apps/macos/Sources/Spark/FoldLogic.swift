import Foundation

/// 列表里一行带的折叠信息：/read/api/items 每行可能有 fold: {id, name}
struct FoldRef: Codable, Hashable {
    let id: String
    let name: String
}

/// 同一个 fold.id 的几篇收成的一组
struct FoldGroup: Identifiable, Hashable {
    let id: String
    let name: String
    /// 组里的文章，保持列表原来的顺序
    let items: [Item]
    /// 组里最新的一篇
    let latest: Item

    var count: Int { items.count }
    var unread: Int { items.filter { !$0.read }.count }
    /// 列表行的标识，选中状态用；不会和文章路径重名
    var rowID: String { FoldLogic.rowPrefix + id }
    /// 「最新：<标题>」
    var latestLine: String { "最新：" + latest.title }
    /// 「N 篇未读 · MM-DD 至 MM-DD」；全读完写「已读完」
    var statusLine: String { FoldLogic.statusLine(unread: unread, dates: items.map(\.date)) }
}

/// 列表里的一行：一篇，或者一组
enum ListEntry: Identifiable, Hashable {
    case item(Item)
    case fold(FoldGroup)

    var id: String {
        switch self {
        case .item(let item): return item.id
        case .fold(let group): return group.rowID
        }
    }
}

/// 折叠行的纯逻辑：收成一组、日期跨度、未读数、链接。不依赖 SwiftUI
enum FoldLogic {
    static let rowPrefix = "fold:"

    /// 把 fold.id 相同的几行收成一行，放在组里最新那篇的位置。
    /// 最新：日期（YYYY-MM-DD）最大的；日期一样取列表里靠前的。fold 的 id 为空的当普通文章。
    /// 只有一篇的组也收成一行（组名比文章标题更能说明来历）
    static func group(_ items: [Item]) -> [ListEntry] {
        var members: [String: [Item]] = [:]
        for item in items {
            if let id = item.fold?.id, !id.isEmpty { members[id, default: []].append(item) }
        }
        var out: [ListEntry] = []
        var placed = Set<String>()
        for item in items {
            guard let fold = item.fold, !fold.id.isEmpty else { out.append(.item(item)); continue }
            let list = members[fold.id] ?? [item]
            let latest = list.reduce(list[0]) { best, next in next.date > best.date ? next : best }
            // 最新那篇出现的位置才放组；别的成员跳过
            guard item.id == latest.id, placed.insert(fold.id).inserted else { continue }
            let name = list.compactMap { $0.fold?.name }.first { !$0.isEmpty } ?? fold.name
            out.append(.fold(FoldGroup(id: fold.id, name: name, items: list, latest: latest)))
        }
        return out
    }

    /// YYYY-MM-DD → MM-DD；格式不对返回 nil
    static func shortDate(_ date: String) -> String? {
        let parts = date.prefix(10).split(separator: "-", omittingEmptySubsequences: false)
        guard date.count >= 10, parts.count == 3, parts[0].count == 4, parts[1].count == 2, parts[2].count == 2,
              parts.allSatisfy({ $0.allSatisfy(\.isASCII) && $0.allSatisfy(\.isNumber) }) else { return nil }
        return "\(parts[1])-\(parts[2])"
    }

    /// 日期跨度「MM-DD 至 MM-DD」；同一天只写一个；没有能认的日期返回 nil
    static func dateSpan(_ dates: [String]) -> String? {
        let valid = dates.filter { shortDate($0) != nil }.map { String($0.prefix(10)) }.sorted()
        guard let first = valid.first, let last = valid.last, let a = shortDate(first), let b = shortDate(last) else { return nil }
        return a == b ? a : "\(a) 至 \(b)"
    }

    static func statusLine(unread: Int, dates: [String]) -> String {
        let head = unread > 0 ? "\(unread) 篇未读" : "已读完"
        guard let span = dateSpan(dates) else { return head }
        return head + " · " + span
    }

    /// 点折叠行：阅读栏打开的页面（相对服务地址，不带开头的 /）
    static func foldPath(_ id: String) -> String {
        "read/fold/" + (id.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed.subtracting(CharacterSet(charactersIn: "/"))) ?? id)
    }

    /// 阅读页里的「回到〈组名〉」链接 /read/fold/<id>（可带查询串）→ id；别的链接返回 nil
    static func foldID(inLink link: String) -> String? {
        let prefix = "/read/fold/"
        guard link.hasPrefix(prefix) else { return nil }
        let bare = link.dropFirst(prefix.count).prefix { $0 != "?" && $0 != "#" }
        guard !bare.isEmpty, !bare.contains("/") else { return nil }
        return String(bare).removingPercentEncoding ?? String(bare)
    }

    /// 链接里的查询串（含开头 ?），没有返回空串；# 片段不要
    static func query(ofLink link: String) -> String {
        guard let q = link.firstIndex(of: "?") else { return "" }
        let rest = link[q...].prefix { $0 != "#" }
        return rest.count > 1 ? String(rest) : ""
    }
}

/// 智能体浮层的纯逻辑：名字、页面发来的消息
enum AgentLogic {
    static let defaultName = "Spark"
    static let maxNameLength = 12

    /// 服务给的名字 → 按钮上的字；空的用默认，太长截断
    static func displayName(_ raw: String?) -> String {
        let name = (raw ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return name.isEmpty ? defaultName : String(name.prefix(maxNameLength))
    }

    enum Message: Equatable {
        case name(String)
        case rules
        case tags
        case sources       // 换了来源图标、显示名，或改了备注、文件头、文字：重取来源和列表
        case open(String)
        case close
        case settings      // 没配模型：点了「打开系统设置」，到 AI 默认值那一节
    }

    /// 页面用 postMessage 发来的字典 → 消息；认不得的返回 nil
    static func parse(_ body: Any) -> Message? {
        guard let dict = body as? [String: Any], let type = dict["type"] as? String else { return nil }
        switch type {
        case "name": return .name(displayName(dict["name"] as? String))
        case "rules": return .rules
        case "tags": return .tags
        case "sources": return .sources
        case "close": return .close
        case "settings": return .settings
        case "open":
            guard let url = dict["url"] as? String, let path = readerPath(url) else { return nil }
            return .open(path)
        default: return nil
        }
    }

    /// 只收本站 /read/… 的路径（可带查询串）；带协议、域名、.. 的都不收
    static func readerPath(_ url: String) -> String? {
        let u = url.trimmingCharacters(in: .whitespacesAndNewlines)
        guard u.hasPrefix("/read/"), !u.hasPrefix("//"), !u.contains("\\"),
              !u.prefix(while: { $0 != "?" && $0 != "#" }).split(separator: "/").contains("..") else { return nil }
        return u
    }
}
