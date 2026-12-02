import Foundation

enum AppMode: String, CaseIterable, Identifiable {
    case read
    case workbench

    var id: String { rawValue }

    var title: String {
        switch self {
        case .read: return "阅读"
        case .workbench: return "工作台"
        }
    }
}

enum SourceKind: String, CaseIterable, Identifiable {
    case series
    case track
    case summit

    var id: String { rawValue }

    var title: String {
        switch self {
        case .series: return "播客"
        case .track: return "信息"
        case .summit: return "会议"
        }
    }

    var symbol: String {
        switch self {
        case .series: return "dot.radiowaves.left.and.right"
        case .track: return "dot.radiowaves.up.forward"
        case .summit: return "calendar"
        }
    }

    func matches(kind: String) -> Bool {
        switch self {
        case .series: return kind == "series" || kind == "other"
        case .track: return kind == "track"
        case .summit: return kind == "summit"
        }
    }
}

/// 书架 6 项（支持手动拖拽排序，持久化至 sidebar.shelfOrder）。
/// 「洞察分析」存储值保持 reports 不改（验收标准问题 4）。
enum ShelfItem: String, CaseIterable, Identifiable {
    case series
    case track
    case summit
    case clips
    case papers
    case reports

    var id: String { rawValue }

    var title: String {
        switch self {
        case .series: return "播客"
        case .track: return "信息"
        case .summit: return "会议"
        case .clips: return "剪藏"
        case .papers: return "论文"
        case .reports: return "洞察分析"
        }
    }

    var symbol: String {
        switch self {
        case .series: return "dot.radiowaves.left.and.right"
        case .track: return "dot.radiowaves.up.forward"
        case .summit: return "calendar"
        case .clips: return "bookmark"
        case .papers: return "doc.text"
        case .reports: return "doc.richtext"
        }
    }
}

/// 侧栏纯逻辑：书架顺序、固定迁移、「常看（自动）」30 天排序、首字母色块计算。
/// 不依赖 SwiftUI / AppKit，供单元测试直接编译验证。
enum SidebarLogic {
    static let defaultShelfOrder: [ShelfItem] = [.series, .track, .summit, .clips, .papers, .reports]
    static let frequentWindowSeconds: Double = 30 * 24 * 3600

    static func decodeShelfOrder(_ json: String?) -> [ShelfItem] {
        guard let json, let data = json.data(using: .utf8),
              let raw = try? JSONDecoder().decode([String].self, from: data) else {
            return defaultShelfOrder
        }
        var seen = Set<ShelfItem>()
        var result: [ShelfItem] = []
        for key in raw {
            if let item = ShelfItem(rawValue: key), seen.insert(item).inserted {
                result.append(item)
            }
        }
        for item in defaultShelfOrder where seen.insert(item).inserted {
            result.append(item)
        }
        return result
    }

    static func encodeShelfOrder(_ items: [ShelfItem]) -> String {
        encodeStringList(items.map(\.rawValue))
    }

    static func decodeStringList(_ json: String?) -> [String] {
        guard let json, let data = json.data(using: .utf8),
              let list = try? JSONDecoder().decode([String].self, from: data) else {
            return []
        }
        var seen = Set<String>()
        return list.filter { !$0.isEmpty && seen.insert($0).inserted }
    }

    static func encodeStringList(_ list: [String]) -> String {
        guard let data = try? JSONEncoder().encode(list),
              let str = String(data: data, encoding: .utf8) else {
            return "[]"
        }
        return str
    }

    static func decodeSourceStats(_ json: String?) -> [String: [Double]] {
        guard let json, let data = json.data(using: .utf8),
              let dict = try? JSONDecoder().decode([String: [Double]].self, from: data) else {
            return [:]
        }
        return dict
    }

    static func encodeSourceStats(_ stats: [String: [Double]]) -> String {
        guard let data = try? JSONEncoder().encode(stats),
              let str = String(data: data, encoding: .utf8) else {
            return "{}"
        }
        return str
    }

    /// 记录一次来源打开，同时清理超过 30 天的旧时间戳。
    static func recordOpen(rel: String, stats: [String: [Double]], now: Double) -> [String: [Double]] {
        guard !rel.isEmpty else { return stats }
        let cutoff = now - frequentWindowSeconds
        var next: [String: [Double]] = [:]
        for (k, times) in stats {
            let kept = times.filter { $0 >= cutoff }
            if !kept.isEmpty { next[k] = kept }
        }
        next[rel, default: []].append(now)
        return next
    }

    /// 「常看（自动）」排序（验收标准问题 7）：
    /// - 只计最近 30 天内的打开次数；
    /// - 按打开次数从高到低排，次数相同时最近打开的在前，再相同按 rel 字典序；
    /// - 排除已固定来源与不在 availableRels 里的来源；
    /// - 最多返回 limit（默认 5）个。
    static func frequentSources(
        stats: [String: [Double]],
        fixedRels: Set<String>,
        availableRels: Set<String>,
        now: Double,
        limit: Int = 5
    ) -> [String] {
        guard limit > 0 else { return [] }
        let cutoff = now - frequentWindowSeconds
        var scored: [(rel: String, count: Int, latest: Double)] = []
        for (rel, times) in stats {
            guard !fixedRels.contains(rel), availableRels.contains(rel) else { continue }
            let recent = times.filter { $0 >= cutoff && $0 <= now }
            guard let latest = recent.max(), !recent.isEmpty else { continue }
            scored.append((rel, recent.count, latest))
        }
        scored.sort { a, b in
            if a.count != b.count { return a.count > b.count }
            if a.latest != b.latest { return a.latest > b.latest }
            return a.rel < b.rel
        }
        return Array(scored.prefix(limit).map(\.rel))
    }

    /// 来源首字母缩略（中文字取首字，英文取前两个词首字母或前两字母）。
    static func sourceAbbr(_ name: String) -> String {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let first = trimmed.first else { return "?" }
        if first.unicodeScalars.first.map({ $0.value > 127 }) == true {
            return String(first)
        }
        let words = trimmed.split { !$0.isLetter && !$0.isNumber }
        if words.count >= 2, let a = words[0].first, let b = words[1].first {
            return String([a, b]).uppercased()
        }
        return String(trimmed.prefix(2)).uppercased()
    }

    /// 稳定哈希决定色板索引（跨启动一致）。
    static func sourceColorIndex(_ key: String, count: Int) -> Int {
        guard count > 0 else { return 0 }
        var hash: UInt64 = 14695981039346656037
        for byte in key.utf8 {
            hash ^= UInt64(byte)
            hash &*= 1099511628211
        }
        return Int(hash % UInt64(count))
    }
}

/// 底部状态胶囊的纯摘要推导（供 StatusDockView 与 Swift 单元测试共用）。
struct StatusDockSummary: Equatable {
    enum Tone: String, Equatable {
        case ok, warn, error
    }

    let tone: Tone
    let title: String
    let subtitle: String
    let isErrorSubtitle: Bool
    let serverBadge: String
    let phoneDetail: String
    let githubDetail: String
    let githubSyncing: Bool
    let githubPausing: Bool

    static func build(
        state: SparkServer.State,
        activity: SparkServer.Activity,
        transcribeCount: Int,
        port: Int
    ) -> StatusDockSummary {
        let syncs = activity.syncs ?? []
        let githubLine = syncs.first { $0.hasPrefix("推到 GitHub") || $0 == "正在暂停" }
        let githubPausing = githubLine == "正在暂停"
        let githubSyncing = githubLine != nil
        let githubDetail: String = {
            if githubPausing { return "正在暂停 GitHub 同步" }
            if let line = githubLine { return "正在" + line }
            return "所有修改已同步"
        }()

        let phoneDetail: String
        let phoneShort: String?
        let phoneFailed: Bool
        if let p = activity.phone {
            let dev = p.device.isEmpty ? "iPhone" : p.device
            if p.checking {
                phoneDetail = "正在看 \(dev)…"
                phoneShort = "正在看 \(dev)…"
                phoneFailed = false
            } else if !p.ok {
                let err = p.error.trimmingCharacters(in: .whitespacesAndNewlines)
                phoneDetail = err.isEmpty ? "\(dev) 读取失败" : "\(dev) 读取失败：\(err)"
                phoneShort = "\(dev) 读取失败"
                phoneFailed = true
            } else {
                let when = p.at > 0 ? Date(timeIntervalSince1970: p.at).formatted(date: .omitted, time: .shortened) : ""
                let suffix = p.saved > 0 ? " · 带回 \(p.saved) 篇" : p.tasks > 0 ? " · 收到 \(p.tasks) 个任务" : ""
                phoneDetail = when.isEmpty ? "\(dev) 已连接\(suffix)" : "\(when) 看过\(suffix)"
                phoneShort = when.isEmpty ? dev : "\(dev) \(when)"
                phoneFailed = false
            }
        } else {
            phoneDetail = "未连接手机（点击查看设置）"
            phoneShort = nil
            phoneFailed = false
        }

        switch state {
        case .failed:
            return StatusDockSummary(
                tone: .error,
                title: "本机服务未启动",
                subtitle: "点击查看原因或重新启动",
                isErrorSubtitle: true,
                serverBadge: "未启动",
                phoneDetail: phoneDetail,
                githubDetail: githubDetail,
                githubSyncing: false,
                githubPausing: false
            )
        case .starting:
            return StatusDockSummary(
                tone: .warn,
                title: "正在启动本机服务…",
                subtitle: "127.0.0.1:\(port)",
                isErrorSubtitle: false,
                serverBadge: "启动中",
                phoneDetail: phoneDetail,
                githubDetail: githubDetail,
                githubSyncing: false,
                githubPausing: false
            )
        case .running:
            let subtitle: String
            let isErr: Bool
            if githubSyncing {
                subtitle = githubDetail
                isErr = false
            } else if phoneFailed {
                subtitle = phoneDetail
                isErr = true
            } else {
                var parts: [String] = []
                if let ps = phoneShort { parts.append(ps) }
                if activity.jobs > 0 { parts.append("\(activity.jobs) 个任务在跑") }
                if transcribeCount > 0 { parts.append("\(transcribeCount) 条等转写") }
                subtitle = parts.isEmpty ? "空闲 · 127.0.0.1:\(port)" : parts.joined(separator: " · ")
                isErr = false
            }
            let tone: Tone = phoneFailed ? .error : (githubSyncing || activity.jobs > 0 ? .warn : .ok)
            return StatusDockSummary(
                tone: tone,
                title: "本机服务运行中",
                subtitle: subtitle,
                isErrorSubtitle: isErr,
                serverBadge: "运行中",
                phoneDetail: phoneDetail,
                githubDetail: githubDetail,
                githubSyncing: githubSyncing,
                githubPausing: githubPausing
            )
        }
    }
}
