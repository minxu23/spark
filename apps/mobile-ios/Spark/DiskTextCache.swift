import Foundation

/// diskText 的缓存：以路径为键，修改时间和长度都对得上才用（外部改了文件就重读），最多 64 条，满了清掉最早的
struct DiskTextCache {
    static let limit = 64
    struct Stamp: Equatable { var modified: Date?; var size: Int }
    private var items: [String: (stamp: Stamp, text: String?)] = [:]
    private var order: [String] = []

    /// 文件内容按 UTF-8 读；不是 UTF-8 返回 nil，不替换成 U+FFFD。读不到文件（data 为 nil）也是 nil
    static func decode(_ data: Data?) -> String? {
        data.flatMap { String(data: $0, encoding: .utf8) }
    }

    /// stamp 为 nil（文件不在了）：不缓存，直接读
    mutating func text(_ path: String, stamp: Stamp?, load: () -> String?) -> String? {
        guard let stamp else { drop(path); return load() }
        if let hit = items[path], hit.stamp == stamp { return hit.text }
        let text = load()
        if items[path] == nil {
            if order.count >= Self.limit, let oldest = order.first { items[oldest] = nil; order.removeFirst() }
            order.append(path)
        }
        items[path] = (stamp, text)
        return text
    }

    mutating func drop(_ path: String) {
        guard items.removeValue(forKey: path) != nil else { return }
        order.removeAll { $0 == path }
    }

    mutating func clear() { items = [:]; order = [] }
}
