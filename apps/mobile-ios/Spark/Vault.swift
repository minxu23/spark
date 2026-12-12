import Foundation
import SwiftUI

/// 手机上的那份笔记库：GitHub 仓库的文件树 + 下载下来的文件。
///
/// 同步时先拿整棵树（一次请求），再按 blob 的 sha 比对，只下载变了的。第一次同步下哪些：
/// - 轻量（默认）：处理记录 .manifest.json（里面就有每期的标题、日期、一句话总结和小结）、
///   各节目的总结、信息跟进的文章和简报、笔记洞察的报告。小结全部能离线看。
/// - 全部：再加整理稿和文字记录。
/// 没下的稿子打开时再下载，下过的留在手机上。
@MainActor
@Observable
final class Vault {
    enum DownloadScope: String { case light, all }

    private(set) var tree: [String: TreeItem] = [:]
    private(set) var library = Library.empty { didSet { libraryVersion &+= 1 } }
    /// 书架每重建一次加一：检索拿它判断上次组好的条目还能不能用
    @ObservationIgnored private(set) var libraryVersion = 0
    private(set) var syncing = false
    private(set) var progress: (done: Int, total: Int) = (0, 0)
    private(set) var lastSync: Date?
    private(set) var headSHA = ""
    private(set) var headDate: Date?
    private(set) var lastError: String?
    /// 上一次同步多出来的单集（给「最新」顶上那句提示用）
    private(set) var lastAdded = 0
    private(set) var lastUpdated = 0
    /// 上一次同步是从哪来的：GitHub、数据线或电脑服务端
    private(set) var lastSource = "GitHub"
    private var lastCable: String?

    /// 用流量时不下整理稿和文字记录（同步时跳过，打开时先问）
    var wifiOnly = UserDefaults.standard.object(forKey: "sync.wifiOnly") as? Bool ?? true {
        didSet { UserDefaults.standard.set(wifiOnly, forKey: "sync.wifiOnly") }
    }
    /// 上一次同步因为在用流量而没下的整理稿和文字记录份数（连上 Wi-Fi 再下）
    private(set) var deferred = 0

    /// 现在不该下整理稿和文字记录
    var holdLazy: Bool { wifiOnly && NetMonitor.shared.onCellular }

    func isLazy(_ path: String) -> Bool {
        let parts = path.split(separator: "/")
        return parts.contains("transcripts") || parts.contains("speech")
    }

    var scope: DownloadScope {
        get { DownloadScope(rawValue: UserDefaults.standard.string(forKey: "vault.scope") ?? "") ?? .light }
        set { UserDefaults.standard.set(newValue.rawValue, forKey: "vault.scope") }
    }

    private var local: [String: String] = [:]   // path -> 已下载的 sha
    private var github: GitHub?

    nonisolated static var root: URL {
        Fixture.support(URL.applicationSupportDirectory).appending(path: "vault", directoryHint: .isDirectory)
    }
    private static var stateURL: URL { root.appending(path: ".spark-state.json") }

    init() {
        loadState()
        purgeTrash()
        refreshLegacyGone()
        rebuildLibrary()
        refreshPDFOutbox()   // 这一版之前收录的本地论文 PDF 也补进发件箱
        refreshClipAttOutbox()
        exportPaperPDFs()
        if let p = Self.trashProblem ?? Self.pendingProblem { lastError = p }
    }

    func connect(_ conn: Connection?) {
        github = conn.map(GitHub.init)
    }

    var api: GitHub? { github }

    /// 报告是不是新布局（Spark/报告/）：文件树里有 Spark/报告/.layout 才算（PathRules.isNewReportsLayout）。手机上写复盘、报告按它选目录
    var newReportsLayout: Bool { PathRules.isNewReportsLayout { tree[$0] != nil } }

    // MARK: 状态文件

    private struct State: Codable {
        var tree: [TreeItem]
        var local: [String: String]
        var lastSync: Date?
        var headSHA: String
        var headDate: Date?
        var lastCable: String?
        var lastSource: String?
    }

    private func loadState() {
        guard let data = try? Data(contentsOf: Self.stateURL),
              let s = try? JSONDecoder().decode(State.self, from: data) else { return }
        tree = Dictionary(uniqueKeysWithValues: s.tree.map { ($0.path, $0) })
        local = s.local
        lastSync = s.lastSync
        headSHA = s.headSHA
        headDate = s.headDate
        lastCable = s.lastCable
        lastSource = s.lastSource ?? "GitHub"
    }

    private func saveState() {
        let s = State(tree: Array(tree.values), local: local, lastSync: lastSync, headSHA: headSHA, headDate: headDate,
                      lastCable: lastCable, lastSource: lastSource)
        try? FileManager.default.createDirectory(at: Self.root, withIntermediateDirectories: true)
        if let data = try? JSONEncoder().encode(s) { try? data.write(to: Self.stateURL, options: .atomic) }
    }

    // MARK: 同步

    /// 第一次同步要下的文件
    func isEager(_ path: String) -> Bool {
        let name = (path as NSString).lastPathComponent
        // 文章图片的来源表（.image-sources.json）：打开文章时按它下缺的图（ArticleImages），只读
        if name == ".manifest.json" || name == ArticleImages.sourcesName || PathRules.clipFolders.contains(where: { path == "\($0)/.renames.json" }) || path == "Spark/.tags.json" || path == "Spark/.related.json" || path == RemarkIndex.filePath || path == VaultMoves.mirrorPath { return true }   // 改名记录、标签索引、相关推荐、备注索引同步完就要用
        // 折叠规则、智能体名字、折叠组的综述（docs/方案-Spark智能体与折叠综述.md 第 1 节）：列表和对话一打开就要用
        if path == OrganizeRules.filePath || path == OrganizeStore.agentPath || path.hasPrefix(FoldDigest.folder + "/") { return true }
        // 保险箱（docs/方案-保险箱.md §3.1）：.vault.json 和密文文件同步完就下，打开保险箱时手机上要有最新的
        if path.hasPrefix(VaultBox.folder + "/"), name == VaultBox.headerName || VaultBox.fileID(name: name) != nil { return true }
        guard name.hasSuffix(".md") else { return false }
        let parts = path.split(separator: "/").map(String.init)
        if parts.contains("transcripts") || parts.contains("speech") {
            return scope == .all
        }
        return true
    }

    func sync() async {
        guard !syncing else { return }
        importCable()
        // 配对了电脑服务端：只走服务端（先交离线队列，再拉服务端的文件树），不再用 GitHub 的树，也不跟它混用
        if let link = ServerPairing.load() {
            await syncViaServer(link)
            return
        }
        guard let github else { return }
        syncing = true
        lastError = nil
        defer { syncing = false; Task { await runImagePurge(); exportPaperPDFs() } }   // 图片等同步完再判断
        do {
            let head = try await github.head()
            let items = try await github.tree(commit: head.sha)
            let before = Set(library.allEpisodes.map(\.id))
            var newTree = Dictionary(uniqueKeysWithValues: items.map { ($0.path, $0) })
            // 笔记库搬过家：镜像里的别名表先下（要靠它换手机上按路径记的东西），再按它换
            if let mirror = newTree[VaultMoves.mirrorPath], local[mirror.path] != mirror.sha { try await download([mirror]) }
            let carried = applyMoves(Self.storedMoves(), newTree: newTree)
            keepGenerated(&newTree)
            // 论文 PDF 不进 GitHub（只走数据线）：GitHub 文件树里没有不等于电脑上删了，照上次知道的留着，removeGone 不删
            PDFOutbox.keepCableOnly(old: tree.filter { $0.value.sha != "local" }, into: &newTree)   // "local"：手机上生成、电脑还没有的，keepGenerated 管
            // 要下的：轻量范围里的、之前下过但变了的
            var wanted = items.filter { item in
                newTree[item.path] != nil && (isEager(item.path) || local[item.path] != nil) && local[item.path] != item.sha
            }
            // 用流量时整理稿和文字记录先不下（包括下过但电脑上改过的），等连上 Wi-Fi
            let hold = holdLazy
            deferred = hold ? wanted.filter { isLazy($0.path) }.count : 0
            if hold { wanted.removeAll { isLazy($0.path) } }
            let updated = wanted.filter { local[$0.path] != nil }.count
            progress = (0, wanted.count)
            try await download(wanted)
            applyClipRenames(&newTree, computer: Set(items.map(\.path)))   // 电脑上改过名的剪藏（刚下的改名记录）
            // 仓库里已经没有的文件：手机上也删掉（removeGone 防着一次删太多、删掉还没同步出去的）
            let held = removeGone(newTree, source: "GitHub", carried: carried)
            pruneEmptyFolders()
            // 还没确认的修改：收下了就放手，盖了就写回
            reconcilePending(&newTree, issues: await issueStatuses(), held: held != nil, cableTree: false)
            tree = newTree
            mergePendingRows()
            headSHA = head.sha
            headDate = head.date
            lastSync = .now
            lastSource = "GitHub"
            purgeTrash()
            lastError = held ?? Self.pendingProblem
            saveState()
            rebuildLibrary()
            exportPaperPDFs()
            // 分享扩展里「放到哪」要列的文件夹
            SharedStore.folders = (library.shows(.series) + library.shows(.summit))
                .map { SharedStore.Folder(name: $0.name, kind: $0.kind.rawValue, rel: $0.rel) }
            lastAdded = Set(library.allEpisodes.map(\.id)).subtracting(before).count
            await ReadLog.upload(via: github)
            lastUpdated = before.isEmpty ? 0 : updated
            if before.isEmpty { lastAdded = 0 }   // 第一次同步不算「新增」
        } catch {
            lastError = error.localizedDescription
        }
    }

    // MARK: 经电脑服务端同步（阶段 E2；交队列、结果、阅读记录在 ServerSync.swift，请求在 ServerSyncCore.swift）

    /// 配对以后的同步：先交离线队列里的改动，再拉服务端的文件树、下变了的文件，再对账（文件树是全量的，同数据线清单）。
    /// 连不上服务端：不拉树、不删任何文件，队列留着，回家连上再交。
    /// 文件树里的 sha 跟 GitHub、数据线清单是同一种 blob sha：已经下过的不重下
    private func syncViaServer(_ link: ServerLinkInfo) async {
        syncing = true   // 先占住：下面要 await，挂起时再来的 sync() 不会重进
        lastError = nil
        defer { syncing = false; Task { await runImagePurge(); exportPaperPDFs() } }
        // 后台单独交队列的那一次还没完：等它交完再交（同一件不会同时交两次）
        for _ in 0..<600 where ServerSync.draining { try? await Task.sleep(for: .milliseconds(100)) }
        guard !ServerSync.draining else { lastError = "上一次交给电脑的还没完，稍后再同步"; return }
        let client = ServerClient(link, preferred: ServerPairing.lastHost)
        do {
            _ = try await client.health()
        } catch {
            lastError = (error as? ServerAPIError)?.message ?? ServerAPIError.unreachable.message
            return
        }
        ServerPairing.lastHost = client.lastHost
        ServerSync.draining = true
        let report = await runServerQueue(client)
        ServerSync.draining = false
        let halt = ServerSync.haltMessage(report)
        // 证书不对、令牌不对：读也读不了，这次到此为止；版本过低只拦写，文件树照拉
        if report.halted == .certMismatch || { if case .http(401, _)? = report.halted { return true }; return false }() {
            lastError = halt
            return
        }
        do {
            let r = try await client.send("GET", "/api/v1/sync/tree", headers: ["Accept": "application/json"], idle: 60, total: 300)
            guard r.status == 200 else { throw ServerLinkCore.parseError(status: r.status, body: r.body) }
            guard let parsed = ServerSyncCore.parseTree(r.body) else { throw ServerAPIError.badResponse }
            let before = Set(library.allEpisodes.map(\.id))
            var newTree = Dictionary(parsed.files.map { ($0.path, TreeItem(path: $0.path, sha: $0.sha, size: $0.size)) },
                                     uniquingKeysWith: { a, _ in a })
            // 笔记库搬过家：文件树里带别名表（moves）。手机上按旧路径记的东西换成新路径（没有别名表时什么都不做）
            Self.rememberMoves(ServerSyncCore.parseMoves(r.body))
            applyActualFolders()
            let carried = applyMoves(Self.storedMoves(), newTree: newTree)
            // 要下的：轻量范围里的、之前下过但变了的；手机上删了、电脑还没删的不下
            var wanted = parsed.files.filter { f in
                !deletedPending.contains(f.path) && (isEager(f.path) || local[f.path] != nil) && local[f.path] != f.sha
            }
            let hold = holdLazy
            deferred = hold ? wanted.filter { isLazy($0.path) }.count : 0
            if hold { wanted.removeAll { isLazy($0.path) } }
            let updated = wanted.filter { local[$0.path] != nil }.count
            progress = (0, wanted.count)
            try await downloadFromServer(wanted, client: client)
            applyClipRenames(&newTree, computer: Set(newTree.keys))   // 电脑上改过名的剪藏（刚下的改名记录）
            settleElsewhereDeleted(newTree, deleted: parsed.deleted)   // 手机上新建、在别的设备上删掉的：移进手机废纸篓
            keepGenerated(&newTree)
            // 电脑上已经没有的文件：手机上也删掉（removeGone 防着一次删太多、删掉还没交出去的）
            let held = removeGone(newTree, source: "电脑", carried: carried)
            pruneEmptyFolders()
            reconcilePending(&newTree, issues: await issueStatuses(), held: held != nil, cableTree: true, serverTree: true)
            tree = newTree
            mergePendingRows()
            lastSync = .now
            lastSource = "电脑服务端"
            headDate = ISO8601DateFormatter().date(from: parsed.generated) ?? headDate
            purgeTrash()
            lastError = held ?? halt ?? Self.pendingProblem ?? report.lastTransient.map { "有改动这次没交上，下次同步再交：\($0)" }
            saveState()
            rebuildLibrary()
            exportPaperPDFs()
            SharedStore.folders = (library.shows(.series) + library.shows(.summit))
                .map { SharedStore.Folder(name: $0.name, kind: $0.kind.rawValue, rel: $0.rel) }
            lastAdded = before.isEmpty ? 0 : Set(library.allEpisodes.map(\.id)).subtracting(before).count
            lastUpdated = before.isEmpty ? 0 : updated
            pruneServerResults(needed: Set(pending.values.flatMap(\.taskIDs)).union(deletedTasks.values)
                .union(trash.map(\.deleteTaskID)).union(imageTasks.keys))
        } catch {
            lastError = (error as? ServerAPIError)?.message ?? error.localizedDescription
            return
        }
        await ServerSync.exchange(client)   // 阅读记录、阅读设置、订阅列表
        // 对账时重交的（resubmit、换名字重交）这次同步还占着，排进队列后没交：同步结束后再交一次
        if !ServerSync.queuedIDs().isEmpty { kickServerQueue() }
    }

    /// 从服务端下文件：小的按批（POST /sync/files），单个就很大的一个一个下（GET /sync/file）。
    /// 只写这一批要的路径；电脑上刚没了、读的时候在变的跳过（下次同步再下）
    private func downloadFromServer(_ items: [ServerSyncCore.TreeFile], client: ServerClient) async throws {
        let plan = ServerSyncCore.batches(items)
        for batch in plan.batches {
            let asked = Set(batch.map(\.path))
            let body = try JSONSerialization.data(withJSONObject: ["paths": batch.map(\.path)])
            let headers = ["Content-Type": "application/json", "Accept": "application/json",
                           "Idempotency-Key": UUID().uuidString.lowercased()]
            let r = try await client.send("POST", "/api/v1/sync/files", headers: headers, body: body, idle: 60, total: 600)
            guard r.status == 200 else { throw ServerLinkCore.parseError(status: r.status, body: r.body) }
            for f in ServerSyncCore.parseFiles(r.body) where asked.contains(f.path) {
                try write(f.data, to: f.path)
                local[f.path] = f.sha
            }
            progress.done += batch.count
            saveState()
        }
        for f in plan.single {
            _ = try await downloadOneFromServer(f.path, client: client)
            progress.done += 1
        }
    }

    /// 从服务端下一个文件，写进手机那份笔记库。电脑上没有（404）给 nil
    private func downloadOneFromServer(_ path: String, client: ServerClient) async throws -> Data? {
        let r = try await client.send("GET", "/api/v1/sync/file", query: "path=\(ServerSyncCore.encode(path))", idle: 60, total: 600)
        if r.status == 404 { return nil }
        guard r.status == 200 else { throw ServerLinkCore.parseError(status: r.status, body: r.body) }
        try write(r.body, to: path)
        local[path] = r.headers["x-spark-blob-sha"] ?? ServerSyncCore.blobSHA(r.body)
        if let h = client.lastHost { ServerPairing.lastHost = h }
        return r.body
    }

    /// 单独交完队列以后：按结果对一遍待确认修改（文件树没换：同数据线只来了任务结果，cableTree 是 false）
    func settleAfterServerDrain() {
        var t = tree
        if reconcilePending(&t, cableTree: false) { tree = t; saveState(); rebuildLibrary() }
    }

    /// 交服务端时出的问题（停队列、PDF 没收）：同步状态里显示
    func noteServerProblem(_ message: String) {
        lastError = message
    }

    private func download(_ items: [TreeItem]) async throws {
        guard let github else { return }
        var iterator = items.makeIterator()
        try await withThrowingTaskGroup(of: (TreeItem, Data).self) { group in
            func addNext() -> Bool {
                guard let item = iterator.next() else { return false }
                group.addTask { (item, try await github.blob(item.sha)) }
                return true
            }
            for _ in 0..<8 where addNext() {}
            while let (item, data) = try await group.next() {
                try write(data, to: item.path)
                local[item.path] = item.sha
                progress.done += 1
                if progress.done % 50 == 0 { saveState() }
                _ = addNext()
            }
        }
    }

    /// 删完文件后留下的空文件夹（比如电脑上整理时的备份文件夹不再同步了）一起删掉
    private func pruneEmptyFolders() {
        let fm = FileManager.default
        guard let walker = fm.enumerator(at: Self.root, includingPropertiesForKeys: [.isDirectoryKey]) else { return }
        // 从最深的往上删，删掉子文件夹后父文件夹可能也空了
        let dirs = walker.compactMap { $0 as? URL }
            .filter { (try? $0.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) == true }
            .sorted { $0.pathComponents.count > $1.pathComponents.count }
        for d in dirs where (try? fm.contentsOfDirectory(atPath: d.path).isEmpty) == true {
            try? fm.removeItem(at: d)
        }
    }

    private func fileURL(_ path: String) -> URL {
        Self.root.appending(path: path, directoryHint: .notDirectory)
    }

    private func write(_ data: Data, to path: String) throws {
        let url = fileURL(path)
        diskTextCache.drop(path)
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try data.write(to: url, options: .atomic)
    }

    // MARK: 读文件

    func isDownloaded(_ path: String) -> Bool {
        guard let item = tree[path] else { return local[path] != nil }
        return local[path] == item.sha
    }

    /// 手机上是旧副本：没有待确认的修改，文件在文件树里，手机上的文件跟文件树的 sha 不一样（电脑上有新版，还没下载）。
    /// 智能体改文章不能拿它当基准，不然交给电脑时会盖掉新版（电脑那边变成 note-conflicts）
    func isStale(_ path: String) -> Bool {
        guard pending[path] == nil, let item = tree[path], let have = local[path] else { return false }
        return have != item.sha
    }

    /// 手机上看到的这篇：有还没确认电脑收下的修改，用那份修改（电脑同步过来的文件可能已经把本地文件盖了，见 PendingEdits）
    func localText(_ path: String) -> String? {
        if let r = pending[path] { return r.content }
        return diskText(path)
    }

    /// 本地文件本身
    func diskText(_ path: String) -> String? {
        guard local[path] != nil else { return nil }
        let url = fileURL(path)
        let v = try? url.resourceValues(forKeys: [.contentModificationDateKey, .fileSizeKey])
        let stamp = v.map { DiskTextCache.Stamp(modified: $0.contentModificationDate, size: $0.fileSize ?? -1) }
        return diskTextCache.text(path, stamp: stamp) { DiskTextCache.decode(try? Data(contentsOf: url)) }
    }

    /// 读盘文本的缓存（只在内存里）：ReaderShell 的计算属性每次重算都会读，不再每次读整个文件
    @ObservationIgnored private var diskTextCache = DiskTextCache()

    /// 打开整理稿或文字记录时正在用流量、又设了只在 Wi-Fi 下载
    struct OnCellular: LocalizedError {
        let size: Int
        var errorDescription: String? {
            let s = size > 0 ? "（\(ByteCountFormatter.string(fromByteCount: Int64(size), countStyle: .file))）" : ""
            return "现在用的是流量。按设置，整理稿和文字记录只在 Wi-Fi 下下载\(s)。"
        }
    }

    /// 读一个文件：手机上有最新的就直接读，没有就下载
    func text(_ path: String, allowCellular: Bool = false) async throws -> String {
        if let r = pending[path] { return r.content }
        if isDownloaded(path), let t = localText(path) { return t }
        if isLazy(path), holdLazy, !allowCellular {
            // 手机上有旧版本就先看旧的，不为这个花流量
            if let t = localText(path) { return t }
            throw OnCellular(size: tree[path]?.size ?? 0)
        }
        guard let item = tree[path] else {
            if let t = localText(path) { return t }
            throw SparkError("仓库里没有这个文件，可能电脑上还没同步上来")
        }
        // 配对了电脑服务端：从服务端下（不在家时连不上，手机上有旧版本就先看旧的）
        if let link = ServerPairing.load() {
            do {
                guard let data = try await downloadOneFromServer(path, client: ServerClient(link, preferred: ServerPairing.lastHost))
                else { throw SparkError("电脑上已经没有这个文件了") }
                saveState()
                return String(decoding: data, as: UTF8.self)
            } catch {
                if let t = localText(path) { return t }
                throw error
            }
        }
        guard let github else { throw SparkError("还没连接笔记库") }
        let data = try await github.blob(item.sha)
        try write(data, to: path)
        local[path] = item.sha
        saveState()
        return String(decoding: data, as: UTF8.self)
    }

    // MARK: 存储

    var storageBytes: (total: Int, lazy: Int) {
        var total = 0, lazy = 0
        for path in local.keys {
            let size = tree[path]?.size ?? 0
            total += size
            if isLazy(path) { lazy += size }
        }
        return (total, lazy)
    }

    /// 清掉整理稿和文字记录（小结、节目总结在处理记录里，留着）
    func clearLazy() {
        for path in local.keys where isLazy(path) {
            try? FileManager.default.removeItem(at: fileURL(path))
            local[path] = nil
        }
        saveState()
    }

    /// 断开连接：删掉手机上的整份笔记库
    // MARK: 数据线同步（电脑端见 core/cable_sync.py）

    nonisolated private static var cableManifestURL: URL { root.appending(path: ".spark-cable.json") }
    nonisolated private static var cableResultsURL: URL { root.appending(path: ".spark-cable-tasks.json") }

    /// 电脑用数据线拷进来的一批文件：按附带的清单（每个文件的 git blob sha，跟 GitHub 上一样）
    /// 记成「已下载」，之后再从 GitHub 同步时没变的就不用重下。清单没变（同一次拷贝）就什么都不做。
    /// 清单是新的一批才给 (generated_at, files)：读不到、不是 JSON、generated_at 跟上次收的一样（电脑推完文件、
    /// 清单还没到时手机上还是上一份清单）都是 nil，这时 importCable 不动 tree、local，不调 removeGone
    /// deleted：电脑带来的墓碑（{路径: [删掉的各版内容的 SHA-256]}），旧版电脑没有这一项，是空的
    /// removed：电脑最近 60 天删掉、改名的文件 {路径: blob sha}（见 CableRemoved），旧版电脑没有、写坏了都是空的
    nonisolated static func newCableManifest(_ data: Data?, lastCable: String?)
        -> (generated: String, files: [String: [Any]], deleted: [String: [String]], removed: [String: String])? {
        guard let data, let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let generated = obj["generated_at"] as? String, generated != lastCable,
              let files = obj["files"] as? [String: [Any]] else { return nil }
        let deleted = (obj["deleted"] as? [String: Any] ?? [:]).compactMapValues { $0 as? [String] }
        let removed = (obj["removed"] as? [String: Any] ?? [:]).compactMapValues { $0 as? String }
        return (generated, files, deleted, removed)
    }

    @discardableResult
    func importCable() -> Bool {
        defer { refreshClipAttOutbox() }   // 回执点了名的图副本去掉，电脑清单里新有的、新删的也按新清单算
        recopyRejectedPDFs()   // 电脑拒收的论文 PDF：副本重拷一次（不管清单换没换，任务结果可能单独推来）
        guard let (generated, files, deleted, removed) = Self.newCableManifest(try? Data(contentsOf: Self.cableManifestURL), lastCable: lastCable) else {
            // 笔记库没重新拷，可能只推了任务结果（电脑看一眼就存下了手机的修改）：发件箱里做完的清掉，失败的标出来
            var t = tree
            // 只来了任务结果、清单没变：不放手（cableTree false），等新清单。放手以后到新清单之前要是做了一次 GitHub 同步，
            // GitHub 文件树里还没有这篇，removeGone 会把本机这篇新文档暂时删掉
            if reconcilePending(&t, cableTree: false) { tree = t; saveState(); rebuildLibrary() }
            return false
        }
        let before = Set(library.allEpisodes.map(\.id))
        var newTree: [String: TreeItem] = [:]
        for (path, v) in files {
            guard let sha = v.first as? String else { continue }
            newTree[path] = TreeItem(path: path, sha: sha, size: v.count > 1 ? (v[1] as? Int ?? 0) : 0)
            if FileManager.default.fileExists(atPath: fileURL(path).path) { local[path] = sha }
        }
        applyClipRenames(&newTree, computer: Set(files.keys))   // 电脑上改过名的剪藏
        settleElsewhereDeleted(newTree, deleted: deleted)   // 手机上新建、在别的设备上删掉的：移进手机废纸篓
        keepGenerated(&newTree)
        // 电脑上已经没有的文件（删了、移进了废纸篓）：手机上也删掉
        // 电脑删掉、改名的旧路径：先移进手机废纸篓（在 local 里的也是，不让 removeGone 直接删掉）；批量保险先留着的，removeGone 也不动
        let keep = trashCableRemoved(newTree, removed: removed)
        let held = removeGone(newTree, source: "电脑", keep: keep)
        pruneEmptyFolders()
        reconcilePending(&newTree, held: held != nil, cableTree: true)   // 还没确认的修改：收下了就放手，电脑拷进来的文件盖了就写回
        tree = newTree
        mergePendingRows()
        lastCable = generated
        lastSync = .now
        lastSource = "数据线"
        purgeTrash()
        headDate = ISO8601DateFormatter().date(from: generated) ?? headDate
        lastError = held ?? Self.pendingProblem
        saveState()
        rebuildLibrary()
        exportPaperPDFs()
        SharedStore.folders = (library.shows(.series) + library.shows(.summit))
            .map { SharedStore.Folder(name: $0.name, kind: $0.kind.rawValue, rel: $0.rel) }
        lastAdded = before.isEmpty ? 0 : Set(library.allEpisodes.map(\.id)).subtracting(before).count
        lastUpdated = 0
        deferred = 0
        return true
    }

    /// 上次看到的清单、任务结果文件的修改时刻（只决定要不要重读，读了以后照内容判断）
    @ObservationIgnored private var cableStamp: [Date?] = []

    /// 旧版 App 交的「改已有的一篇」被电脑判了没有（gone），手机上又没有待确认记录的几篇（PendingEdits.legacyGone）：
    /// 列表上标「没进电脑」，阅读页上能「重新交给电脑」。每次对账前重算
    private(set) var legacyGonePaths: Set<String> = []

    private func refreshLegacyGone(results raw: [String: [String: Any]]? = nil) {
        let results = (raw ?? cableTaskResults()).mapValues {
            PendingEdits.Last(state: $0["state"] as? String, appliedSHA: $0["applied_sha"] as? String, kind: $0["kind"] as? String)
        }
        let outbox = Outbox.items().compactMap { item -> (id: String, path: String)? in
            guard item.task["type"] as? String == "save", let p = item.task["path"] as? String else { return nil }
            return (item.id, p)
        }
        let onPhone = Set(outbox.map(\.path).filter { local[$0] != nil && FileManager.default.fileExists(atPath: fileURL($0).path) })
        let found = PendingEdits.legacyGone(outbox: outbox, results: results, recorded: Set(pending.keys), onPhone: onPhone)
        if found != legacyGonePaths { legacyGonePaths = found }
    }

    /// App 开着的时候隔一会儿看一眼：电脑用数据线拷进来新的一批（清单变了）、或者推了任务结果，就收进来。
    /// 以前只在回到前台、点同步、启动时收：App 一直开着，电脑那边删掉的文件在列表里一直还在（打开也还读得到旧文件）。
    /// 电脑把清单放在最后单独推（core/cable_sync.sync_device），看到新清单时文件已经拷完
    @discardableResult
    func importCableIfChanged() -> Bool {
        guard !syncing else { return false }
        let stamp = [Self.cableManifestURL, Self.cableResultsURL].map {
            (try? $0.resourceValues(forKeys: [.contentModificationDateKey]))?.contentModificationDate
        }
        guard stamp != cableStamp else { return false }
        cableStamp = stamp
        return importCable()
    }

    /// 只在手机上有、电脑没有、也不在交的、电脑墓碑里又没有手机这一版的（ElsewhereDeleted 的 stranded）：
    /// 列表上标「没进电脑」，阅读页上说清楚（pendingNotice）。每收一份新清单重算
    private(set) var strandedPaths: Set<String> = Set(UserDefaults.standard.stringArray(forKey: "vault.strandedPaths") ?? []) {
        didSet { UserDefaults.standard.set(Array(strandedPaths).sorted(), forKey: "vault.strandedPaths") }
    }

    /// 数据线清单带来的墓碑（见 ElsewhereDeleted）：手机上新建、在别的设备上删掉的同一份移进手机废纸篓（标「在别的设备上删掉的」，
    /// 不发删除任务）；手机上有电脑没见过的版本的留着、标出来。有待确认记录、发件箱里有它的任务、手机上删了还没交的一律不动
    private func settleElsewhereDeleted(_ newTree: [String: TreeItem], deleted: [String: [String]]) {
        let candidates = generatedPending.filter { newTree[$0] == nil && Self.canDelete($0) && FileManager.default.fileExists(atPath: fileURL($0).path) }
        var busy = Set(pending.keys).union(deletedPending)
        for item in Outbox.items() { if let p = item.task["path"] as? String { busy.insert(p) } }
        busy.formUnion(ServerSync.queuedPaths())   // 服务端离线队列里有它的任务
        let onlyPhone = Dictionary(uniqueKeysWithValues: candidates.map { ($0, diskText($0).map(PendingEdits.sha256)) })
        let d = ElsewhereDeleted.decide(onlyPhone: onlyPhone, deleted: deleted, busy: busy)
        strandedPaths = Set(d.stranded)
        for path in d.trash {
            guard let content = diskText(path) else { continue }
            let title = (library.notes + library.clips + library.papers + library.reports).first { $0.path == path }?.title
                ?? ((path as NSString).lastPathComponent as NSString).deletingPathExtension
            let base = PendingEdits.sha256(content)
            if !ElsewhereDeleted.alreadyTrashed(trash.map { ($0.path, $0.base, $0.elsewhere) }, path: path, base: base) {
                let stamp = PhoneTrash.deletionStamp(deviceNow: Date(), offset: NetClock.shared.offset())
                var item = PhoneTrash.Item(id: UUID().uuidString, path: path, title: title, kind: Self.kindLabel(path),
                                           deletedAt: stamp.at, content: content)
                item.clockUnverified = stamp.unverified
                item.base = base   // 电脑见过的那一版：放回时当 base
                item.elsewhere = true
                let next = PhoneTrash.adding(trash, item)
                guard (try? Self.writeTrash(next)) != nil else { continue }   // 放不进废纸篓就不动
                trash = next
            }
            try? FileManager.default.removeItem(at: fileURL(path))
            local[path] = nil
            tree[path] = nil
            generatedPending.remove(path)
        }
    }

    /// 上一次同步时 removed 要移而一次太多、先没移的那一批（见 CableRemoved.gate）
    private var heldCableRemoved: Set<String> = Set(UserDefaults.standard.stringArray(forKey: "vault.heldCableRemoved") ?? []) {
        didSet { UserDefaults.standard.set(Array(heldCableRemoved).sorted(), forKey: "vault.heldCableRemoved") }
    }

    /// 电脑清单的 removed（最近 60 天删掉、改名的旧路径）：手机上还留着的文字（.md）和剪藏图片，移进手机废纸篓，从不彻底删。
    /// 电脑又有了的（大小写不分）、手机上有没交的改动的、不在手机上的、读不成文字的、别的类型的不动。
    /// 手机上这份就是电脑删掉的那一版：原因写「电脑上已删除或改名」；手机改过：写「别的设备上删掉的」，用户能看到、能放回。
    /// 判断和磁盘那一半都在 CableRemoved.run（文件层 CableRemovedIO 在这里接上真实的文件）。返回因批量保险先留着的路径
    @discardableResult
    private func trashCableRemoved(_ newTree: [String: TreeItem], removed: [String: String]) -> Set<String> {
        guard !removed.isEmpty else { if !heldCableRemoved.isEmpty { heldCableRemoved = [] }; return [] }
        // 忙：手机自己有没交的改动。发件箱里的每一件（不只是同步类的）、剪藏图片发件箱（App Group 的 outbox-attachments/<库内路径>）里的
        var busy = unsentPaths().union(deletedPending)
        for item in Outbox.items() { if let p = item.task["path"] as? String { busy.insert(p) } }
        if let att = SharedStore.groupDir("outbox-attachments") {
            for p in removed.keys where FileManager.default.fileExists(atPath: att.appending(path: p, directoryHint: .notDirectory).path) { busy.insert(p) }
        }
        struct FileLayer: CableRemovedIO {
            let persist: ([PhoneTrash.Item]) throws -> Void
            func read(_ path: String) -> Data? {
                guard ServerSyncCore.safePath(path) else { return nil }
                return try? Data(contentsOf: Vault.root.appending(path: path, directoryHint: .notDirectory))
            }
            func stash(_ path: String, id: String) -> String? {
                let fm = FileManager.default
                let rel = "\(id)/\((path as NSString).lastPathComponent)"
                let dst = Vault.trashFilesURL.appending(path: rel, directoryHint: .notDirectory)
                do {
                    try fm.createDirectory(at: dst.deletingLastPathComponent(), withIntermediateDirectories: true)
                    try fm.moveItem(at: Vault.root.appending(path: path, directoryHint: .notDirectory), to: dst)
                    return rel
                } catch { try? fm.removeItem(at: dst.deletingLastPathComponent()); return nil }
            }
            func unstash(_ path: String, file: String) {
                let fm = FileManager.default
                let src = Vault.trashFilesURL.appending(path: file, directoryHint: .notDirectory)
                if (try? fm.moveItem(at: src, to: Vault.root.appending(path: path, directoryHint: .notDirectory))) != nil { try? fm.removeItem(at: src.deletingLastPathComponent()) }
            }
            func remove(_ path: String) { try? FileManager.default.removeItem(at: Vault.root.appending(path: path, directoryHint: .notDirectory)) }
            func writeTrash(_ items: [PhoneTrash.Item]) throws { try persist(items) }
        }
        let r = CableRemoved.run(removed: removed, files: Set(newTree.keys), busy: busy, localPaths: Set(local.keys),
                                 trash: trash, held: heldCableRemoved, atOnce: Self.removeAtOnce,
                                 io: FileLayer(persist: { try Self.writeTrash($0) }), blobSHA: ServerSyncCore.blobSHA,
                                 stamp: { PhoneTrash.deletionStamp(deviceNow: Date(), offset: NetClock.shared.offset()) },
                                 newID: { UUID().uuidString }, kindLabel: Self.kindLabel)
        if r.held != heldCableRemoved { heldCableRemoved = r.held }
        if r.trash != trash { trash = r.trash }
        for path in r.settled {
            local[path] = nil
            tree[path] = nil
            generatedPending.remove(path)
        }
        return r.kept
    }

    // MARK: 同步时不误删、不丢手机上做的

    /// 上一次同步时「电脑上没有、手机上要删」的那批：这次还是同一批才真删（见 removeGone）
    /// 同步来的文件树少了一大批、这次先没删手机上的（removeGone）：书架按那棵不全的树建的，少了的那些不能当成「删了」
    var holdingRemovals: Bool { !heldRemovals.isEmpty }

    private var heldRemovals: Set<String> = Set(UserDefaults.standard.stringArray(forKey: "vault.heldRemovals") ?? []) {
        didSet { UserDefaults.standard.set(Array(heldRemovals).sorted(), forKey: "vault.heldRemovals") }
    }
    /// 一次最多直接删几个；再多就先留着，下次同步还是要删同一批才删
    static let removeAtOnce = 200

    /// 电脑（或仓库）上已经没有的文件，手机上也删掉。两道保险：
    /// 1. 手机上新做的、改过还没同步出去的（发件箱里还有它）不删；
    /// 2. 一次要删很多（超过 removeAtOnce 个，或者手机上文件的五分之一）多半是电脑那边笔记库没找全、
    ///    硬盘没挂上：这次先不删，下次同步还是这一批才删。返回给人看的提醒
    @discardableResult
    private func removeGone(_ newTree: [String: TreeItem], source: String, carried: Set<String> = [], keep: Set<String> = []) -> String? {
        let unsent = unsentPaths()
        let gone = Set(local.keys.filter { newTree[$0] == nil && !unsent.contains($0) && !keep.contains($0) })
        guard !gone.isEmpty else { heldRemovals = []; return nil }
        // 搬家（别名表）时已经复制到新路径的旧文件：新路径下有一份，不算「少了一大批」，不拿来触发保险
        if VaultMoves.holdRemovals(gone: gone, carried: carried, localCount: local.count, held: heldRemovals, atOnce: Self.removeAtOnce) {
            heldRemovals = gone
            return "\(source)上少了 \(gone.count) 个文件，像是\(source)上的笔记库没找全。这次先没删手机上的；下次同步还是少这些才删。"
        }
        heldRemovals = []
        for path in gone {
            try? FileManager.default.removeItem(at: fileURL(path))
            local[path] = nil
        }
        return nil
    }

    /// 发件箱里还没同步到电脑的文件：手机上新存的、改过的
    private func unsentPaths() -> Set<String> {
        var out = generatedPending.union(pending.keys)   // 还没确认电脑收下的修改
        for item in Outbox.items() where item.isSync {
            if let p = item.task["path"] as? String { out.insert(p) }
        }
        return out.union(ServerSync.queuedPaths())   // 服务端离线队列里还没交的
    }

    /// 手机上写好、电脑还没记进处理记录的条目：{文件夹: {条目 id: 记录}}。
    /// 电脑同步过来的 .manifest.json 里还没有这些条目时，再给手机上这份补回去，书架上一直看得到；
    /// 电脑那边记上（处理成功）了就不再管，以电脑那份为准，不会出两条
    private static var pendingRowsURL: URL { Fixture.support(URL.applicationSupportDirectory).appending(path: "pending-rows.json") }
    private var pendingRows: [String: [String: Any]] {
        get {
            guard let data = try? Data(contentsOf: Self.pendingRowsURL),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: [String: Any]] else { return [:] }
            return obj
        }
        set {
            if newValue.isEmpty { try? FileManager.default.removeItem(at: Self.pendingRowsURL); return }
            if let data = try? JSONSerialization.data(withJSONObject: newValue, options: [.withoutEscapingSlashes]) {
                try? data.write(to: Self.pendingRowsURL, options: .atomic)
            }
        }
    }

    private func rememberRow(folder: String, id: String, row: [String: Any], series: Bool) {
        var all = pendingRows
        var rows = all[folder] as? [String: Any] ?? [:]
        rows[id] = ["row": row, "series": series]
        all[folder] = rows
        pendingRows = all
    }

    /// 同步之后：电脑那份处理记录里还没有的手机条目补回手机上这份
    func mergePendingRows() {
        var all = pendingRows
        guard !all.isEmpty else { return }
        for (folder, value) in all {
            guard var rows = value as? [String: Any] else { all[folder] = nil; continue }
            let path = "\(folder)/.manifest.json"
            var m: [String: Any] = [:]
            if let data = try? Data(contentsOf: fileURL(path)), let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] { m = obj }
            var entries = m["entries"] as? [String: [String: Any]] ?? [:]
            var changed = false
            for (id, v) in rows {
                guard let v = v as? [String: Any], var row = v["row"] as? [String: Any] else { rows[id] = nil; continue }
                if let have = entries[id], have["ok"] as? Bool == true {
                    rows[id] = nil         // 电脑上记上了：以电脑那份为准
                    continue
                }
                // 手机上这一期的文件都没了（用户删了、清掉了）：不再补
                let files = ["relative_path", "note_relative_path", "speech_relative_path"].compactMap { row[$0] as? String }
                // 电脑拒收了这一期的文件（放回原处没收下：待确认记录是 conflict / gone）：不再补，书架以电脑那份为准。
                // 手机上这一版还在（待确认记录留着），在这个订阅的文档里能打开，页面上的「没进电脑」提示写着原因，任务页标着没成功
                if files.contains(where: { ["conflict", "gone"].contains(pending["\(folder)/\($0)"]?.state ?? "") }) {
                    rows[id] = nil
                    continue
                }
                if !files.isEmpty, !files.contains(where: { FileManager.default.fileExists(atPath: fileURL("\(folder)/\($0)").path) }) {
                    rows[id] = nil
                    continue
                }
                row["rank"] = (entries.values.compactMap { $0["rank"] as? Int }.max() ?? 0) + 1
                entries[id] = row
                if v["series"] as? Bool == true, m["content_type"] == nil { m["content_type"] = "series" }
                changed = true
            }
            all[folder] = rows.isEmpty ? nil : rows
            if changed {
                m["entries"] = entries
                if let data = try? JSONSerialization.data(withJSONObject: m, options: [.withoutEscapingSlashes]) {
                    try? write(data, to: path)
                    if local[path] == nil { local[path] = "local" }
                }
            }
        }
        pendingRows = all
    }

    /// 发件箱里的任务在电脑上跑到哪了（上一次数据线同步带回来的）
    func cableTaskResults() -> [String: [String: Any]] {
        guard let data = try? Data(contentsOf: Self.cableResultsURL),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return [:] }
        return obj["tasks"] as? [String: [String: Any]] ?? [:]
    }

    // MARK: 交任务：Route、submitTask、submitTaskWithID、routeNote 在 TaskRouting.swift

    // MARK: 手机上生成的复盘和报告

    /// 手机上生成、还没出现在电脑同步过来的文件树里的：同步时别当成「电脑上删了」删掉。
    /// 本地论文 PDF 的发件箱副本跟着它走（refreshPDFOutbox）：在这里头就留一份待交，放手了就清掉
    private(set) var generatedPending: Set<String> = Set(UserDefaults.standard.stringArray(forKey: "vault.generatedPending") ?? []) {
        didSet {
            UserDefaults.standard.set(Array(generatedPending).sorted(), forKey: "vault.generatedPending")
            if generatedPending != oldValue { refreshPDFOutbox(); refreshClipAttOutbox() }
        }
    }

    /// 来自链接的论文 PDF，手机上留着看的那一份：文件名按网址算（Paper.pdfName(url:)），不是内容哈希，电脑按网址自己下。
    /// 它们也在 generatedPending 里（同步时不当成「电脑上删了」），但不拷进发件箱：拷了电脑校验内容哈希对不上文件名，只会拒收。
    /// 电脑的文件树里有了（keepGenerated 放手）就从这里去掉
    private(set) var linkPDFs: Set<String> = Set(UserDefaults.standard.stringArray(forKey: "vault.linkPDFs") ?? []) {
        didSet { UserDefaults.standard.set(Array(linkPDFs).sorted(), forKey: "vault.linkPDFs") }
    }

    /// 在 addGenerated 之前调：generatedPending 一变就对账发件箱，那时要已经记上
    func noteLinkPDF(_ path: String) { linkPDFs.insert(path) }

    func exists(_ path: String) -> Bool {
        tree[path] != nil || local[path] != nil || FileManager.default.fileExists(atPath: fileURL(path).path)
    }

    /// 写进手机上的笔记库，书架里马上能看到；电脑那边由任务（type: save）存进笔记库，之后同步回来就是同一份
    func addGenerated(path: String, text: String) throws {
        try addGenerated(path: path, data: Data(text.utf8))
    }

    /// 剪藏的图片也走这里；一次存好几个文件时 rebuild 传 false，最后一个再重建书架
    func addGenerated(path: String, data: Data, rebuild: Bool = true) throws {
        try write(data, to: path)
        local[path] = "local"
        tree[path] = TreeItem(path: path, sha: "local", size: data.count)
        generatedPending.insert(path)
        if rebuild {
            saveState()
            rebuildLibrary()
        }
    }

    /// 手机上写好的一条信息跟进或一期节目：存文件，记进手机上这份处理记录（书架靠它列条目）。
    /// 电脑收到任务后记进自己的处理记录，同步回来就是同一份。rebuild 传 false 时攒着，最后再重建书架
    func addProcessed(folder: String, files: [(name: String, text: String)], id: String, row: [String: Any], series: Bool, rebuild: Bool) throws {
        for f in files { try addGenerated(path: "\(folder)/\(f.name)", data: Data(f.text.utf8), rebuild: false) }
        let path = "\(folder)/.manifest.json"
        var m: [String: Any] = [:]
        if let data = try? Data(contentsOf: fileURL(path)), let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] { m = obj }
        var rows = m["entries"] as? [String: [String: Any]] ?? [:]
        var row = row
        row["rank"] = (rows.values.compactMap { $0["rank"] as? Int }.max() ?? 0) + 1
        rows[id] = row
        m["entries"] = rows
        if series, m["content_type"] == nil { m["content_type"] = "series" }
        try write(try JSONSerialization.data(withJSONObject: m, options: [.withoutEscapingSlashes]), to: path)
        if local[path] == nil { local[path] = "local" }
        // 电脑同步过来的处理记录会盖掉手机上这份：记着这一条，电脑记上之前每次同步完都补回去
        rememberRow(folder: folder, id: id, row: row, series: series)
        if tree[path] == nil { generatedPending.insert(path) }
        if rebuild {
            saveState()
            rebuildLibrary()
        }
    }

    func saveFeedItems() {
        saveState()
        rebuildLibrary()
    }

    /// 笔记库里的一个文件（剪藏的图片）在手机上的位置；没下载过的先下载
    func fileURL(forDownloading path: String) async -> URL? {
        let url = fileURL(path)
        if FileManager.default.fileExists(atPath: url.path) { return url }
        if let link = ServerPairing.load() {   // 配对了电脑服务端：从服务端下
            guard tree[path] != nil,
                  (try? await downloadOneFromServer(path, client: ServerClient(link, preferred: ServerPairing.lastHost))) != nil
            else { return nil }
            return url
        }
        guard let item = tree[path], let github, let data = try? await github.blob(item.sha) else { return nil }
        do { try write(data, to: path) } catch {
            lastError = "文件存不到手机上：\(error.localizedDescription)"
            return nil   // 没写成就不记成已下载
        }
        local[path] = item.sha
        return url
    }

    // MARK: 手机上删掉的复盘、剪藏、随手记

    /// 手机上删了、电脑那边还没移进废纸篓的：{路径: 删除任务的 id}。同步回来的文件树里先不算它，免得又下下来。
    /// 旧版存的是路径数组（vault.deletedPending），读进来时任务 id 是空串（见 PendingEdits.deleteOutcome）
    private(set) var deletedTasks: [String: String] = Vault.loadDeleted() {
        didSet { UserDefaults.standard.set(deletedTasks, forKey: "vault.deletedTasks") }
    }

    nonisolated private static func loadDeleted() -> [String: String] {
        if let d = UserDefaults.standard.dictionary(forKey: "vault.deletedTasks") as? [String: String] { return d }
        let old = UserDefaults.standard.stringArray(forKey: "vault.deletedPending") ?? []
        return Dictionary(old.map { ($0, "") }, uniquingKeysWith: { a, _ in a })
    }

    var deletedPending: Set<String> { Set(deletedTasks.keys) }

    /// 手机上能删的：复盘、剪藏和随手记
    static func canDelete(_ path: String) -> Bool { PathRules.canDelete(path) }   // 规则在 PathRules.canDelete

    /// 种类名（确认语、废纸篓、任务标题）：剪藏、论文、文章（信息文章）、随手记、复盘
    static func kindLabel(_ path: String) -> String {
        PathRules.articleKindName(path) ?? (Jottings.isJotting(path) ? "随手记" : "复盘")
    }

    /// 删掉一篇复盘、剪藏或随手记：先存进手机废纸篓（PhoneTrash，存不上就不删，告诉用户），再从书架拿掉；
    /// 再交个任务给电脑，电脑把笔记库里那份移进 macOS 的废纸篓。任务里带上删掉的那几版内容的指纹（shas）
    /// 和删之前交过的存的标识（keys）：电脑记成墓碑，删除先到、存后到时（比如刚剪藏还在交），晚到的那份不再建出来。
    /// 这篇还没确认的修改（待确认记录）一起存进废纸篓的这一条，放回原处时原样装回去
    func delete(_ doc: Doc) async throws {
        guard Self.canDelete(doc.path) else { return }
        let path = doc.path
        let latest = localText(path) ?? ""
        let record = pending[path]
        var shas = Set([diskText(path), record?.content].compactMap { $0 }.map(PendingEdits.sha256))
        shas.formUnion(record?.bases ?? [])
        let outboxSaves = Outbox.items().filter { $0.task["type"] as? String == "save" && $0.task["path"] as? String == path }
        for item in outboxSaves { if let c = item.task["content"] as? String { shas.insert(PendingEdits.sha256(c)) } }
        let queuedSaves = ServerSync.queuedSaves(path)   // 服务端离线队列里没交的存（同发件箱；正在交的那件 drop 会跳过）
        for item in queuedSaves {
            if let c = (item.payload["task"] as? [String: Any])?["content"] as? String { shas.insert(PendingEdits.sha256(c)) }
        }
        let onMac = tree[path].map { $0.sha != "local" } ?? false
        let unsent = record != nil || !outboxSaves.isEmpty || !queuedSaves.isEmpty || generatedPending.contains(path)
        let deleteKey = UUID().uuidString
        // 删除时刻：手头有 10 分钟内的网络时间就用它校正，没有就用手机的钟、标没核对过（之后第一次联网时核对）
        let stamp = PhoneTrash.deletionStamp(deviceNow: Date(), offset: NetClock.shared.offset())
        var trashed = PhoneTrash.Item(id: UUID().uuidString, path: path, title: doc.title, kind: Self.kindLabel(path),
                                      deletedAt: stamp.at, content: latest, unsent: unsent)
        trashed.clockUnverified = stamp.unverified
        trashed.record = record
        trashed.base = record == nil && onMac ? diskText(path).map(PendingEdits.sha256) : nil
        trashed.deleteKey = deleteKey
        if !latest.isEmpty {
            let next = PhoneTrash.adding(trash, trashed)
            do { try Self.writeTrash(next) } catch {
                throw SparkError("没能放进手机的废纸篓（\(error.localizedDescription)），这篇没删。")
            }
            trash = next
        }
        try? FileManager.default.removeItem(at: fileURL(path))
        local[path] = nil
        tree[path] = nil
        generatedPending.remove(path)
        deletedTasks[path] = ""
        // 还没确认的修改跟着作废：发件箱里这篇的修改拿掉，不然同步时又把它写回来（内容、待确认记录在手机废纸篓里）
        setPending(path, nil)
        for item in outboxSaves { Outbox.remove(item.id) }
        for item in queuedSaves { ServerSync.drop(item.id) }
        // 信息文章：手机上这份处理记录里的那一行也标成删掉了（同电脑 core/feed_ledger.mark_deleted），书架不留空条目。
        // 电脑删完之前同步过来的处理记录还是原样：书架照 deletedPending 不列它（Library.build 的 hidden）
        if PathRules.isFeedArticle(path) { markFeedDeleted(path) }
        saveState()
        rebuildLibrary()
        rewriteClipIndex(path)
        exportPaperPDFs()   // 删的是论文：「文件」App 里拷过去的那份 PDF 跟着收走
        // edited_at：电脑按手机上做的先后排修改和删除（core/cable_sync、remote_tasks）
        let (_, id) = try await submitTaskWithID((title: "删掉\(Self.kindLabel(path))：\(doc.title)",
                                                  task: ["type": "delete", "path": path, "shas": shas.sorted(), "key": deleteKey,
                                                         "keys": saveKeys[path] ?? [],
                                                         "edited_at": Int64(Date().timeIntervalSince1970 * 1000)]))
        if deletedTasks[path] != nil { deletedTasks[path] = id }
        trashed.deleteTaskID = id
        if let i = trash.firstIndex(where: { $0.id == trashed.id }) { trash[i] = trashed; persistTrash() }
    }

    /// 交给电脑的存（save）各带一个标识 key，按路径记着最近的几个：删这篇时一起交给电脑（墓碑），
    /// 这几个存晚到也不建回来；删了以后新做的一篇（新的 key）照常建
    private(set) var saveKeys: [String: [String]] = UserDefaults.standard.dictionary(forKey: "vault.saveKeys") as? [String: [String]] ?? [:] {
        didSet { UserDefaults.standard.set(saveKeys, forKey: "vault.saveKeys") }
    }

    func noteSaveKey(_ task: [String: Any]) -> [String: Any] {
        guard task["type"] as? String == "save", let path = task["path"] as? String, Self.canDelete(path) else { return task }
        var t = task
        let key = t["key"] as? String ?? UUID().uuidString
        t["key"] = key
        saveKeys[path] = Array(((saveKeys[path] ?? []) + [key]).suffix(16))
        return t
    }

    /// 一个任务在电脑上怎么样了：数据线带回的结果、查到的 Issue 状态；都没有时还在发件箱里、或者是 Issue 就当在等
    private func taskStatus(_ id: String) -> PendingEdits.Last {
        if let r = cableTaskResults()[id], let state = r["state"] as? String {
            return PendingEdits.Last(state: state == "running" ? "waiting" : state, appliedSHA: r["applied_sha"] as? String,
                                     kind: r["kind"] as? String)
        }
        if let r = serverResults()[id], let l = ServerResults.last(r) { return l }   // 交给服务端的（E2）
        if let s = lastIssueStatuses[id] { return s }
        return PendingEdits.Last(state: id.hasPrefix("gh:") || Outbox.items().contains { $0.id == id }
                                 || ServerSync.queuedIDs().contains(id) ? "waiting" : nil)
    }

    /// 同步回来的文件树：手机上删了的先藏着，直到电脑删完、树里也没有了才放掉（PendingEdits.deleteOutcome）。
    /// 只凭「树里没有」放掉会出事：刚剪藏、电脑还没建出来的一篇删掉，下一次同步树里没有它，记号就清了，
    /// 电脑随后建出文件，它又回到手机。电脑没删成的不再藏着（任务页里标着没成功）
    private func dropDeleted(_ newTree: inout [String: TreeItem]) {
        for (p, id) in deletedTasks {
            switch PendingEdits.deleteOutcome(taskID: id, last: id.isEmpty ? nil : taskStatus(id), inTree: newTree[p] != nil) {
            case .keep: newTree[p] = nil
            case .clear:
                deletedTasks[p] = nil
                putBackFeedRow(p, restore: false)   // 电脑删成了：存着的删之前那一行不要了
            case .failed:
                deletedTasks[p] = nil
                // 信息文章：手机上标成删掉的处理记录行换回删之前那一行（电脑那份没变，数据线同步不一定重拷它）
                putBackFeedRow(p, restore: true)
                // 文章回到书架；废纸篓里那一条标成「没删成，文章还在」，放回时不再写一份
                if let i = trash.firstIndex(where: { $0.path == p && $0.deleteTaskID == id }) {
                    trash[i].deleteFailed = true
                    persistTrash()
                }
            }
        }
    }

    // MARK: 手机上的废纸篓（PhoneTrash）

    nonisolated private static var trashURL: URL { Fixture.support(URL.applicationSupportDirectory).appending(path: "phone-trash.json") }

    /// 读废纸篓时出的问题（坏了的文件挪到了一边），设置页的废纸篓、同步状态里显示
    nonisolated(unsafe) static var trashProblem: String?

    private(set) var trash: [PhoneTrash.Item] = Vault.loadTrash()

    nonisolated private static func writeTrash(_ items: [PhoneTrash.Item]) throws {
        try FileManager.default.createDirectory(at: Fixture.support(URL.applicationSupportDirectory), withIntermediateDirectories: true)
        try JSONEncoder().encode(items).write(to: trashURL, options: .atomic)
    }

    /// 图片这类不是文字的废纸篓条目，文件放在这里（<id>/<原文件名>），不在笔记库里，同步不碰
    nonisolated static var trashFilesURL: URL { Fixture.support(URL.applicationSupportDirectory).appending(path: "phone-trash-files", directoryHint: .isDirectory) }

    private func persistTrash() {
        do { try Self.writeTrash(trash) } catch { lastError = "手机废纸篓存不上：\(error.localizedDescription)" }
    }

    /// 读不出来：不拿空表盖掉，挪到一边（里面是删掉的文章），同 pending-edits.json
    nonisolated private static func loadTrash() -> [PhoneTrash.Item] {
        guard let data = try? Data(contentsOf: trashURL) else { return [] }
        if let items = try? JSONDecoder().decode([PhoneTrash.Item].self, from: data) { return items }
        let bad = trashURL.deletingLastPathComponent().appending(path: "phone-trash.json.bad-\(Int(Date().timeIntervalSince1970))")
        try? FileManager.default.moveItem(at: trashURL, to: bad)
        trashProblem = "手机废纸篓的记录文件坏了，读不出来。App 已把它单独收起来，里面的文章没有丢，但废纸篓里暂时看不到它们。（收起来的文件：\(bad.lastPathComponent)）"
        return []
    }

    /// 上一次要自动清除时没取到网络时间（没联网）：废纸篓页顶上说一句
    private(set) var trashOffline = false

    /// 删掉满 720 小时的彻底清掉（App 启动、每次同步后），顺手再查一遍还没清的图片。
    /// 先取一次网络时间（NetClock，10 分钟内取过就用缓存）：取不到不清，等下次联网；
    /// 没核对过删除时刻的条目先跟网络时间核对一遍（PhoneTrash.reconciled）
    func purgeTrash() {
        Task {
            let net = await NetClock.shared.now()
            trashOffline = net == nil
            if let net {
                let device = Date()
                let fixed = trash.map { PhoneTrash.reconciled($0, deviceNow: device, networkNow: net) }
                if fixed != trash { trash = fixed; persistTrash() }
                let old = trash.filter { PhoneTrash.purgeable($0, deviceNow: device, networkNow: net) }
                if !old.isEmpty { erase(old) }
            }
            await retryPurgeResubmit()
            await runImagePurge()
        }
    }

    /// 彻底删除一条；id 为 nil 是清空废纸篓
    func eraseTrash(_ id: String?) {
        erase(id.map { i in trash.filter { $0.id == i } } ?? trash)
        Task { await runImagePurge() }
    }

    /// 彻底删除的几条：从废纸篓去掉；它们引用的图片记进待清单（存着，重启不丢），由 runImagePurge 判断能不能删；
    /// 再交个任务给电脑，电脑自己查一遍引用，把没人用的图移进 macOS 的废纸篓（core/remote_tasks.purge_images）
    private func erase(_ items: [PhoneTrash.Item]) {
        let ids = Set(items.map(\.id))
        trash = trash.filter { !ids.contains($0.id) }
        persistTrash()
        for item in items where item.file != nil {   // 废纸篓文件夹里的那份文件（图片）也彻底删掉
            try? FileManager.default.removeItem(at: Self.trashFilesURL.appending(path: item.id, directoryHint: .isDirectory))
        }
        // 没删成、文章还在的：图片不动；在别的设备上删掉的：手机上的图照常判断，电脑上的图由删掉它的那台设备释放
        for item in items where !item.deleteFailed {
            let images = Array(Set(Markdown.parse(item.content).compactMap { b -> String? in
                if case .image(_, let src) = b { return PhoneTrash.imagePath(src: src, docPath: item.path) }
                return nil
            })).sorted()
            // 论文文件头 pdf: 指向的原件只在这台手机上（在 generatedPending 里，电脑没有）：一起记进待清单，
            // 还有别的文档提到它就不删（runImagePurge 照图片的办法查）。电脑上有副本的不在这里管，也不交给电脑
            if let pdf = Clips.frontmatter(item.content)["pdf"], let p = PhoneTrash.imagePath(src: pdf, docPath: item.path),
               p.hasSuffix(".pdf"), generatedPending.contains(p), FileManager.default.fileExists(atPath: fileURL(p).path) {
                imagePurgeQueue = Array(Set(imagePurgeQueue + [p])).sorted()
            }
            guard !images.isEmpty else { continue }
            imagePurgeQueue = Array(Set(imagePurgeQueue + images)).sorted()
            guard ElsewhereDeleted.sendsPurge(deleteFailed: item.deleteFailed, elsewhere: item.elsewhere) else { continue }
            let spec = (title: "彻底删除\(item.kind)的图片：\(item.title)",
                        task: ["type": "purge_images", "path": item.path, "images": images,
                               "edited_at": Int64(Date().timeIntervalSince1970 * 1000)] as [String: Any])
            Task { await submitPurge(spec) }
        }
    }

    /// 交 purge_images 给电脑。交不出去（发件箱写不进）就记进待重交（存着，重启不丢），下次 purgeTrash 再交，不丢
    private func submitPurge(_ spec: (title: String, task: [String: Any])) async {
        do { _ = try await submitTask(spec) } catch {
            lastError = "释放图片的任务没交出去，稍后自动重试：\(error.localizedDescription)"
            let obj: [String: Any] = ["title": spec.title, "task": spec.task]
            if let d = try? JSONSerialization.data(withJSONObject: obj), let t = String(data: d, encoding: .utf8) {
                purgeResubmit.append(t)
            }
        }
    }

    /// 没交出去的 purge_images 任务（JSON 文本：{title, task}）
    private(set) var purgeResubmit: [String] = UserDefaults.standard.stringArray(forKey: "trash.purgeResubmit") ?? [] {
        didSet { UserDefaults.standard.set(purgeResubmit, forKey: "trash.purgeResubmit") }
    }

    private func retryPurgeResubmit() async {
        let pending = purgeResubmit
        guard !pending.isEmpty else { return }
        purgeResubmit = []
        for t in pending {
            guard let d = t.data(using: .utf8), let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
                  let title = o["title"] as? String, let task = o["task"] as? [String: Any] else { continue }
            await submitPurge((title: title, task: task))
        }
    }

    /// 等着判断能不能删的图片（手机本地的）
    private(set) var imagePurgeQueue: [String] = UserDefaults.standard.stringArray(forKey: "trash.purgeImages") ?? [] {
        didSet { UserDefaults.standard.set(imagePurgeQueue, forKey: "trash.purgeImages") }
    }

    /// 正在查待清的图片；查的时候又有人要查（又彻底删了一条）：这一轮完了再查一轮
    private var purgingImages = false
    private var purgeImagesAgain = false

    /// 查图片有没有人用时要读的文档：路径、同步来的版本、下没下载。查完再对一遍，中间变了这一轮就不删
    private func purgeDocs() -> [PurgeDoc] {
        tree.keys.filter { $0.hasSuffix(".md") || $0.hasSuffix(".canvas") }.sorted()
            .map { PurgeDoc(path: $0, sha: tree[$0]?.sha ?? "", downloaded: isDownloaded($0), lazy: isLazy($0)) }
    }

    /// lazy：整理稿、字幕稿（transcripts/、speech/），默认不下到手机，点开才下（isLazy）
    private struct PurgeDoc: Equatable, Sendable { let path: String, sha: String, downloaded: Bool, lazy: Bool }

    /// 不在笔记库文件里的文字：废纸篓里别的条目、待确认的修改、发件箱里没交的存
    private func purgeExtra() -> [String] {
        trash.map(\.content) + pending.values.map(\.content)
            + Outbox.items().filter { $0.task["type"] as? String == "save" }.compactMap { $0.task["content"] as? String }
    }

    /// 待清的图片里，确实没人用的删掉（PhoneTrash.orphans 的规则）：正在同步、或者有哪篇文档读不出来、没下载完，这一轮都不做，等下次。
    /// 读文档、找文件名都在后台线程上做（PhoneTrash.OrphanScan）：在主线程上做，库大了要卡几十秒，会被系统杀掉。
    /// 查的这一阵里别的事照常能做，所以查完再对一遍：同步过、文档有增减或换了版本，这一轮不删；
    /// 这一阵里放回原处的、新改的（都在废纸篓、待确认的修改、发件箱里）再找一遍，有人用的不删
    func runImagePurge() async {
        guard !imagePurgeQueue.isEmpty, !syncing else { return }
        if purgingImages { purgeImagesAgain = true; return }
        purgingImages = true
        await purgeImagesOnce()
        purgingImages = false
        if purgeImagesAgain {
            purgeImagesAgain = false
            await runImagePurge()
        }
    }

    private func purgeImagesOnce() async {
        let queue = imagePurgeQueue, root = Self.root, docs = purgeDocs(), extra = purgeExtra()
        // 不是 UTF-8 的按字节找；没下载、读不了的：在 Spark/、output/ 下的这一轮不删，别处的跳过（同电脑）
        let found = await Task.detached(priority: .utility) { () -> [String]? in
            var scan = PhoneTrash.OrphanScan(candidates: queue)
            for t in extra { scan.see(text: t) }
            for doc in docs where !scan.done {
                // 没下到手机的整理稿、字幕稿跳过，不算「读不出来」：它们默认就不下（几千篇），算进去每一轮都中止，待清的图永远清不掉。
                // 只跳过没下载的；已经下到手机的照样查。电脑那边删图前自己查全库（remote_tasks.purge_images），这里删的只是手机上这一份
                if doc.lazy && !doc.downloaded { continue }
                guard doc.downloaded, let data = try? Data(contentsOf: root.appending(path: doc.path, directoryHint: .notDirectory)) else {
                    if doc.path.hasPrefix(Library.sparkDir) || doc.path.hasPrefix(Library.reportsDir) { return nil }
                    continue
                }
                scan.see(file: data)
            }
            return scan.orphans
        }.value
        guard let found, !syncing, purgeDocs() == docs else { return }
        var recheck = PhoneTrash.OrphanScan(candidates: found)
        for t in purgeExtra() { recheck.see(text: t) }
        let gone = recheck.orphans
        for p in gone {
            try? FileManager.default.removeItem(at: fileURL(p))
            local[p] = nil
            generatedPending.remove(p)   // 只在手机上的论文 PDF 清掉以后，不再当成「还没交给电脑」的
        }
        // 还有人用的不删，也不再等（以后那篇也删了，会再记进来）
        imagePurgeQueue = imagePurgeQueue.filter { !queue.contains($0) }
        if !gone.isEmpty { saveState() }
    }

    /// 放回原处。原路径被占了就换个名字放回，返回实际放回的路径。
    /// 一律交一个带 restore 的存，带上删的时候的待确认记录（bases、new，电脑照常判同一版还是冲突，冲突时手机上照常提醒），
    /// 和要取消的删除（cancels：删除晚到也不执行；已经执行了，restore 的存把文件建回来）。删除还在发件箱里的顺手撤掉。
    /// 电脑没删成（文章还在）的：只把这一条拿掉，不写文件
    @discardableResult
    func restore(_ item: PhoneTrash.Item) async throws -> String {
        if let file = item.file { return try restoreStoredFile(item, file: file) }
        // 电脑没删成、文章还在：删的时候没有没交的修改，只把这一条拿掉；有的话照常装回去交给电脑（放回原处，不换名字）
        if item.deleteFailed && !PhoneTrash.hasUnsent(item) {
            trash = PhoneTrash.removing(trash, id: item.id)
            persistTrash()
            return item.path
        }
        // 电脑没删成的：书架上这篇后来又改过，就换个名字另存，不盖掉书架上那一版（PhoneTrash.restoreTarget）
        let target = PhoneTrash.restoreTarget(item, shelfText: item.deleteFailed ? localText(item.path) : nil,
                                              hasPending: item.deleteFailed && pending[item.path] != nil) { p in
            (p != item.path || self.deletedTasks[p] == nil) && self.exists(p)
        }.path
        if !item.deleteTaskID.isEmpty, !item.deleteTaskID.hasPrefix("gh:"), cableTaskResults()[item.deleteTaskID] == nil {
            Outbox.remove(item.deleteTaskID)
            if serverResults()[item.deleteTaskID] == nil { ServerSync.drop(item.deleteTaskID) }   // 服务端离线队列里还没交的删除
        }
        deletedTasks[item.path] = nil
        let now = Int64(Date().timeIntervalSince1970 * 1000)
        let rec = PhoneTrash.restoredRecord(item, target: target, now: now)
        if rec.bases.isEmpty { try addGenerated(path: target, text: item.content) } else { try writeEdited(path: target, text: item.content) }
        setPending(target, rec)
        trash = PhoneTrash.removing(trash, id: item.id)
        persistTrash()
        // 信息文章：处理记录里标成删掉的那一行恢复（同电脑 core/feed_ledger.revive），书架上重新列出来
        if PathRules.isFeedArticle(item.path) { reviveFeedRow(item.path, target: target) }
        rebuildLibrary()
        rewriteClipIndex(target)
        exportPaperPDFs()   // 放回的是论文：「文件」App 里再拷一份
        var spec = pendingTask(target, rec)
        spec.title = "放回原处：\(item.title)"
        spec.task["restore"] = true
        // 信息文章换了名字放回：告诉电脑原来的名字，电脑按它找到标着删掉了的那一行、恢复成新名字（remote_tasks._revive_feed_row）
        if target != item.path, PathRules.isFeedArticle(item.path) { spec.task["restored_from"] = item.path }
        if !item.deleteKey.isEmpty { spec.task["cancels"] = [item.deleteKey] }
        let (_, id) = try await submitTaskWithID(spec)
        if pending[target]?.editedAt == rec.editedAt { setPending(target, PendingEdits.submitted(rec, taskID: id)) }
        return target
    }

    /// 图片这类文件的放回原处：废纸篓文件夹里那份移回原路径（被占了换个名字，不盖别人的），记成手机上新放的（addGenerated，
    /// 剪藏图片照常走现有的交给电脑的办法），条目和废纸篓文件夹里的目录去掉。没有给电脑的存任务：图片不是文字
    private func restoreStoredFile(_ item: PhoneTrash.Item, file: String) throws -> String {
        let src = Self.trashFilesURL.appending(path: file, directoryHint: .notDirectory)
        let data = try Data(contentsOf: src)
        let target = PhoneTrash.restorePath(item.path) { self.exists($0) }
        try addGenerated(path: target, data: data)   // 先写进笔记库；写不成就抛错，废纸篓里的还在
        trash = PhoneTrash.removing(trash, id: item.id)
        persistTrash()
        try? FileManager.default.removeItem(at: src.deletingLastPathComponent())
        return target
    }

    private func keepGenerated(_ newTree: inout [String: TreeItem]) {
        dropDeleted(&newTree)
        var released: Set<String> = []
        // 交过 images 任务的图：任务结束了、电脑上已经没有那篇文章（ArticleImages.settled）的不再等，同步时按「电脑上没有」清掉
        let tree0 = newTree
        let s = ArticleImages.settled(tasks: imageTasks.compactMapValues { v in v.first.map { ($0, Array(v.dropFirst())) } },
                                      state: { self.taskStatus($0).state }, onComputer: { tree0[$0] != nil })
        if !s.finished.isEmpty { imageTasks = imageTasks.filter { !s.finished.contains($0.key) } }
        released.formUnion(s.release.intersection(generatedPending))
        for p in generatedPending where !released.contains(p) {
            let inTree = newTree[p] != nil
            let onPhone = !inTree && FileManager.default.fileExists(atPath: fileURL(p).path)
            let hasCopy = !inTree && !onPhone && pdfCopyExists(p)
            switch PDFOutbox.release(path: p, inTree: inTree, onPhone: onPhone, hasCopy: hasCopy) {
            case .release:
                released.insert(p)      // 电脑上已经有了（或者手机上的已经没了）
            case .restore:
                restorePDFFromOutbox(p)   // 待交的论文 PDF 原件没了、发件箱里的副本还在：拷回去，不放手
                newTree[p] = TreeItem(path: p, sha: local[p] ?? "local", size: 0)
            case .keep:
                newTree[p] = TreeItem(path: p, sha: local[p] ?? "local", size: 0)
            }
        }
        if !released.isEmpty {
            generatedPending.subtract(released)   // 一次改完：发件箱只对账一次
            if !linkPDFs.isDisjoint(with: released) { linkPDFs.subtract(released) }
        }
    }

    /// 重写一篇剪藏式文档所在文件夹的索引.md（剪藏或论文，另一个文件夹的不动）；不是剪藏式文档什么也不做
    func rewriteClipIndex(_ path: String) {
        guard let folder = PathRules.clipFolderOf(path) else { return }
        try? addGenerated(path: Clips.indexPath(folder), text: Clips.renderIndex(ClipProcessor.shared.clipMetas(self, folder: folder), folder: folder))
    }

    // MARK: 电脑上改过名的剪藏（tools/migrate_times.py 按发表日期改名）

    /// Spark/剪藏/.renames.json（和 Spark/论文/.renames.json）里的 renames（旧路径 → 新路径），a→b→c 顺着找到最后的名字。
    /// 早先的版本整个文件就是 {旧: 新}
    nonisolated static func clipRenames() -> [String: String] {
        var table: [String: String] = [:]
        for folder in PathRules.clipFolders {
            guard let data = try? Data(contentsOf: root.appending(path: "\(folder)/.renames.json")),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { continue }
            let raw = obj["renames"] as? [String: Any] ?? (obj["rewritten"] == nil ? obj : [:])
            // 只收这个文件夹里改名的条目（同电脑 clips.renamed：新旧名要在同一个剪藏式文件夹里），
            // 免得一份记录里别的文件夹的键把另一份的盖掉、或者把链接到别的文件夹去
            let own = raw.compactMapValues { $0 as? String }
                .filter { PathRules.clipFolderOf($0.key) == folder && PathRules.clipFolderOf($0.value) == folder }
            table.merge(own) { mine, _ in mine }
        }
        var out: [String: String] = [:]
        for old in table.keys {
            var cur = old, seen: Set<String> = [old]
            while let next = table[cur], !seen.contains(next) { cur = next; seen.insert(next) }
            if cur != old { out[old] = cur }
        }
        return out
    }

    /// 已经换过的改名记录（「旧\t新」），每条只换一次
    private var appliedRenames: Set<String> = Set(UserDefaults.standard.stringArray(forKey: "vault.renamesApplied") ?? []) {
        didSet { UserDefaults.standard.set(Array(appliedRenames).sorted(), forKey: "vault.renamesApplied") }
    }

    /// 同步之后：手机上按路径记的东西跟着换成新名字——发件箱里还没交的存、删，手机上删了还没到电脑的。
    /// 手机上生成、还没到电脑的旧路径不再留着（电脑上已经是新名字那篇，留着书架上就出两份）。computer：电脑那边有的文件
    private func applyClipRenames(_ newTree: inout [String: TreeItem], computer: Set<String>) {
        let all = Self.clipRenames()
        guard !all.isEmpty else { return }
        // 还没确认的修改、发件箱里的存和删：每次都对一遍（改名记录早就见过，之后才放进来的旧名字也换掉）
        let moved = PendingEdits.retarget(pending, renames: all)
        if moved != pending { pending = moved }
        Self.retargetOutbox(all)
        let map = all.filter { !appliedRenames.contains("\($0.key)\t\($0.value)") }
        guard !map.isEmpty else { return }
        for (old, new) in map {
            if generatedPending.contains(old) {
                generatedPending.remove(old)
                if !computer.contains(old) { newTree[old] = nil }
            }
            if let id = deletedTasks[old] {
                deletedTasks[old] = nil
                deletedTasks[new] = id
                newTree[new] = nil
            }
        }
        appliedRenames.formUnion(map.map { "\($0.key)\t\($0.value)" })
    }

    // MARK: 笔记库搬家（分层，docs/笔记库分层方案.md §3）

    nonisolated private static var movesURL: URL { Fixture.support(URL.applicationSupportDirectory).appending(path: "vault-moves.json") }

    /// 别名表：电脑服务端给的（存在 App 自己的 vault-moves.json）和 GitHub 镜像里的（Spark/.moves.json）合起来。没搬过家是空表。
    /// 别名表一直留着、不过期：服务端后来的文件树里没有 moves 也不清
    nonisolated static func storedMoves() -> VaultMoves {
        let state = VaultMoves.parse(data: try? Data(contentsOf: movesURL))
        let mirror = VaultMoves.parse(data: try? Data(contentsOf: root.appending(path: VaultMoves.mirrorPath)))
        return state.merged(with: mirror)
    }

    /// 服务端文件树里带来的别名表记下来（跟已有的合起来）；空表、没变化不写
    nonisolated private static func rememberMoves(_ fresh: VaultMoves) {
        guard !fresh.isEmpty else { return }
        let have = VaultMoves.parse(data: try? Data(contentsOf: movesURL))
        let merged = have.merged(with: fresh)
        guard merged != have, let data = try? JSONSerialization.data(withJSONObject: merged.json, options: [.sortedKeys, .withoutEscapingSlashes]) else { return }
        try? FileManager.default.createDirectory(at: Fixture.support(URL.applicationSupportDirectory), withIntermediateDirectories: true)
        try? data.write(to: movesURL, options: .atomic)
    }

    /// 笔记库搬过家（别名表非空）：手机上按旧路径记的东西换成新路径。每次同步都对一遍（已经换过的不会再动，没有表时什么都不做）：
    /// 本地文件、待确认的修改、发件箱和服务端离线队列里还没交的存删、手机上新写还没到电脑的、手机上删了还没到电脑的、
    /// 待补回处理记录的行。进了废纸篓前缀的不动。返回：已经复制到新路径的旧路径（removeGone 可以放心清，不算「少了一大批」）
    @discardableResult
    private func applyMoves(_ moves: VaultMoves, newTree: [String: TreeItem]) -> Set<String> {
        guard !moves.isEmpty else { return [] }
        var known = Set(local.keys).union(pending.keys).union(generatedPending).union(deletedTasks.keys).union(saveKeys.keys)
        known.formUnion(Outbox.items().compactMap { $0.task["path"] as? String })
        known.formUnion(ServerSync.queuedPaths())
        let renames = moves.renames(of: known, safe: ServerSyncCore.safePath)
        let carried = carryPaths(renames, newTree: newTree, rewritten: moves.rewritten)
        // 待补回处理记录的行：按文件夹记的，换成新文件夹（旧文件夹的行并进去，不留着：留着 mergePendingRows 会把旧文件夹写回来）
        var folders: [String: String] = [:]
        for f in pendingRows.keys {
            let n = moves.resolve(f)
            if n != f, ServerSyncCore.safePath(n), !moves.isTrashed(f) { folders[f] = n }
        }
        retargetRows(folders)
        return carried
    }

    /// 手机上按路径记的东西换成新路径（别名表、电脑回的 actual_path 共用）。renames：旧路径 → 新路径。
    /// 本地文件是复制过去的（不挪、不删旧的）；新路径下已经有文件的不盖。待确认记录、发件箱、服务端队列、
    /// 手机新写的、手机上删的、存的标识都换到新路径。返回复制好（新路径下有文件）的旧路径
    @discardableResult
    private func carryPaths(_ renames: [String: String], newTree: [String: TreeItem],
                            rewritten: [String: VaultMoves.Rewrite] = [:]) -> Set<String> {
        guard !renames.isEmpty else { return [] }
        let carried = VaultMoves.carryFiles(renames, in: Self.root, local: &local)
        let fm = FileManager.default
        // 旧文件不在手机上的（只有记录，比如待确认的修改内容在记录里）也要换
        let done = renames.filter { carried.contains($0.key) || !fm.fileExists(atPath: fileURL($0.key).path) }
        // 待确认的修改：挪到新路径。搬家时改写过的文件，起点那一版（改写前）电脑认作同一版，再带上改写后的指纹；
        // 文件树里的版本是改写后的：不算「电脑又改过」
        let moved = PendingEdits.retarget(pending, renames: done)
        if moved != pending {
            pending = VaultMoves.adopt(moved, moved: Set(done.values), rewritten: rewritten, treeSHA: { newTree[$0]?.sha })
        }
        Self.retargetOutbox(done)
        ServerSync.retarget(done)
        // 手机上新写、还没到电脑的：换成新路径（旧的不留着，不然书架上又冒出旧文件夹）
        var gen = generatedPending
        for (old, new) in done where gen.contains(old) { gen.remove(old); gen.insert(new) }
        if gen != generatedPending { generatedPending = gen }
        var del = deletedTasks
        for (old, new) in done { if let id = del[old] { del[old] = nil; if del[new] == nil { del[new] = id } } }
        if del != deletedTasks { deletedTasks = del }
        var keys = saveKeys
        for (old, new) in done { if let k = keys[old] { keys[old] = nil; keys[new] = Array(((keys[new] ?? []) + k).suffix(16)) } }
        if keys != saveKeys { saveKeys = keys }
        return carried
    }

    /// 待补回处理记录的行（pending-rows.json，按文件夹记）：文件夹换成新的，同一个新文件夹下的行并在一起
    private func retargetRows(_ folders: [String: String]) {
        guard !folders.isEmpty else { return }
        var all = pendingRows
        for (old, new) in folders.sorted(by: { $0.key < $1.key }) {
            guard let rows = all[old] as? [String: Any] else { continue }
            var into = all[new] as? [String: Any] ?? [:]
            for (k, v) in rows where into[k] == nil { into[k] = v }
            all[new] = into
            all[old] = nil
        }
        pendingRows = all
    }

    /// 电脑回的 track_item、episode_item 结果里带 actual_path（电脑按取名规则、别名表把这一期放进了另一个文件夹）：
    /// 手机上这个文件夹里的文件、待补回的行换到电脑实际写的文件夹。每个结果只换一次
    private func applyActualFolders() {
        let fm = FileManager.default
        for (id, row) in serverResults() where !actualApplied.contains(id) {
            guard row["state"] as? String == "done", let actual = row["actual_path"] as? String,
                  let queued = row["path"] as? String, let type = row["type"] as? String,
                  ["track_item", "episode_item"].contains(type), ServerSyncCore.safePath(actual) else { continue }
            markActualApplied(id)
            let old = type == "episode_item" ? queued : (queued as NSString).deletingLastPathComponent
            guard old != actual, !old.isEmpty else { continue }
            var renames: [String: String] = [:]
            for p in local.keys where p.hasPrefix(old + "/") && fm.fileExists(atPath: fileURL(p).path) { renames[p] = actual + String(p.dropFirst(old.count)) }
            carryPaths(renames, newTree: tree)
            retargetRows([old: actual])
        }
    }

    /// 已经按 actual_path 换过的任务（队列 id）。留最近记的 400 个：按记下的先后排，满了丢最早的。
    /// 存成数组、最新的在最后；老版存的是排过序的数组，照样能读（顺序当成先后，最多乱丢一次）
    @ObservationIgnored private var actualAppliedOrder: [String] = {
        var seen = Set<String>()
        return (UserDefaults.standard.stringArray(forKey: "vault.actualApplied") ?? []).filter { seen.insert($0).inserted }
    }()
    @ObservationIgnored private var actualApplied: Set<String> = Set((UserDefaults.standard.stringArray(forKey: "vault.actualApplied") ?? []))
    private func markActualApplied(_ id: String) {
        guard actualApplied.insert(id).inserted else { return }
        actualAppliedOrder = PathRules.trimNewest(actualAppliedOrder + [id], keep: 400)
        actualApplied = Set(actualAppliedOrder)
        UserDefaults.standard.set(actualAppliedOrder, forKey: "vault.actualApplied")
    }

    /// 同步回来的待确认修改里，电脑说实际写在别的路径（actual_path）的：记录、手机上的文件换到那个路径
    private func applyActualPaths(_ newTree: inout [String: TreeItem], status: (String) -> PendingEdits.Last) {
        var renames: [String: String] = [:]
        for (path, r) in pending {
            guard let a = r.taskIDs.compactMap({ status($0).actualPath }).last, a != path, ServerSyncCore.safePath(a) else { continue }
            renames[path] = a
        }
        guard !renames.isEmpty else { return }
        carryPaths(renames, newTree: newTree)
        for (old, new) in renames where newTree[old]?.sha == "local" {
            newTree[old] = nil
            if newTree[new] == nil, let r = pending[new] { newTree[new] = TreeItem(path: new, sha: "local", size: r.content.utf8.count) }
        }
    }

    // MARK: 手机上改过、还没确认电脑收下的（规则见 PendingEdits）

    nonisolated private static var pendingURL: URL { Fixture.support(URL.applicationSupportDirectory).appending(path: "pending-edits.json") }

    /// 读待确认记录时出的问题（坏了的文件挪到了一边），同步状态里显示
    nonisolated(unsafe) static var pendingProblem: String?

    nonisolated private static func loadPending() -> [String: PendingEdits.Record] {
        guard let data = try? Data(contentsOf: pendingURL) else { return [:] }
        if let obj = try? JSONDecoder().decode([String: PendingEdits.Record].self, from: data) { return obj }
        // 读不出来：不拿空表盖掉，挪到一边（里面是手机上还没确认的修改）
        let bad = pendingURL.deletingLastPathComponent()
            .appending(path: "pending-edits.json.bad-\(Int(Date().timeIntervalSince1970))")
        try? FileManager.default.moveItem(at: pendingURL, to: bad)
        pendingProblem = "手机上「待确认的修改」记录文件坏了，读不出来。App 已把它单独收起来，里面的修改没有丢，但这次不再自动保护。（收起来的文件：\(bad.lastPathComponent)）"
        return [:]
    }

    /// 每篇一条，存在 App 自己的 Application Support 里（不在电脑会整个盖掉的笔记库文件夹里），整个文件原子写
    private(set) var pending: [String: PendingEdits.Record] = Vault.loadPending() {
        didSet {
            do {
                try FileManager.default.createDirectory(at: Fixture.support(URL.applicationSupportDirectory), withIntermediateDirectories: true)
                try JSONEncoder().encode(pending).write(to: Self.pendingURL, options: .atomic)
            } catch {
                lastError = "待确认的修改存不上：\(error.localizedDescription)"
            }
        }
    }

    func setPending(_ path: String, _ record: PendingEdits.Record?) { pending[path] = record }

    /// 阅读页上的一行提醒：手机上这一版没进电脑。按电脑说的原因写
    func pendingNotice(_ path: String) -> String? {
        guard let r = pending[path] else {
            if strandedPaths.contains(path) {
                return "这篇在别的设备上删掉了，电脑上已经没有；手机上这一版电脑没见过，没交过去。要留着就复制一份，或者删掉。"
            }
            if legacyGonePaths.contains(path) {
                return "这篇是手机上新存的，旧版 App 交给电脑时把它当成了「改电脑上已有的一篇」，电脑上没有，就没存进去。现在只在手机上有。"
            }
            return nil
        }
        // 失败的是之前的一次修改，后来的修改已经交了：说清楚那一份去哪了
        if r.state == "conflict", r.failedEarlier {
            return ["conflict", "taken"].contains(r.failKind ?? "")
                ? "手机上之前的一次修改没被电脑收下（电脑上那时已经是别的版本），那一份另存在电脑上的 note-conflicts 文件夹里，需要的话从那里拷回来。后来的修改已经交给电脑。"
                : "手机上之前的一次修改没被电脑收下，电脑上没有另存那一份。后来的修改已经交给电脑。"
        }
        switch (r.state, r.failKind) {
        case ("conflict", "conflict"?), ("conflict", "taken"?):
            return "这篇在电脑上也改过，手机上这一版没有合并进去，电脑上另存了一份手机这一版（在 note-conflicts 文件夹里）。现在显示的是手机上这一版。"
        case ("conflict", "gone"?), ("gone", _):
            return "电脑上已经没有这篇了（删了或改了名），手机上这一版没存进去。现在显示的是手机上这一版；放弃的话这一版就没了，先拷贝一份。"
        case ("conflict", _):
            return "电脑收不了手机上这一版（比如文章太长、内容不合规），电脑上没有存这一版。现在显示的是手机上这一版；放弃的话这一版就没了，先拷贝一份。"
        default:
            return nil
        }
    }

    /// 冲突的提醒在阅读页上显示出来了：记下，用户再改时才不再带上报过失败的任务（PendingEdits.edited）
    func notePendingShown(_ path: String) {
        guard var r = pending[path], r.state == "conflict", !r.noticed else { return }
        r.noticed = true
        setPending(path, r)
    }

    /// 这篇为什么只在手机上（PendingEdits.Stuck）
    func stuck(_ path: String) -> PendingEdits.Stuck {
        PendingEdits.stuck(record: pending[path], stranded: strandedPaths.contains(path), legacyGone: legacyGonePaths.contains(path))
    }

    /// 交给电脑的 images 任务：{任务 id: [文章路径, 图片键…]}。任务结束后按 ArticleImages.settled 决定图片放不放手
    private(set) var imageTasks: [String: [String]] = UserDefaults.standard.dictionary(forKey: "vault.imageTasks") as? [String: [String]] ?? [:] {
        didSet { UserDefaults.standard.set(imageTasks, forKey: "vault.imageTasks") }
    }

    func noteImageTask(_ id: String, article: String, keys: [String]) {
        imageTasks[id] = [article] + keys.sorted()
    }

    /// 能当成新的一篇重新交给电脑的路径：剪藏式文档、随手记、信息文章（电脑只在没有这个文件时建，有了不覆盖）
    static func resendable(_ path: String) -> Bool { Clips.isClip(path) || Jottings.isJotting(path) || PathRules.isFeedArticle(path) }

    /// 阅读页上给不给「重新交给电脑」
    func canResend(_ path: String) -> Bool {
        PendingEdits.canResend(stuck(path), newDocPath: Self.resendable(path))
    }

    /// 重新交给电脑（只在用户点了才做，不自动重交：有的「电脑上没有」是用户在别的设备上故意删的）。
    /// 手机上这一版当成新的一篇交：不带 bases、带 new 和 restore（PendingEdits.resent）。电脑上这个路径有墓碑就清掉照建；
    /// 已经有内容不同的一篇不覆盖，判冲突，手机这一版存进电脑的 note-conflicts，手机上照常提醒。
    /// 交不出去就抛错：待确认记录、发件箱都不动，手机上这一版还在
    @discardableResult
    func resendToMac(_ path: String) async throws -> Route {
        let kind = stuck(path)
        guard PendingEdits.canResend(kind, newDocPath: Self.resendable(path)) else {
            throw SparkError("这篇现在不用重新交给电脑")
        }
        guard let content = localText(path) else { throw SparkError("手机上读不到这一版，没交") }
        let previous = pending[path]
        // 旧版交的那个失败的存（legacyGone）：原图地址接过来；交成以后从发件箱拿掉（电脑不会再跑它，留着这篇就一直算「没交出去」）
        let results = cableTaskResults()
        let failedSaves = Outbox.items().filter {
            $0.task["type"] as? String == "save" && $0.task["path"] as? String == path && results[$0.id]?["state"] as? String == "failed"
        }
        var images: [String: String] = [:]
        for item in failedSaves { for (k, v) in item.task["images"] as? [String: String] ?? [:] where images[k] == nil { images[k] = v } }
        let rec = PendingEdits.resent(content: content, previous: previous, images: Clips.isClip(path) ? images : [:],
                                      now: Int64(Date().timeIntervalSince1970 * 1000))
        var spec = pendingTask(path, rec)
        spec.title = "重新交给电脑：\((path as NSString).lastPathComponent)"
        let (route, id) = try await submitTaskWithID(spec)
        // 交出去了：换上新记录（之前报过失败的任务不再带），本地文件是这一版、按手机上新建的保护着
        if (try? addGenerated(path: path, text: content)) == nil { local[path] = "local" }
        setPending(path, PendingEdits.submitted(rec, taskID: id))
        for item in failedSaves { Outbox.remove(item.id) }
        strandedPaths.remove(path)
        legacyGonePaths.remove(path)
        saveState()
        rebuildLibrary()
        return route
    }

    /// 不要手机上这一版了：看电脑上的（只在用户点了才做）
    func dismissPending(_ path: String) {
        setPending(path, nil)
        rebuildLibrary()
    }

    /// 告诉电脑哪些任务的结果这台手机用不着了：写进 App Group 的 readlog/task-release.json，电脑下次同步时拉走，
    /// 把它那边的记录删掉（不然电脑的任务记录只增不减，每次同步都把全部任务的状态推过来）。
    /// 还指着的不放：待确认的修改要拿结果认出「电脑收下了 / 没收」，删除任务要等电脑删完，发件箱里的电脑还没收或没成功
    private func writeTaskRelease(_ results: [String: [String: Any]], inOutbox: Set<String>) {
        guard let dir = ReadLog.fileURL?.deletingLastPathComponent() else { return }
        let needed = inOutbox.union(pending.values.flatMap(\.taskIDs)).union(deletedTasks.values).union(trash.map(\.deleteTaskID))
            .union(imageTasks.keys)
        let ids = PendingEdits.released(states: results.compactMapValues { $0["state"] as? String },
                                        types: results.compactMapValues { $0["type"] as? String }, syncTypes: Outbox.syncTypes,
                                        hidden: Set(UserDefaults.standard.stringArray(forKey: "tasks.hidden") ?? []),   // 任务页清掉的（TasksView）
                                        needed: needed)
        let obj: [String: Any] = ["version": 1, "released": ids]
        if let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]) {
            try? data.write(to: dir.appending(path: "task-release.json"), options: .atomic)
        }
    }

    /// 改电脑上已有的一篇：写本地文件，书架马上看到；不算「手机上新建的」（保护靠待确认记录，见 unsentPaths）
    func writeEdited(path: String, text: String) throws {
        try write(Data(text.utf8), to: path)
        local[path] = "local"
        if tree[path] == nil { tree[path] = TreeItem(path: path, sha: "local", size: text.utf8.count) }
        saveState()
        rebuildLibrary()
    }

    /// 待确认的修改交给电脑的任务（saveEdited、再交一次都用）
    func pendingTask(_ path: String, _ r: PendingEdits.Record, images: [String: String] = [:]) -> (title: String, task: [String: Any]) {
        var task: [String: Any] = ["type": "save", "path": path, "content": r.content, "replace": true, "edited_at": r.editedAt]
        if PathRules.isArticle(path) { task["images"] = images.merging(r.images) { mine, _ in mine } }   // 记录里存着的原图地址也带上（剪藏、论文、信息文章）
        task.merge(PendingEdits.taskFields(r, review: PathRules.inReviewsDir(path))) { _, new in new }
        return (title: "更新笔记库：\((path as NSString).lastPathComponent)", task: task)
    }

    /// 正在再交的（同步时常常对账，别重复交）
    private var resubmitting: Set<String> = []

    /// 根本没交出去的修改（交任务时出错）：bases、editedAt 不变，再交一次
    private func resubmit(_ path: String) {
        guard let r = pending[path], r.taskIDs.isEmpty, !resubmitting.contains(path) else { return }
        resubmitting.insert(path)
        Task {
            defer { resubmitting.remove(path) }
            guard let (_, id) = try? await submitTaskWithID(pendingTask(path, r)) else { return }
            if pending[path]?.editedAt == r.editedAt { setPending(path, PendingEdits.submitted(r, taskID: id)) }
        }
    }

    /// 走 GitHub Issue 交的修改：电脑写回的状态（做完了没有、写进去那一版的 applied_sha、失败的原因）
    private func issueStatuses() async -> [String: PendingEdits.Last] {
        guard let github else { return [:] }
        var out: [String: PendingEdits.Last] = [:]
        // 只查要用的：每条的最后那个任务，加上 absorb 要的更早任务里还不知道结果的；已经有结果（做完、失败）的不再查
        var wanted = Set<String>()
        for r in pending.values.map(\.taskIDs) + [Array(deletedTasks.values)] {
            for id in r where id.hasPrefix("gh:") {
                let known = lastIssueStatuses[id].map { $0.state == "done" || $0.state == "failed" } ?? false
                if !known { wanted.insert(id) }
            }
        }
        for id in wanted {
            guard let n = Int(id.dropFirst(3)), let comments = try? await github.comments(n),
                  let s = PendingEdits.issueStatus(comments.map(\.body)) else { continue }
            out[id] = s
        }
        return out
    }

    private var lastIssueStatuses: [String: PendingEdits.Last] = [:]

    /// 同步之后对每条待确认的修改（PendingEdits.reconcile，只按内容判断）：电脑已经有这次的改动就放手；
    /// 电脑没收（冲突、没有了、收不了）就标出来，阅读页上说清楚，不再写回；还在等就保证本地文件是手机这一版。
    /// 发件箱里电脑已经做完的顺手清掉。held：这次同步先没删电脑上少了的那批。返回有没有变
    @discardableResult
    /// cableTree：newTree 是刚收到的一份新的数据线清单，或者刚从电脑服务端拉到的文件树（全量）。GitHub 文件树、
    /// 只来了任务结果而清单没变时都是 false（见 ElsewhereDeleted.released）。
    /// serverTree：newTree 是这次交完队列以后才拉的服务端文件树：服务端的结果跟数据线带回的结果一样算数
    /// （结果一定早于这份树）。数据线清单可能是交队列之前生成的，那时服务端的结果不算
    private func reconcilePending(_ newTree: inout [String: TreeItem], issues: [String: PendingEdits.Last]? = nil, held: Bool = false,
                                  cableTree: Bool, serverTree: Bool = false) -> Bool {
        if let issues { lastIssueStatuses.merge(issues) { _, new in new } }
        let results = cableTaskResults()
        let outbox = Outbox.items()
        for item in outbox where results[item.id]?["state"] as? String == "done" { Outbox.remove(item.id) }
        let inOutbox = Set(outbox.filter { results[$0.id]?["state"] as? String != "done" }.map(\.id))
        refreshLegacyGone(results: results)
        // 放在对账之前算：这时手机上指着的任务只会比对完以后多，多留一轮不要紧，不能少留
        writeTaskRelease(results, inOutbox: inOutbox)
        guard !pending.isEmpty else { return false }
        let server = serverResults(), queued = ServerSync.queuedIDs()   // 交给服务端的（E2）：结果、还在离线队列里的
        func status(_ id: String) -> PendingEdits.Last {
            if let r = results[id], let state = r["state"] as? String {
                return PendingEdits.Last(state: state == "running" ? "waiting" : state, appliedSHA: r["applied_sha"] as? String,
                                         kind: r["kind"] as? String)
            }
            if let r = server[id], let l = ServerResults.last(r) { return l }
            if let s = lastIssueStatuses[id] { return s }
            // 没结果：还在发件箱里、服务端离线队列里，或者是 Issue（没查到状态）就当还在等
            return PendingEdits.Last(state: id.hasPrefix("gh:") || inOutbox.contains(id) || queued.contains(id) ? "waiting" : nil)
        }
        applyActualPaths(&newTree, status: status)   // 电脑说实际写在别的路径（别名表换过）：记录和手机上的文件跟过去
        var records = pending
        var changed = false
        var renamed: [String] = []
        for (path, r0) in pending {
            let earlier = r0.taskIDs.dropLast().compactMap { status($0).state == "done" ? status($0).appliedSHA : nil }
            let treeSHA = newTree[path].flatMap { $0.sha == "local" ? nil : $0.sha }
            let applied = r0.taskIDs.compactMap { status($0).state == "done" ? status($0).appliedSHA : nil }
            let r = PendingEdits.settled(PendingEdits.absorb(r0, earlierApplied: Array(earlier)), treeSHA: treeSHA, applied: applied)
            records[path] = r
            let outcome = PendingEdits.reconcile(r, deletedLocally: deletedPending.contains(path), treeSHA: treeSHA,
                                                 last: r.taskIDs.last.map(status), held: held, disk: diskText(path),
                                                 earlier: r.taskIDs.dropLast().map(status))
            switch outcome {
            case .remove, .applied:
                records[path] = nil
                changed = true
                // 手机上新建的这篇电脑已经收下（任务 done），手机上这份就是交上去的那份（或电脑写进去的那版）：
                // 不再靠 generatedPending 保护，之后电脑文件树里没有它就按「电脑上删了」处理（ElsewhereDeleted）。
                // 手机上之后又改过、没交的不放手
                if outcome == .applied, generatedPending.contains(path),
                   ElsewhereDeleted.released(disk: diskText(path), submitted: r.content, appliedBlob: applied.last,
                                             blobOf: PendingEdits.blobSHA, treeHas: treeSHA != nil, cableTree: cableTree,
                                             cableTask: r.taskIDs.last.map { results[$0] != nil || (serverTree && server[$0] != nil) } ?? false) {
                    generatedPending.remove(path)
                    let sha = applied.last ?? PendingEdits.blobSHA(r.content)
                    local[path] = sha
                    if newTree[path]?.sha == "local" { newTree[path] = TreeItem(path: path, sha: sha, size: newTree[path]?.size ?? 0) }
                }
                continue
            case .conflict(let kind):
                records[path] = PendingEdits.markConflict(r, kind: kind,
                                                          statuses: Dictionary(r.taskIDs.map { ($0, status($0)) }, uniquingKeysWith: { a, _ in a }))
                // 手机上新写的随手记，电脑上那个名字已经是另一篇（另一台设备同一天、同一个开头写的，电脑回 kind=taken）：
                // 换个名字重交，不算冲突。同一篇两边都改过的是 kind=conflict，照常提醒
                if kind == "taken", Jottings.isJotting(path) || Clips.isClip(path) { renamed.append(path) }
            case .gone:
                records[path]?.state = "gone"
            case .resubmit:
                records[path]?.state = "pending"
                resubmit(path)
            case .pending(let rewrite):
                records[path]?.state = "pending"
                records[path]?.failKind = nil
                if rewrite, (try? write(Data(r.content.utf8), to: path)) != nil { changed = true }
                local[path] = "local"
            }
            // 书架上还看得到这篇（内容取记录里的，见 localText）
            if newTree[path] == nil { newTree[path] = TreeItem(path: path, sha: "local", size: r.content.utf8.count) }
            if local[path] == nil { local[path] = "local" }
        }
        if records != pending { pending = records; changed = true }
        for old in renamed where moveNewFile(old, &newTree) { changed = true }
        return changed
    }

    /// 新写的随手记挪到下一个空着的名字（_2、_3……）重交：本地文件、待确认记录跟着挪；
    /// 原来那个名字是电脑上别的一条，本地这份删掉，下次同步下电脑那份。电脑那边冲突时存的 note-conflicts 副本不用管
    /// 剪藏同样（另一台设备同一天剪了同一篇）。图片的原地址没带上：电脑上缺图时在阅读页「重新下载」
    private func moveNewFile(_ old: String, _ newTree: inout [String: TreeItem]) -> Bool {
        guard let r = pending[old] else { return false }
        // 已经带着 _2 这类后缀的先去掉，不起 _2_2
        let stem = (old as NSString).deletingPathExtension.replacingOccurrences(of: #"_\d+$"#, with: "", options: .regularExpression)
        guard let new = (2..<100).lazy.map({ "\(stem)_\($0).md" })
                .first(where: { !self.exists($0) && newTree[$0] == nil && !self.deletedPending.contains($0) && self.pending[$0] == nil }),
              (try? write(Data(r.content.utf8), to: new)) != nil else { return false }
        try? FileManager.default.removeItem(at: fileURL(old))
        local[old] = nil
        if newTree[old]?.sha == "local" { newTree[old] = nil }
        generatedPending.remove(old)
        local[new] = "local"
        newTree[new] = TreeItem(path: new, sha: "local", size: r.content.utf8.count)
        // 新名字下就是手机上新建的一条：不带 bases，还没交（taskIDs 空），resubmit 交出去
        var moved = PendingEdits.Record(content: r.content, bases: [], editedAt: r.editedAt, taskIDs: [], created: true)
        moved.images = r.images   // 图片不跟着文章改名，原地址照带，电脑按它下图
        setPending(new, moved)
        setPending(old, nil)
        rewriteClipIndex(new)
        resubmit(new)
        return true
    }

    /// 发件箱里还按旧名字的存、删换成新名字（电脑那边也认旧名字，这里换是为了手机上别把旧路径当成「还没同步出去」留着）
    private static func retargetOutbox(_ map: [String: String]) {
        guard let dir = Outbox.dir, let files = try? FileManager.default.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil) else { return }
        for url in files where url.pathExtension == "json" {
            guard let data = try? Data(contentsOf: url),
                  var obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  var task = obj["task"] as? [String: Any], ["save", "delete"].contains(task["type"] as? String ?? ""),
                  let path = task["path"] as? String, let new = map[path] else { continue }
            task["path"] = new
            obj["task"] = task
            if let out = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys, .withoutEscapingSlashes]) {
                try? out.write(to: url, options: .atomic)
            }
        }
    }

    /// 本地论文 PDF 的发件箱（App Group 的 Library/Spark/pdfs/）对账，规则见 PDFOutbox.plan：
    /// 还在 generatedPending 里的拷一份进去（先拷成 .<名字>.partial 再改名，电脑不收点开头的文件），离开了的清掉。
    /// 只动发件箱里的副本，不动笔记库里的原件。拷不成的这次跳过，下次对账再拷。
    /// 同一轮里 generatedPending 改了好几次只对账一次（等这一轮主线程的活干完）；拷文件、删副本都在一条后台串行队列上做，
    /// 50MB 的文件不卡界面，前后几次对账也不会交错（后一次按后来的 generatedPending）
    func refreshPDFOutbox() {
        guard !pdfOutboxQueued else { return }
        pdfOutboxQueued = true
        Task { @MainActor [weak self] in
            guard let self else { return }
            self.pdfOutboxQueued = false
            guard let dir = SharedStore.groupDir("pdfs") else { return }
            let pending = self.generatedPending.subtracting(self.linkPDFs)   // 来自链接的不交（电脑自己下）
            Self.pdfOutboxQueue.async { Self.reconcilePDFOutbox(pending: pending, dir: dir) }
        }
    }

    @ObservationIgnored private var pdfOutboxQueued = false

    /// 发件箱 pdfs/ 里有没有这个路径的副本
    private func pdfCopyExists(_ path: String) -> Bool {
        guard let name = PDFOutbox.outboxName(path), let dir = SharedStore.groupDir("pdfs") else { return false }
        return FileManager.default.fileExists(atPath: dir.appending(path: name).path)
    }

    /// 待交的论文 PDF 原件没了、副本还在：副本拷回原处（先拷成同文件夹的 .<名字>.restoring 再改名）。
    /// 放到发件箱的串行队列上做（不在主线程等）：排在后台对账前后，不交错。拷不成也不放手（keepGenerated 照旧留着），副本不动
    private func restorePDFFromOutbox(_ path: String) {
        guard let name = PDFOutbox.outboxName(path), let dir = SharedStore.groupDir("pdfs") else { return }
        let dst = fileURL(path)
        Self.pdfOutboxQueue.async {
            let fm = FileManager.default
            let src = dir.appending(path: name)
            guard fm.fileExists(atPath: src.path), !fm.fileExists(atPath: dst.path) else { return }
            let tmp = dst.deletingLastPathComponent().appending(path: ".\(name).restoring")
            do {
                try fm.createDirectory(at: dst.deletingLastPathComponent(), withIntermediateDirectories: true)
                try? fm.removeItem(at: tmp)
                try fm.copyItem(at: src, to: tmp)
                try fm.moveItem(at: tmp, to: dst)
            } catch {
                try? fm.removeItem(at: tmp)
            }
        }
    }

    /// 电脑拒收过、已经重拷过一次副本的论文 PDF（库内路径）。离开 generatedPending 就去掉；还在的不再重拷
    private var pdfRecopied: Set<String> = Set(UserDefaults.standard.stringArray(forKey: "vault.pdfRecopied") ?? []) {
        didSet { UserDefaults.standard.set(Array(pdfRecopied).sorted(), forKey: "vault.pdfRecopied") }
    }

    /// 电脑带回的结果里 pdfs（core/cable_sync.receive_pdfs）：{库内路径: {state, text}}
    func cablePDFResults() -> [String: [String: Any]] {
        guard let data = try? Data(contentsOf: Self.cableResultsURL),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return [:] }
        return obj["pdfs"] as? [String: [String: Any]] ?? [:]
    }

    /// 电脑拒收的论文 PDF：原件还在、内容哈希对得上文件名的，删掉发件箱里的副本重拷一次（副本可能拷坏了）。
    /// 对不上说明原件本身不对，保留现状。同一路径只重拷一次（pdfRecopied）。算哈希、删副本、重拷都在后台串行队列上
    private func recopyRejectedPDFs() {
        let pending = generatedPending.subtracting(linkPDFs)   // 来自链接的不进发件箱（同 refreshPDFOutbox）
        let kept = pdfRecopied.intersection(pending)
        if kept != pdfRecopied { pdfRecopied = kept }
        let rejected = cablePDFResults().filter { $0.value["state"] as? String == "failed" }.map(\.key)
        let todo = PDFOutbox.recopyCandidates(rejected: rejected, pending: pending, tried: pdfRecopied)
        guard !todo.isEmpty, let dir = SharedStore.groupDir("pdfs") else { return }
        pdfRecopied.formUnion(todo)
        let files = todo.map { ($0, fileURL($0)) }
        Self.pdfOutboxQueue.async {
            for (path, url) in files {
                guard let name = PDFOutbox.outboxName(path), let hex = PDFOutbox.sha256File(url),
                      PDFOutbox.nameMatches(path, sha256: hex) else { continue }
                try? FileManager.default.removeItem(at: dir.appending(path: name))
            }
            Self.reconcilePDFOutbox(pending: pending, dir: dir)
        }
    }
    private static let pdfOutboxQueue = DispatchQueue(label: "spark.pdf-outbox", qos: .utility)

    nonisolated private static func reconcilePDFOutbox(pending: Set<String>, dir: URL) {
        let fm = FileManager.default
        let names = Set((try? fm.contentsOfDirectory(atPath: dir.path)) ?? [])
        let file = { (path: String) in root.appending(path: path, directoryHint: .notDirectory) }
        let plan = PDFOutbox.plan(pending: pending, onPhone: { fm.fileExists(atPath: file($0).path) }, inOutbox: names)
        for name in plan.drop { try? fm.removeItem(at: dir.appending(path: name)) }
        for path in plan.copy {
            guard let name = PDFOutbox.outboxName(path) else { continue }
            let tmp = dir.appending(path: ".\(name).partial")
            try? fm.removeItem(at: tmp)
            do {
                try fm.copyItem(at: file(path), to: tmp)
                try fm.moveItem(at: tmp, to: dir.appending(path: name))
            } catch {
                try? fm.removeItem(at: tmp)
            }
        }
    }

    // MARK: 剪藏图片的发件箱（手机有、电脑没有的图，规则见 ClipAttOutbox）

    @ObservationIgnored private var clipAttQueued = false
    private static let clipAttQueue = DispatchQueue(label: "spark.clip-att-outbox", qos: .utility)
    /// 后台队列上已经排了一次对账、还没开始：再来的触发只更新剪藏清单，不再排（一次扫描管住前后几次变化）
    private nonisolated(unsafe) static var clipAttScheduled = false
    private nonisolated(unsafe) static var clipAttClips: [String] = []
    private static let clipAttLock = NSLock()

    /// 对账 App Group 的 Library/Spark/outbox-attachments/：拷新的、去掉回执点了名的和不再要交的。
    /// 同一轮主线程的活干完再做一次；读剪藏、读回执和电脑清单、算大小、拷文件都在后台串行队列上。
    /// 电脑清单读不到（还没用数据线同步过）：什么都不做。笔记库里的文件只读不动
    func refreshClipAttOutbox() {
        guard !clipAttQueued else { return }
        clipAttQueued = true
        Task { @MainActor [weak self] in
            guard let self else { return }
            self.clipAttQueued = false
            let clips = self.tree.keys.filter { PathRules.clipFolderOf($0) == PathRules.clipFolder }
            Self.clipAttLock.lock()
            Self.clipAttClips = Array(clips)
            let run = !Self.clipAttScheduled
            Self.clipAttScheduled = true
            Self.clipAttLock.unlock()
            if run { Self.clipAttQueue.async { Self.reconcileClipAtt() } }
        }
    }

    nonisolated private static let clipAttRejectedKey = "vault.clipAttRejected"

    nonisolated private static func reconcileClipAtt() {
        clipAttLock.lock()
        let clips = clipAttClips
        clipAttScheduled = false
        clipAttLock.unlock()
        // 清单和回执在同一刻读
        let manifestData = try? Data(contentsOf: cableManifestURL)
        let receipt = (try? Data(contentsOf: cableResultsURL))
            .flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }?["attachments"] as? [String: Any]
        // 电脑明确拒收过的：记下来，以后不再交（同 PDF 的 tried：同一路径名字不变内容就不变）
        let stored = Set(UserDefaults.standard.stringArray(forKey: clipAttRejectedKey) ?? [])
        let rejected = ClipAttOutbox.mergeRejected(stored: stored, receipt: receipt)
        if rejected != stored { UserDefaults.standard.set(rejected.sorted(), forKey: clipAttRejectedKey) }
        guard let manifest = ClipAttOutbox.parseManifest(manifestData),
              let dir = SharedStore.groupDir(ClipAttOutbox.dirName) else { return }
        let fm = FileManager.default
        func size(_ url: URL) -> Int? { (try? fm.attributesOfItem(atPath: url.path)[.size] as? Int) ?? nil }
        var refs: [String: [String]] = [:]
        for c in clips {
            if let t = try? String(contentsOf: root.appending(path: c, directoryHint: .notDirectory), encoding: .utf8) { refs[c] = ArticleImages.refs(t) }
        }
        let referenced = ClipAttOutbox.referenced(refs)
        var onPhone: [String: Int] = [:]
        for p in referenced { if let n = size(root.appending(path: p, directoryHint: .notDirectory)) { onPhone[p] = n } }
        var inOutbox: [String: Int] = [:]
        if let en = fm.enumerator(at: dir, includingPropertiesForKeys: [.isRegularFileKey]) {
            let base = dir.standardizedFileURL.path + "/"
            for case let u as URL in en {
                let rel = String(u.standardizedFileURL.path.dropFirst(base.count))
                if u.lastPathComponent.hasPrefix(".") {   // 拷到一半留下的 .<名字>.partial
                    if (try? u.resourceValues(forKeys: [.isRegularFileKey]))?.isRegularFile == true { try? fm.removeItem(at: u) }
                } else if let n = size(u), (try? u.resourceValues(forKeys: [.isRegularFileKey]))?.isRegularFile == true { inOutbox[rel] = n }
            }
        }
        let plan = ClipAttOutbox.plan(referenced: referenced, onPhone: onPhone, macFiles: manifest.files, removed: Set(manifest.removed.keys),
                                      receipted: ClipAttOutbox.receipted(receipt), rejected: rejected, inOutbox: inOutbox)
        for p in plan.drop { try? fm.removeItem(at: dir.appending(path: p, directoryHint: .notDirectory)) }
        for p in plan.copy {
            let dst = dir.appending(path: p, directoryHint: .notDirectory)
            let tmp = dst.deletingLastPathComponent().appending(path: ".\(dst.lastPathComponent).partial")
            do {
                try fm.createDirectory(at: dst.deletingLastPathComponent(), withIntermediateDirectories: true)
                try? fm.removeItem(at: tmp)
                try fm.copyItem(at: root.appending(path: p, directoryHint: .notDirectory), to: tmp)
                try fm.moveItem(at: tmp, to: dst)
            } catch {
                try? fm.removeItem(at: tmp)
            }
        }
    }

    /// 只存在这台手机上的论文 PDF（本地选的、分享进来的，电脑没有）：断开连接时会一起删掉，确认时说一句
    var phoneOnlyPDFs: Int {
        generatedPending.filter {
            $0.hasPrefix(PathRules.paperFolder + "/attachments/") && $0.hasSuffix(".pdf") && FileManager.default.fileExists(atPath: fileURL($0).path)
        }.count
    }

    func wipe() {
        try? FileManager.default.removeItem(at: Self.root)
        tree = [:]
        local = [:]
        linkPDFs = []
        // 「文件」App 里拷过去的论文 PDF 留着（可能是只在手机上的那几份仅剩的一份），只把记录清掉，以后不再去收
        UserDefaults.standard.removeObject(forKey: PaperFiles.exportedKey)
        generatedPending = []
        lastSync = nil
        headSHA = ""
        headDate = nil
        lastCable = nil          // 重连后同一份清单还要能收进来
        cableStamp = []
        lastSource = "GitHub"
        library = .empty
        libraryCache.clear()
        diskTextCache.clear()
        github = nil
    }

    // MARK: 信息文章在处理记录里的那一行

    /// 手机上删了一篇信息文章：手机上这份处理记录（<订阅>/.manifest.json）里的那一行标成删掉了（FeedRows.markDeleted，同电脑
    /// core/feed_ledger.mark_deleted），删之前的那一行按路径存着（feedRowsBefore）：电脑没删成时原样换回去（putBackFeedRow）。
    /// 处理记录读不出来就不动（不拿空的盖掉）
    func markFeedDeleted(_ path: String) {
        let folder = (path as NSString).deletingLastPathComponent
        guard let m = readManifest(folder),
              let r = FeedRows.markDeleted(m, name: (path as NSString).lastPathComponent),
              writeManifest(folder, r.manifest) else { return }
        if let row = try? JSONSerialization.data(withJSONObject: r.before), let text = String(data: row, encoding: .utf8) {
            feedRowsBefore[path] = ["id": r.id, "row": text]
        }
    }

    /// 放回原处一篇信息文章：标着删掉了、deleted_path 是原来名字的那一行恢复，relative_path 写实际放回的名字（target）。
    /// 同电脑收下放回时的做法（remote_tasks._revive_feed_row，任务里带 restored_from 告诉电脑原来的名字）。
    /// 恢复的那一行记进 pendingRows：电脑收下之前同步来的处理记录里它还标着删掉了，同步完照旧补回（mergePendingRows；
    /// 电脑没收下这次放回、回了失败，就不再补，见 mergePendingRows）
    func reviveFeedRow(_ path: String, target: String) {
        let folder = (path as NSString).deletingLastPathComponent
        feedRowsBefore[path] = nil
        guard let m = readManifest(folder),
              let r = FeedRows.revive(m, old: (path as NSString).lastPathComponent, new: (target as NSString).lastPathComponent),
              writeManifest(folder, r.manifest) else { return }
        rememberRow(folder: folder, id: r.id, row: r.row, series: false)
    }

    /// 电脑没删成（删除任务失败）：手机上标成删掉的那一行换回删之前存下的那一行（FeedRows.putBack）。
    /// 电脑那边的处理记录没变时，数据线同步不一定重拷它，只靠重下等不回来，所以在这里换回。电脑删成了（clear）只丢掉存下的那一行
    func putBackFeedRow(_ path: String, restore: Bool) {
        guard let saved = feedRowsBefore[path] else { return }
        feedRowsBefore[path] = nil
        guard restore, let id = saved["id"], let data = saved["row"]?.data(using: .utf8),
              let before = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
        let folder = (path as NSString).deletingLastPathComponent
        guard let m = readManifest(folder), let out = FeedRows.putBack(m, id: id, before: before) else { return }
        _ = writeManifest(folder, out)
    }

    /// 删之前的处理记录行：{文章路径: {"id": 条目 id, "row": 那一行的 JSON}}
    private var feedRowsBefore: [String: [String: String]] {
        get { UserDefaults.standard.dictionary(forKey: "vault.feedRowsBefore") as? [String: [String: String]] ?? [:] }
        set { UserDefaults.standard.set(newValue, forKey: "vault.feedRowsBefore") }
    }

    private func readManifest(_ folder: String) -> [String: Any]? {
        guard let data = try? Data(contentsOf: fileURL("\(folder)/.manifest.json")) else { return nil }
        return try? JSONSerialization.jsonObject(with: data) as? [String: Any]
    }

    /// 写手机上这份处理记录，记成手机上改过的（local = "local"）：下次同步一定重下电脑那份
    private func writeManifest(_ folder: String, _ m: [String: Any]) -> Bool {
        let path = "\(folder)/.manifest.json"
        guard let out = try? JSONSerialization.data(withJSONObject: m, options: [.withoutEscapingSlashes]),
              (try? write(out, to: path)) != nil else { return false }
        local[path] = "local"
        return true
    }

    // MARK: 书架

    func rebuildLibrary() {
        library = Library.build(tree: tree.isEmpty ? Dictionary(uniqueKeysWithValues: local.keys.map {
            ($0, TreeItem(path: $0, sha: local[$0]!, size: 0)) }) : tree, read: { self.localText($0) },
                                cache: libraryCache, stamp: { self.libraryStamp($0) }, hidden: deletedPending)
        #if DEBUG
        // 自查：defaults write <bundle id> debug.verifyLibraryCache -bool YES 之后，每次建完再不带缓存建一遍，逐字段比；不一样就停下
        if UserDefaults.standard.bool(forKey: "debug.verifyLibraryCache") {
            let plain = Library.build(tree: tree.isEmpty ? Dictionary(uniqueKeysWithValues: local.keys.map {
                ($0, TreeItem(path: $0, sha: local[$0]!, size: 0)) }) : tree, read: { self.localText($0) }, hidden: deletedPending)
            var a = "", b = ""
            dump(library, to: &a); dump(plain, to: &b)
            assert(a == b, "书架缓存的结果跟不带缓存建的不一样")
        }
        #endif
    }

    /// 建书架读文件的缓存（只在内存里；wipe 清空）
    private let libraryCache = LibraryCache()

    /// 这个文件现在的版本戳，跟 localText 读到什么一一对应：
    /// 有待确认的修改就按那份修改（改的时刻 + 长度 + 内容的哈希）；没下载的是 none；
    /// 其余按下载记录的 sha + 文件大小 + 修改时间。只当缓存键用：对不上就重读，不影响任何写入或删除
    func libraryStamp(_ path: String) -> String {
        if let r = pending[path] { return "p:\(r.editedAt):\(r.content.utf8.count):\(r.content.hashValue)" }
        guard let sha = local[path] else { return "none" }
        guard let v = try? fileURL(path).resourceValues(forKeys: [.contentModificationDateKey, .fileSizeKey]),
              let mtime = v.contentModificationDate, let size = v.fileSize else { return "gone:\(sha)" }
        return "f:\(sha):\(size):\(mtime.timeIntervalSinceReferenceDate.bitPattern)"
    }
}

/// 网络时间：手机废纸篓自动清除只认它（PhoneTrash.purgeable）。iOS 没有公开接口知道「自动设置时间」开没开，所以不去判断，
/// 每次要自动清除前取一次：对 https://www.apple.com（失败换 https://www.cloudflare.com）发一个 HEAD 请求，读响应头的 Date。
/// 不带任何用户数据、Cookie、App 或用户标识（ephemeral 会话，User-Agent 换成通用的），超时 5 秒，
/// 只认 HTTPS、证书校验通过的响应（系统默认校验，跳到 http 的不认）。取到的值配合单调时钟（改手机时间不影响它）推算，
/// 10 分钟内不重复请求；只在内存里，App 重启后作废
@MainActor
final class NetClock {
    static let shared = NetClock()
    private var sample: (network: Date, mono: UInt64)?
    private static let sources = ["https://www.apple.com", "https://www.cloudflare.com"]
    private static let fresh: UInt64 = 600 * 1_000_000_000

    private static func mono() -> UInt64 { clock_gettime_nsec_np(CLOCK_MONOTONIC) }

    /// 10 分钟内取到过：按单调时钟推算的现在；没有是 nil
    func cached() -> Date? {
        guard let s = sample else { return nil }
        let elapsed = Self.mono() &- s.mono
        guard elapsed <= Self.fresh else { return nil }
        return s.network.addingTimeInterval(Double(elapsed) / 1e9)
    }

    /// 网络时间减手机时间（10 分钟内取过才有）
    func offset() -> TimeInterval? { cached().map { $0.timeIntervalSince(Date()) } }

    /// 现在的网络时间：10 分钟内取过用缓存，不然取一次；取不到是 nil
    func now() async -> Date? {
        if let c = cached() { return c }
        if NetGate.blocked { return nil }   // 样例库模式不联网：当作取不到，手机废纸篓不自动清
        let cfg = URLSessionConfiguration.ephemeral
        cfg.httpCookieAcceptPolicy = .never
        cfg.httpShouldSetCookies = false
        cfg.urlCache = nil
        cfg.timeoutIntervalForRequest = 5
        cfg.timeoutIntervalForResource = 5
        let session = URLSession(configuration: cfg)
        defer { session.finishTasksAndInvalidate() }
        for source in Self.sources {
            guard let url = URL(string: source) else { continue }
            var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalAndRemoteCacheData, timeoutInterval: 5)
            req.httpMethod = "HEAD"
            req.setValue("Mozilla/5.0", forHTTPHeaderField: "User-Agent")
            guard let (_, resp) = try? await session.data(for: req), let http = resp as? HTTPURLResponse,
                  http.url?.scheme == "https", let raw = http.value(forHTTPHeaderField: "Date"),
                  let date = PhoneTrash.httpDate(raw) else { continue }
            sample = (date, Self.mono())
            return date
        }
        return nil
    }
}

