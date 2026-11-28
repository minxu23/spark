import Foundation

/// 建书架（Library.build）从每个文件里读出来的东西，按文件的版本戳记着：文件没变就不再读、不再拆。
/// 只放在内存里，不落盘；Vault 持有，断开连接时清空。
/// 版本戳只当缓存键用：对不上就重读，不会因为它跳过任何写入或删除。
final class LibraryCache {
    /// 一个文件的版本戳（字符串，比较相等就行）
    typealias Stamp = String

    private var front: [String: (Stamp, [String: String])] = [:]
    private var heading: [String: (Stamp, String)] = [:]
    private var genTime: [String: (Stamp, String)] = [:]
    private var manifests: [String: (Stamp, [String: Any])] = [:]

    var count: Int { front.count + heading.count + genTime.count + manifests.count }

    func clear() {
        front = [:]; heading = [:]; genTime = [:]; manifests = [:]
    }

    /// 只留还在文件树里的路径
    func prune(keeping paths: some Collection<String>) {
        let keep = paths as? Set<String> ?? Set(paths)
        front = front.filter { keep.contains($0.key) }
        heading = heading.filter { keep.contains($0.key) }
        genTime = genTime.filter { keep.contains($0.key) }
        manifests = manifests.filter { keep.contains($0.key) }
    }

    /// 文件头（剪藏、论文、随手记）；文件读不到是 [:]
    func frontmatter(_ path: String, stamp: Stamp, compute: () -> [String: String]) -> [String: String] {
        if let hit = front[path], hit.0 == stamp { return hit.1 }
        let v = compute()
        front[path] = (stamp, v)
        return v
    }

    /// 复盘的标题（第一行 # 后面的）；读不到是空串
    func reportHeading(_ path: String, stamp: Stamp, compute: () -> String) -> String {
        if let hit = heading[path], hit.0 == stamp { return hit.1 }
        let v = compute()
        heading[path] = (stamp, v)
        return v
    }

    /// 信息简报的生成时刻（HHmm）；读不到是空串
    func generatedTime(_ path: String, stamp: Stamp, compute: () -> String) -> String {
        if let hit = genTime[path], hit.0 == stamp { return hit.1 }
        let v = compute()
        genTime[path] = (stamp, v)
        return v
    }

    /// 一个节目文件夹的处理记录（.manifest.json 拆出来的字典）；读不到、拆不开是 [:]
    func manifest(_ path: String, stamp: Stamp, compute: () -> [String: Any]) -> [String: Any] {
        if let hit = manifests[path], hit.0 == stamp { return hit.1 }
        let v = compute()
        manifests[path] = (stamp, v)
        return v
    }
}
