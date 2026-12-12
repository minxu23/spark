import Foundation
import SwiftUI

/// 手机上的折叠规则、智能体名字、整理操作（docs/方案-Spark智能体与折叠综述.md 第 5 节）。
///
/// - 规则以笔记库里同步来的 Spark/.organize-rules.json 为准。手机上执行的 fold、delete_rule 先记进「本机操作」
///   （App 自己的存储 organize-ops.json，不在笔记库里），列表按「文件里的规则 + 还没落定的本机操作」现算，马上生效；
///   同时排一件 organize_plan 任务交给 Mac。这样同步拉来的规则文件（Mac 还没处理这件任务时是旧的）不会把手机的改动盖掉。
///   一件操作落定的条件：队列里它的任务都交完了，而且文件里的规则跟它要的一样（fold 有这条 id、delete_rule 没了这条 id）。
///   落定以后不再叠加，以文件为准。没配对（任务排不进队列）的操作一直只在这台手机上生效。
/// - add_tag、remove_tag 只排任务，不改本机文章（Mac 改完同步回来）。
/// - 撤销：任务还没交过就从队列里拿掉，不管拿没拿掉都再排一件 organize_undo {op_id}（服务端认「撤销先到」）。本机马上改回去。
/// - 智能体名字（Spark/.agent.json）和综述（Spark/.fold-digests/）：手机不写笔记库里的这两个文件，只存待交副本
///   （organize-pending/），读的时候先读副本；交给 Mac 走任务 agent_name、fold_digest，Mac 写好后同步带回来。
/// 判断（生效的规则、落定、撤销、副本什么时候删）都在 OrganizeOps.swift。
@MainActor
@Observable
final class OrganizeStore {
    static let shared = OrganizeStore()

    nonisolated static let agentPath = "Spark/.agent.json"
    nonisolated static let defaultName = "Spark"
    nonisolated static let nameMax = OrganizeOps.nameMax

    private(set) var members: [OrganizeMember] = []
    private(set) var fileRules: [OrganizeRules.Rule] = []
    private(set) var ops: [OrganizeOp] = []
    private(set) var agentName = defaultName
    private(set) var tagIndex = TagIndex()
    /// 列表行 id → 归进的规则（按现在生效的规则算）
    private(set) var foldOf: [String: OrganizeRules.Rule] = [:]
    private(set) var loaded = false
    private var building = false
    /// 书架上的来源（rel、名字、类型、篇数）：助手提示词的来源清单、新操作校验时对照（reload 时更新）
    private(set) var sources: [(rel: String, name: String, kind: String, count: Int)] = []

    init() { ops = Self.loadOps() }

    // MARK: 读

    /// 上次从服务端（或别的来源）同步成功的时刻：落定、删待交副本的兜底判断用
    private(set) var lastSync: Double?
    /// 待交副本被 Mac 退回时给人看的一句（键是笔记库里的路径）
    private(set) var pendingNotes: [String: String] = [:]

    /// 智能体取数工具读文件、读备注用（reload 时记下）
    @ObservationIgnored private weak var vault: Vault?
    /// 本地执行的操作（AgentFileOpStore）读写笔记库用
    var agentVault: Vault? { vault }

    /// 同步完、书架重建后调：重读规则文件、名字，重算每一篇的条目
    func reload(_ vault: Vault) async {
        self.vault = vault
        let lib = vault.library, root = Vault.root
        let tags = TagIndex(json: vault.localText("Spark/.tags.json"))
        lastSync = vault.lastSync?.timeIntervalSince1970
        sources = lib.shows.map { ($0.rel, $0.name, $0.kind.label, $0.episodes.count + $0.docs.count) }
        readFiles()
        tagIndex = tags
        if !building {
            building = true
            let built = await Task.detached(priority: .userInitiated) { OrganizeMember.collect(lib, root: root, tags: tags) }.value
            building = false
            members = built
        }
        settle()
        recompute()
        loaded = true
    }

    /// 只重读两个小文件（改了名字、规则以后）
    func readFiles() {
        fileRules = OrganizeRules.load(try? Data(contentsOf: Self.url(OrganizeRules.filePath)))
        agentName = Self.name(from: pendingData(Self.agentPath) ?? (try? Data(contentsOf: Self.url(Self.agentPath))))
    }

    // MARK: 手机改了、还没交给 Mac 的小文件（名字、综述）

    nonisolated static var pendingDir: URL {
        Fixture.support(URL.applicationSupportDirectory).appending(path: "organize-pending", directoryHint: .isDirectory)
    }

    nonisolated static func pendingURL(_ path: String) -> URL {
        pendingDir.appending(path: path.replacingOccurrences(of: "/", with: "__"))
    }

    nonisolated static func savePending(_ path: String, _ data: Data, queueID: String?) {
        let obj: [String: Any] = ["queue": queueID ?? "", "data": data.base64EncodedString()]
        guard let d = try? JSONSerialization.data(withJSONObject: obj) else { return }
        try? FileManager.default.createDirectory(at: pendingDir, withIntermediateDirectories: true)
        try? d.write(to: pendingURL(path), options: .atomic)
    }

    /// 待交副本：还在等就用它；交成功、之后同步过，或者 Mac 没收：删掉，用笔记库里电脑那份（没收的记一句说明）
    func pendingData(_ path: String) -> Data? {
        let url = Self.pendingURL(path)
        guard let d = try? Data(contentsOf: url), let obj = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
              let q = obj["queue"] as? String, let b = obj["data"] as? String, let data = Data(base64Encoded: b) else { return nil }
        switch OrganizeOps.pending(queue: q, queued: ServerSync.queuedIDs(), record: Self.records()[q], lastSync: lastSync) {
        case .keep:
            return data
        case .dropDone:
            try? FileManager.default.removeItem(at: url)
            return nil
        case .dropRejected(let why):
            try? FileManager.default.removeItem(at: url)
            pendingNotes[path] = "电脑没收这次的改动：\(why)。现在用的是电脑上那份"
            return nil
        }
    }

    /// 任务的终结记录（ServerTasks 状态文件）→ OrganizeOps.Record
    nonisolated static func records() -> [String: OrganizeOps.Record] {
        var out: [String: OrganizeOps.Record] = [:]
        for r in ServerTasks.loadRecords() {
            let res = r.result.flatMap { try? JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any] }
            let local = r.state == ServerTasks.localState
            out[r.queueID] = OrganizeOps.Record(queueID: r.queueID, accepted: !r.id.isEmpty, failed: local ? nil : r.failed,
                                                local: local, result: res, at: r.at)
        }
        return out
    }

    nonisolated static func url(_ path: String) -> URL { Vault.root.appending(path: path, directoryHint: .notDirectory) }

    /// 1.2 节：规则在 OrganizeOps.cleanName（同 core/agent_profile.clean_name）；不合格是 nil
    nonisolated static func normalizedName(_ raw: Any?) -> String? { OrganizeOps.cleanName(raw) }

    nonisolated static func name(from data: Data?) -> String {
        guard let obj = OrganizeRules.store(data) else { return defaultName }
        return normalizedName(obj["name"]) ?? defaultName
    }

    /// 现在生效的规则：文件里的，再叠上还没落定的本机操作（OrganizeOps.rules）
    var rules: [OrganizeRules.Rule] { OrganizeOps.rules(file: fileRules, ops: ops) }

    func recompute() {
        let rs = rules
        var map: [String: OrganizeRules.Rule] = [:]
        if !rs.isEmpty {
            for m in members { if let r = OrganizeRules.foldOf(m.row, rs) { map[m.id] = r } }
        }
        foldOf = map
    }

    func rule(_ id: String) -> OrganizeRules.Rule? { rules.first { $0.id == id } }

    /// 这一组的综述成员（core/fold_digest.members）：全库里 tag_organize._entries 认的条目（剪藏、论文、播客、演讲、
    /// 信息文章；随手记、简报、报告不算），一期节目按主文件算一篇，命中几条规则归第一条。新到旧
    func members(of ruleID: String) -> [OrganizeMember] {
        let rs = rules
        return members.filter { OrganizeRules.digestMember(row: $0.row, entryType: $0.full.type, rules: rs, ruleID: ruleID) != nil }.sorted { ($0.item.order, $0.id) > ($1.item.order, $1.id) }
    }

    // MARK: 本机操作

    nonisolated static var opsURL: URL { Fixture.support(URL.applicationSupportDirectory).appending(path: "organize-ops.json") }
    static let opsKeep = 100

    nonisolated static func loadOps() -> [OrganizeOp] {
        guard let data = try? Data(contentsOf: opsURL) else { return [] }
        if let list = try? JSONDecoder().decode([OrganizeOp].self, from: data) { return list }
        // 整份解不开：一条条解，坏的跳过（不能返回空，那样下次保存会把全部操作覆盖掉）
        guard let arr = try? JSONSerialization.jsonObject(with: data) as? [Any] else { return [] }
        return arr.compactMap { item in
            (try? JSONSerialization.data(withJSONObject: item)).flatMap { try? JSONDecoder().decode(OrganizeOp.self, from: $0) }
        }
    }

    private func saveOps() {
        if ops.count > Self.opsKeep {
            // 先丢已经落定的最早的
            let drop = ops.filter(\.settled).sorted { $0.at < $1.at }.prefix(ops.count - Self.opsKeep).map(\.id)
            ops.removeAll { drop.contains($0.id) }
        }
        try? FileManager.default.createDirectory(at: Self.opsURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        if let data = try? JSONEncoder().encode(ops) { try? data.write(to: Self.opsURL, options: .atomic) }
    }

    func op(_ id: String) -> OrganizeOp? { ops.first { $0.id == id } }

    /// 按队列、终结记录、文件里的规则把能落定的操作标上（规则见 OrganizeOps.settle）
    func settle() {
        if OrganizeOps.settle(&ops, file: fileRules, queued: ServerSync.queuedIDs(), records: Self.records(), lastSync: lastSync) {
            saveOps()
            recompute()
        }
    }

    enum Delivery: Equatable {
        case localOnly        // 没配对：只在这台手机上
        case waiting          // 在队列里等着交
        case sent             // 交给 Mac 了
        case failed(String)   // Mac 没收
    }

    /// 一件任务现在到哪了
    func delivery(_ queueID: String?) -> Delivery {
        guard let queueID else { return .localOnly }
        if let r = Self.records()[queueID] {
            if r.local { return .localOnly }
            if let f = r.failed { return .failed(f) }
            if r.accepted { return .sent }
        }
        return ServerSync.queuedIDs().contains(queueID) ? .waiting : .sent
    }

    /// 执行一条校验过的指令（fold、delete_rule、add_tag、remove_tag、merge）。返回记下的操作
    @discardableResult
    func execute(_ plan: [String: Any], said: String, preview: OrganizePreview) async throws -> OrganizeOp {
        guard let action = plan["action"] as? String, ["fold", "delete_rule", "add_tag", "remove_tag", "merge"].contains(action) else {
            throw OrganizeRules.Failure(message: "这条只是看看，不用执行")
        }
        // 要删的是本机刚折、还没落定的那条：改成撤销那次折叠，不新建删除
        if action == "delete_rule", let rid = plan["rule"] as? String, let fold = OrganizeOps.pendingFold(for: rid, in: ops) {
            await undo(fold.id)
            return ops.first { $0.id == fold.id } ?? fold
        }
        let opID = OrganizeRules.newID()
        var sent = plan
        var op = OrganizeOp(id: opID, action: action, plan: "", said: String(said.prefix(2000)), at: Date().timeIntervalSince1970)
        switch action {
        case "fold":
            let w = plan["where"] as? [String: Any] ?? [:]
            if let same = rules.first(where: { NSDictionary(dictionary: $0.whereJSON).isEqual(to: w) }) {
                throw OrganizeRules.Failure(message: "已经有一条条件一样的规则：「\(same.name)」")
            }
            if rules.count >= OrganizeRules.maxRules { throw OrganizeRules.Failure(message: "规则最多 \(OrganizeRules.maxRules) 条，先删掉几条") }
            let rid = OrganizeRules.newID()
            sent["id"] = rid
            op.ruleID = rid
            op.name = plan["name"] as? String
            let rule: [String: Any] = ["id": rid, "kind": "fold", "name": plan["name"] as? String ?? "", "where": w,
                                       "created_at": Int(op.at)]
            op.ruleJSON = OrganizeOp.json(rule)
        case "delete_rule":
            guard let rid = plan["rule"] as? String, let r = rule(rid) else { throw OrganizeRules.Failure(message: "没有这条规则（可能已经删掉了）") }
            op.ruleID = rid
            op.name = r.name
            op.ruleJSON = OrganizeOp.json(r.raw)
        case "merge":
            op.name = plan["dst"] as? String
        default:
            op.name = plan["tag"] as? String
        }
        op.plan = OrganizeOp.json(sent)
        var task: [String: Any] = ["type": "organize_plan", "op_id": opID, "plan": sent, "said": op.said]
        // 加标签、去标签：只交预览里命中、而且真要改的那几篇（Mac 按这些路径核对，仍然命中、仍然要改的才改）
        // merge 只改别名表，电脑不看 paths
        if !op.isRule && action != "merge" { task["paths"] = Array(preview.changePaths.prefix(OrganizePreview.pathsMax)) }
        op.queueID = ServerTasks.enqueue((title: "整理：\(preview.title)", task: task), path: OrganizeOps.queuePath)
        if op.queueID == nil, !op.isRule {
            throw OrganizeRules.Failure(message: action == "merge" ? AgentMerge.blockedNoPair : "这台手机还没跟电脑配对，加标签、去标签要交给 Mac 做")
        }
        ops.append(op)
        saveOps()
        recompute()
        if op.queueID != nil, ServerTasks.transport != nil { Task { await ServerTasks.drain(); self.settle() } }
        return op
    }

    /// 撤销：任务还没交就试着从队列里拿掉；拿没拿掉都再排一件 organize_undo（同一个队列路径，排在后面）——
    /// 正在交的那一刻拿掉了文件、请求还是发出去了，服务端也能撤回；指令没到过，服务端记一笔，后到的指令按重复不执行。
    /// 本机马上改回去（Mac 回过 noop 的不叠加）
    func undo(_ opID: String) async {
        guard let i = ops.firstIndex(where: { $0.id == opID }), !ops[i].undone else { return }
        ops[i] = OrganizeOps.undone(ops[i])
        recompute()
        if let q = ops[i].queueID, !ops[i].localOnly {
            _ = await ServerTasks.withdraw(q)
            let op = ops.first { $0.id == opID }
            let undoID = ServerTasks.enqueue((title: "撤销整理：\(op?.name ?? op?.action ?? "")", task: ["type": "organize_undo", "op_id": opID]),
                                             path: OrganizeOps.queuePath)
            if let j = ops.firstIndex(where: { $0.id == opID }) { ops[j].undoQueueID = undoID }
            if undoID != nil, ServerTasks.transport != nil { Task { await ServerTasks.drain(); self.settle() } }
        }
        saveOps()
    }

    // MARK: 智能体读文件、读备注（AgentTools 的 read_front、read_section、read_note、list_articles 的「有备注」）

    /// 在主线程跑一段（取数循环不在主线程；主线程这时在等 await，不会卡住）
    nonisolated static func onMain<T>(_ f: @MainActor () -> T) -> T {
        if Thread.isMainThread { return MainActor.assumeIsolated(f) }
        return DispatchQueue.main.sync { MainActor.assumeIsolated(f) }
    }

    /// 一篇的全文，手机上看到的那份（含还没交给电脑的修改）；没有是 nil。路径相对 Spark/，NFC、NFD 两种写法都试
    func agentRead(_ rel: String) -> String? {
        guard let vault else { return nil }
        for p in [rel, rel.precomposedStringWithCanonicalMapping, rel.decomposedStringWithCanonicalMapping] {
            if let t = vault.localText("Spark/" + p) { return t }
        }
        return nil
    }

    /// 这篇手机上是旧副本（电脑上有新版）。路径相对 Spark/，NFC、NFD 两种写法都试
    func agentStale(_ rel: String) -> Bool {
        guard let vault else { return false }
        for p in [rel, rel.precomposedStringWithCanonicalMapping, rel.decomposedStringWithCanonicalMapping] where vault.localText("Spark/" + p) != nil {
            return vault.isStale("Spark/" + p)
        }
        return false
    }

    func member(_ path: String) -> OrganizeMember? {
        let k = path.precomposedStringWithCanonicalMapping
        return members.first { $0.key == k }
    }

    /// read_note：kind 是 path 或 source。找不到这个目标是 nil，没有备注是空串
    func agentNote(kind: String, path: String) -> String? {
        if kind == "source" {
            let k = path.precomposedStringWithCanonicalMapping
            guard sources.contains(where: { $0.rel.precomposedStringWithCanonicalMapping == k }) else { return nil }
            return RemarkStore.shared.note(.source(rel: path))
        }
        guard let m = member(path) else { return nil }
        if case .episode(let e) = m.item { return e.headerNote.isEmpty ? RemarkStore.shared.itemNote(of: e) : e.headerNote }
        guard let text = agentRead(m.rel) else { return nil }
        return RemarkOps.fileNote(text)
    }

    func agentHasNote(_ e: OrganizeRules.Entry) -> Bool {
        guard let m = member(e.path) else { return false }
        if case .episode(let ep) = m.item { return RemarkStore.shared.hasNote(ep) }
        return agentRead(m.rel).map { !RemarkOps.fileNote($0).isEmpty } ?? false
    }

    // MARK: 智能助手的新操作（set_note、rename_source、edit_front、replace_text、set_icon、clear_icon）

    /// 新操作校验时对照的本地数据（NFC）：来源 rel、文章路径
    var agentKnown: AgentOps.Known {
        AgentOps.Known(sources: Set(sources.map { $0.rel.precomposedStringWithCanonicalMapping }),
                       paths: Set(members.map(\.rel)))
    }

    /// edit_front、replace_text 在手机上筛到的文章：剪藏、论文、信息文章（单集和演讲不改），新到旧
    func agentMatches(_ plan: [String: Any]) -> [OrganizeMember] {
        let w = plan["where"] as? [String: Any] ?? [:]
        return members.filter { m in
            ["clip", "paper", "track"].contains(m.full.type) && OrganizeRules.match(m.full, w, resolve: { self.tagIndex.resolve($0) })
        }
        .sorted { ($0.item.order, $0.id) > ($1.item.order, $1.id) }
    }

    /// 交一条「只能电脑执行」的操作给电脑：rename_source、set_icon、clear_icon（显示名和自选图标存在电脑的设置目录里，手机同步不到）。
    /// 任务 agent_op，体 {op_id, plan}，排进整理的队列路径（排在前面的指令后面）。
    /// 提交即执行；回包里 result.status 是 applied 或 noop，电脑不收（400）时任务终结失败，卡片显示「没交成」。
    /// 手机本机不改任何东西。没配对：排不进队列，说明原因。
    /// set_note、edit_front、replace_text 在手机本地执行（AgentFileOpStore），不走这里。
    @discardableResult
    func executeAgentOp(_ plan: [String: Any], said: String, title: String) async throws -> OrganizeOp {
        guard let action = plan["action"] as? String, AgentOps.macNames.contains(action) else {
            throw OrganizeRules.Failure(message: "这条在手机上执行，不交给电脑")
        }
        let opID = OrganizeRules.newID()
        var op = OrganizeOp(id: opID, action: action, plan: OrganizeOp.json(plan), said: String(said.prefix(2000)), at: Date().timeIntervalSince1970)
        op.name = title
        let task: [String: Any] = ["type": "agent_op", "op_id": opID, "plan": plan]
        op.queueID = ServerTasks.enqueue((title: "助手：\(title)", task: task), path: OrganizeOps.queuePath)
        if op.queueID == nil { throw OrganizeRules.Failure(message: "这台手机还没跟电脑配对，要先配对才能交给 Mac") }
        ops.append(op)
        saveOps()
        if ServerTasks.transport != nil { Task { await ServerTasks.drain(); self.settle() } }
        return op
    }

    /// 这件新操作电脑回的结果（202 回包的 result）；还没回是 nil
    func agentResult(_ op: OrganizeOp) -> [String: Any]? { op.queueID.flatMap { Self.records()[$0]?.result } }

    // MARK: 改名

    /// 改名：存待交副本，再排一件 agent_name 任务交给 Mac（不写笔记库里的 Spark/.agent.json，Mac 写好后同步带回来）
    func rename(_ raw: String) async throws {
        guard let name = Self.normalizedName(raw) else {
            throw OrganizeRules.Failure(message: "名字要 1–\(Self.nameMax) 个字，不能带看不见的字符")
        }
        let obj: [String: Any] = ["version": 1, "name": name]
        let data = try JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys])
        agentName = name
        pendingNotes[Self.agentPath] = nil
        let q = ServerTasks.enqueue((title: "智能体改名：\(name)", task: ["type": "agent_name", "name": name]), path: OrganizeOps.namePath)
        Self.savePending(Self.agentPath, data, queueID: q)
        if q != nil, ServerTasks.transport != nil { Task { await ServerTasks.drain(); self.settle() } }
    }

    /// 写好的综述：存待交副本，排在规则后面交 fold_digest（同一个队列路径 organize）
    func submitDigest(_ path: String, _ data: Data, title: String) {
        let obj = (try? JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
        let q = ServerTasks.enqueue((title: title, task: ["type": "fold_digest", "digest": obj]), path: OrganizeOps.queuePath)
        pendingNotes[path] = nil
        Self.savePending(path, data, queueID: q)
        if q != nil, ServerTasks.transport != nil { Task { await ServerTasks.drain(); self.settle() } }
    }

    func note(_ path: String) -> String? { pendingNotes[path] }
}

/// 书架上的一篇，带折叠和整理要用的字段
struct OrganizeMember: Identifiable {
    let item: FeedItem
    /// 相对 Spark/ 的路径（一期节目取主文件，同 TagIndex.mainFile）
    let rel: String
    /// 列表行的条目（core/organize_rules.row_entry）：折叠用
    let row: OrganizeRules.Entry
    /// 整理用的完整条目（带标签、日期）：query、加标签、去标签的预览用
    let full: OrganizeRules.Entry
    let title: String
    let tldr: String
    var id: String { item.id }
    var day: String { item.date }
    /// 算不算综述的成员：tag_organize._entries 认的类型（随手记、报告、简报的 type 是空的）
    var digestable: Bool { OrganizeRules.types.contains(full.type) }
    /// 综述文件里用的路径：NFC
    var key: String { rel.precomposedStringWithCanonicalMapping }

    /// 书架上的剪藏、论文、节目单集、信息文章、随手记、报告
    nonisolated static func collect(_ lib: Library, root: URL, tags: TagIndex) -> [OrganizeMember] {
        func rel(_ p: String) -> String { p.hasPrefix("Spark/") ? String(p.dropFirst(6)) : p }
        func dash(_ s: String) -> String { s.count == 8 ? "\(s.prefix(4))-\(s.dropFirst(4).prefix(2))-\(s.suffix(2))" : "" }
        func cleanHost(_ url: String) -> String {
            OrganizeRules.strip(OrganizeRules.hostOf(OrganizeRules.strip(url)), chars: ".", left: false)
        }
        var out: [OrganizeMember] = []
        func doc(_ d: Doc, type: String, headed: Bool, source: String) {
            let meta = headed ? ClipCache.note(d.path, root: root)?.meta : nil
            let path = rel(d.path)
            let title = meta?.title ?? d.title
            let url = meta?.url ?? ""
            let row = OrganizeRules.rowEntry(path: path, title: title, source: meta?.source ?? "", url: url, paid: meta?.paid ?? false)
            var full = OrganizeRules.Entry(path: path, title: title, source: type == "clip" || type == "paper" ? (meta?.source ?? "") : source,
                                           host: cleanHost(url), type: type)
            let item = TagItem(ref: d.path, type: type, paths: [path], headerTags: meta?.tags ?? [], title: title, source: full.source)
            full.tags = tags.tags(of: item)
            full.fixed = tags.fixedTags(of: item)
            full.date = meta.map { $0.clipped.isEmpty ? $0.published : $0.clipped } ?? dash(d.date)
            full.paid = (meta?.paid ?? false) && type == "track"
            out.append(OrganizeMember(item: .doc(d), rel: path, row: row, full: full, title: title, tldr: meta?.tldr ?? d.tldr))
        }
        // 类型分法同电脑 tag_organize._entries（OrganizeOps.entryType）：随手记、报告、简报不是条目，type 空着
        for d in lib.clips { doc(d, type: OrganizeOps.entryType(category: "clip", brief: false), headed: true, source: "") }
        for d in lib.papers { doc(d, type: OrganizeOps.entryType(category: "paper", brief: false), headed: true, source: "") }
        for d in lib.notes { doc(d, type: OrganizeOps.entryType(category: "note", brief: false), headed: false, source: "") }
        for d in lib.reports { doc(d, type: OrganizeOps.entryType(category: "report", brief: false), headed: false, source: "") }
        for s in lib.shows {
            for e in s.episodes {
                let paths = [e.notePath, e.speechPath, e.transcriptPath, e.articlePath].compactMap { $0 }.map(rel)
                guard !paths.isEmpty else { continue }
                let main = OrganizeOps.mainFile(paths)
                let type = OrganizeOps.entryType(category: e.kind.rawValue, brief: false)
                let row = OrganizeRules.rowEntry(path: main, title: e.title, source: "", url: e.url, paid: e.paid)
                var full = OrganizeRules.Entry(path: main, title: e.title, source: e.showName, host: cleanHost(e.url), type: type)
                let tagItem = TagItem(ref: e.id, type: type, paths: paths, headerTags: e.headerTags, title: e.title,
                                      source: e.showName, date: dash(e.date), categories: e.categories)
                full.tags = tags.tags(of: tagItem)
                full.fixed = tags.fixedTags(of: tagItem)
                full.date = dash(e.date)
                full.paid = e.paid && type == "track"
                out.append(OrganizeMember(item: .episode(e), rel: main, row: row, full: full, title: e.title, tldr: e.tldr))
            }
            for d in s.docs {
                // 简报不算条目（同电脑 _entries）：type 空着
                let brief = s.name == "简报"
                // 会议的聚焦总结这类没有处理记录的文档不是条目；信息里没有处理记录的文章是（同 TagModel.collect）
                doc(d, type: s.kind == .track ? OrganizeOps.entryType(category: "track", brief: brief) : "", headed: s.kind == .track && !brief, source: s.name)
            }
        }
        return out
    }
}

/// 一条指令在手机上的预览（卡片上显示的）
struct OrganizePreview {
    let plan: [String: Any]
    let action: String
    let title: String
    let conditions: String
    let matched: Int
    /// 加标签：已经有了的；去标签：本来就没有的（都不用改）
    let unchanged: Int
    let examples: [OrganizeMember]
    let note: String
    /// 不能执行的原因（条件一样的规则已经有了、要删的规则没了……）；nil 表示能执行
    let blocked: String?
    /// 加标签、去标签真要改的那几篇（相对 Spark/ 的路径），交给 Mac 的 paths
    var changePaths: [String] = []
    /// 同电脑 tag_organize.PATHS_MAX
    static let pathsMax = 20000
    /// 折叠、删规则、只看：卡片最多带这么多篇的标题（界面先列 6 篇，其余点开）；加标签、去标签全部带上
    static let listMax = 200

    var executable: Bool { action != "query" && blocked == nil }

    @MainActor
    static func make(_ plan: [String: Any], store: OrganizeStore) -> OrganizePreview {
        let action = plan["action"] as? String ?? ""
        let w = plan["where"] as? [String: Any] ?? [:]
        func newest(_ ms: [OrganizeMember]) -> [OrganizeMember] {
            ms.sorted { ($0.item.order, $0.id) > ($1.item.order, $1.id) }
        }
        switch action {
        case "fold", "delete_rule":
            let rule = action == "delete_rule" ? (plan["rule"] as? String).flatMap(store.rule) : nil
            let name = action == "fold" ? plan["name"] as? String ?? "" : rule?.name ?? ""
            let cond = action == "fold" ? w : rule?.whereJSON ?? [:]
            let hits = cond.isEmpty ? [] : newest(store.members.filter { OrganizeRules.match($0.row, cond) })
            var blocked: String?
            if action == "delete_rule" && rule == nil { blocked = "没有这条规则（可能已经删掉了）" }
            if action == "fold", let same = store.rules.first(where: { NSDictionary(dictionary: $0.whereJSON).isEqual(to: w) }) {
                blocked = "已经有一条条件一样的规则：「\(same.name)」"
            }
            return OrganizePreview(plan: plan, action: action, title: action == "fold" ? "折叠成一组「\(name)」" : "删掉折叠规则「\(name)」",
                                   conditions: OrganizeRules.describe(cond), matched: hits.count, unchanged: 0,
                                   examples: Array(hits.prefix(OrganizePreview.listMax)),
                                   note: action == "fold" ? "只改列表显示，不改文章。以后新进来的也自动归进这一组。" : "这一组的文章回到列表里，一篇篇显示。",
                                   blocked: blocked)
        default:
            let tag = plan["tag"] as? String ?? ""
            let want = store.tagIndex.resolve(tag)
            let hits = newest(store.members.filter { m in
                OrganizeRules.match(m.full, w, resolve: { store.tagIndex.resolve($0) }) && !m.full.type.isEmpty
            })
            let unchanged = action == "add_tag" ? hits.filter { $0.full.tags.contains(want) }.count
                : action == "remove_tag" ? hits.filter { !$0.full.tags.contains(want) }.count : 0
            let title = action == "add_tag" ? "加标签「\(tag)」" : action == "remove_tag" ? "去标签「\(tag)」" : "只看，不改"
            let note = action == "query" ? "只列出来，不改任何东西。"
                : "交给 Mac 改文章的标签，Mac 改完同步回来。\(unchanged > 0 ? "其中 \(unchanged) 篇已经是这样，不用改。" : "")"
            return OrganizePreview(plan: plan, action: action, title: title, conditions: OrganizeRules.describe(w), matched: hits.count,
                                   unchanged: unchanged, examples: action == "query" ? Array(hits.prefix(OrganizePreview.listMax)) : hits, note: note,
                                   blocked: action != "query" && hits.count == unchanged ? "没有要改的文章" : nil,
                                   changePaths: action == "add_tag" ? hits.filter { !$0.full.tags.contains(want) }.map(\.rel)
                                       : action == "remove_tag" ? hits.filter { $0.full.tags.contains(want) }.map(\.rel) : [])
        }
    }
}
