import Foundation

/// 智能体的三种文件类操作在手机本地执行的判断（纯函数，只用 Foundation，tests/test_agent_file_ops_ios.py 用 swiftc 单独编出来跑）：
/// edit_front、replace_text 改笔记库里的 .md；set_note 写在文件里的备注（剪藏、论文、信息文章）。
/// 写盘不在这里：AgentFileOpStore 先存撤销快照，再逐篇走 Vault.saveEdited（原子写、记待确认修改、交给电脑覆盖）。
///
/// 保护同电脑 core/agent_ops/files.py、writer.py：
/// - 只改用户勾选的篇；每篇执行前重读手机上现在的全文，sha256 跟预览时不一样的跳过；在现在的全文上重新算新文；
/// - 一次最多 50 篇、500 处；改前全文存进撤销快照（电脑存行级差异，手机存整篇原文，还原更稳）；
/// - 撤销：这篇现在的 sha 必须等于改完那一刻的 sha，才写回原文，写回后核对原文的 sha；不一样的跳过。
enum AgentFileOps {
    typealias Failure = OrganizeRules.Failure

    /// 撤销记录最多留几次（同电脑只能撤销最近 20 次）
    static let keepMax = 20
    /// 一次操作的撤销快照最多这么多字节；超了拒绝，不写
    static let snapshotMax = 8 * 1024 * 1024

    static func isLocal(_ action: String) -> Bool { AgentOps.localNames.contains(action) }

    // MARK: 记录

    struct Skip: Codable, Equatable {
        var path: String
        var reason: String
    }

    /// 一篇的撤销快照：改前全文、改前和改后的 sha
    struct File: Codable, Equatable {
        var path: String
        var before: String
        var beforeSha: String
        var afterSha: String
    }

    /// set_note 的撤销信息。route：file（写在文件里）或 side（单集、来源：RemarkStore 的老通道）
    struct NoteRec: Codable, Equatable {
        var route: String
        var path: String
        var target: RemarkOps.Target?
        var old: String
        var new: String
    }

    struct Record: Codable, Identifiable, Equatable {
        var id: String
        var action: String
        var title: String
        var said: String
        var at: Double
        var files: [File] = []
        var note: NoteRec?
        var skipped: [Skip] = []
        var hits = 0
        var undone = false
        /// 先存快照、还没写完时是 true；写完改 false。App 中途被关掉，下次读到 true 的，撤销照样按 sha 核对
        var writing = false
        var undoSkipped: [Skip] = []

        init(id: String, action: String, title: String, said: String, at: Double) {
            self.id = id; self.action = action; self.title = title; self.said = said; self.at = at
        }

        // 后加的字段旧文件里没有：缺了给默认值
        init(from d: Decoder) throws {
            let c = try d.container(keyedBy: CodingKeys.self)
            id = try c.decode(String.self, forKey: .id)
            action = try c.decode(String.self, forKey: .action)
            title = try c.decodeIfPresent(String.self, forKey: .title) ?? ""
            said = try c.decodeIfPresent(String.self, forKey: .said) ?? ""
            at = try c.decodeIfPresent(Double.self, forKey: .at) ?? 0
            files = try c.decodeIfPresent([File].self, forKey: .files) ?? []
            note = try c.decodeIfPresent(NoteRec.self, forKey: .note)
            skipped = try c.decodeIfPresent([Skip].self, forKey: .skipped) ?? []
            hits = try c.decodeIfPresent(Int.self, forKey: .hits) ?? 0
            undone = try c.decodeIfPresent(Bool.self, forKey: .undone) ?? false
            writing = try c.decodeIfPresent(Bool.self, forKey: .writing) ?? false
            undoSkipped = try c.decodeIfPresent([Skip].self, forKey: .undoSkipped) ?? []
        }
    }

    static func newID() -> String {
        String(UUID().uuidString.lowercased().replacingOccurrences(of: "-", with: "").prefix(12))
    }

    /// 最近 keepMax 次留着（旧的在前）
    static func trimmed(_ records: [Record]) -> [Record] { Array(records.suffix(keepMax)) }

    static func encode(_ records: [Record]) -> Data {
        let list = records.compactMap { r -> Any? in
            guard let d = try? JSONEncoder().encode(r) else { return nil }
            return try? JSONSerialization.jsonObject(with: d)
        }
        return (try? JSONSerialization.data(withJSONObject: ["version": 1, "records": list], options: [.sortedKeys])) ?? Data("{}".utf8)
    }

    /// 文件内容 → 记录。读不出来返回 nil（调用方挪边，不覆盖）
    static func parse(_ data: Data?) -> [Record]? {
        guard let data, let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let raw = obj["records"] as? [Any] else { return nil }
        return raw.compactMap { any in
            guard JSONSerialization.isValidJSONObject(any), let d = try? JSONSerialization.data(withJSONObject: any) else { return nil }
            return try? JSONDecoder().decode(Record.self, from: d)
        }
    }

    // MARK: edit_front、replace_text：执行前的核对和改写

    struct Edit: Equatable {
        let path: String
        let old: String
        let new: String
        let oldSha: String
        let newSha: String
        let hits: Int
    }

    struct Prepared: Equatable {
        var edits: [Edit] = []
        var skipped: [Skip] = []
        var totalHits = 0
        var snapshotBytes: Int { edits.reduce(0) { $0 + $1.old.utf8.count } }
    }

    /// 勾选的篇（expect：路径 → 预览时那份全文的 sha）逐篇核对并算新文，不写盘。
    /// 路径不合格、读不出来、没有文件头、sha 对不上、改不了：跳过并说明原因。超上限抛 Failure（一篇都不改）
    /// stale：这篇手机上是旧副本（电脑上有新版），跳过
    static func prepare(_ plan: [String: Any], expect: [String: String], read: (String) -> String?,
                        stale: (String) -> Bool = { _ in false }) throws -> Prepared {
        guard let action = plan["action"] as? String, action == "edit_front" || action == "replace_text" else {
            throw Failure(message: "这条不是改文章的操作")
        }
        if expect.count > AgentOps.editMax { throw Failure(message: "超过 \(AgentOps.editMax) 篇，请缩小范围") }
        var out = Prepared()
        for path in expect.keys.sorted(by: OrganizeRules.less) {
            guard AgentOps.pathOK(path) else { out.skipped.append(Skip(path: path, reason: "不是文章文件")); continue }
            guard let text = read(path) else { out.skipped.append(Skip(path: path, reason: "还没下载到手机上，没动")); continue }
            guard !stale(path) else { out.skipped.append(Skip(path: path, reason: AgentOps.staleReason)); continue }
            guard !text.hasPrefix("\u{FEFF}") else { out.skipped.append(Skip(path: path, reason: AgentOps.bomReason)); continue }
            guard text.hasPrefix("---\n") else { out.skipped.append(Skip(path: path, reason: "旧写法，没有文件头")); continue }
            guard AgentOps.sha(text) == expect[path] else { out.skipped.append(Skip(path: path, reason: "预览之后这篇又改过，没动")); continue }
            let new: String
            var hits = 0
            if action == "replace_text" {
                let r = AgentOps.replaceInText(text, find: plan["find"] as? String ?? "", replace: plan["replace"] as? String ?? "",
                                               caseSensitive: plan["case_sensitive"] as? Bool ?? false)
                guard !r.1.isEmpty else { out.skipped.append(Skip(path: path, reason: "没有要改的")); continue }
                new = r.0
                hits = r.1.count
            } else {
                guard let n = AgentOps.editFrontText(text, key: plan["key"] as? String ?? "", value: plan["value"] as? String ?? "") else {
                    out.skipped.append(Skip(path: path, reason: "改不了这一项")); continue
                }
                new = n
            }
            guard new != text else { out.skipped.append(Skip(path: path, reason: "没有要改的")); continue }
            out.edits.append(Edit(path: path, old: text, new: new, oldSha: AgentOps.sha(text), newSha: AgentOps.sha(new), hits: hits))
            out.totalHits += hits
        }
        if out.totalHits > AgentOps.hitsMax { throw Failure(message: "超过 \(AgentOps.hitsMax) 处（共 \(out.totalHits) 处），请缩小范围") }
        if out.snapshotBytes > snapshotMax { throw Failure(message: "改动太大，请缩小范围") }
        return out
    }

    /// 撤销快照：改完要改的那几篇（没改的不进）
    static func files(of edits: [Edit]) -> [File] {
        edits.map { File(path: $0.path, before: $0.old, beforeSha: $0.oldSha, afterSha: $0.newSha) }
    }

    // MARK: 撤销

    struct Restore: Equatable {
        let path: String
        let current: String
        let text: String
    }

    /// 逐篇核对：读得到、现在的 sha 等于改完那一刻的 sha、原文的 sha 对得上，才还原。其余跳过并说明
    static func undoPrepare(_ record: Record, read: (String) -> String?) -> (restores: [Restore], skipped: [Skip]) {
        var restores: [Restore] = [], skipped: [Skip] = []
        for f in record.files {
            guard let cur = read(f.path) else { skipped.append(Skip(path: f.path, reason: "文件已经不在手机上了")); continue }
            let now = AgentOps.sha(cur)
            if now == f.beforeSha { skipped.append(Skip(path: f.path, reason: "这篇没有改过，不用还原")); continue }
            guard now == f.afterSha else { skipped.append(Skip(path: f.path, reason: "这篇后来又改过，没还原")); continue }
            guard AgentOps.sha(f.before) == f.beforeSha else { skipped.append(Skip(path: f.path, reason: "还原对不上，没动")); continue }
            restores.append(Restore(path: f.path, current: cur, text: f.before))
        }
        return (restores, skipped)
    }

    /// 撤销做完以后：没还原的（改过了、文件没了、写不进去）留着，记录不标「已撤销」，用户可以再试。
    /// 只有「这篇没有改过」不算没还原。message：部分还原时的一句话
    static func undoFinish(restored: Int, skipped: [Skip]) -> (done: Bool, message: String?) {
        let left = skipped.filter { !$0.reason.hasPrefix("这篇没有改过") }
        if left.isEmpty { return (true, nil) }
        let why = left.prefix(3).map(\.reason).joined(separator: "；")
        if restored == 0 { return (false, why) }
        return (false, "还原了 \(restored) 篇，\(left.count) 篇没还原，可以再试：" + why)
    }

    // MARK: 执行中的闸

    /// 正在执行、撤销的卡片或记录（按 id）。状态放在 AgentFileOpStore 里，列表行重建也丢不了；
    /// begin 返回 false 就是已经在做，不能再进（执行按钮、撤销按钮都靠它防重复点）
    struct Gate: Equatable {
        private(set) var busy: Set<String> = []
        mutating func begin(_ id: String) -> Bool { busy.insert(id).inserted }
        mutating func end(_ id: String) { busy.remove(id) }
        func isBusy(_ id: String) -> Bool { busy.contains(id) }
    }

    // MARK: set_note

    /// 备注写在文件里还是旁路文件（同电脑 core/remarks.locate）：信息文章要有文件头，而且不是旧写法。
    /// 「## 正文」只出现在引用里的旧写法篇，按旧写法算（跟 core/feed_migrate.is_old_format 同一条）
    static func feedFileBacked(_ text: String) -> Bool { hasFrontmatter(text) && !isOldFormat(text) }

    /// core/clips.frontmatter 有内容：「---」开头、后面有「---」结尾，中间至少一行「键: 值」
    static func hasFrontmatter(_ text: String) -> Bool {
        guard text.hasPrefix("---\n") else { return false }
        let ns = text as NSString
        let end = ns.range(of: "\n---\n", options: [], range: NSRange(location: 4, length: ns.length - 4))
        guard end.location != NSNotFound else { return false }
        return ns.substring(with: NSRange(location: 4, length: end.location - 4)).split(separator: "\n", omittingEmptySubsequences: false).contains { $0.contains(":") }
    }

    /// core/feed_migrate.is_old_format：先有「## 小结」，后面有「## 原文」，「## 原文」前面没有「## 正文」
    static func isOldFormat(_ text: String) -> Bool {
        let ns = text as NSString
        let summary = "\n## 小结\n" as NSString, original = "\n## 原文\n", body = "\n## 正文\n"
        let s = ns.range(of: summary as String)
        guard s.location != NSNotFound else { return false }
        let from = s.location + summary.length - 1
        let o = ns.range(of: original, options: [], range: NSRange(location: from, length: ns.length - from))
        guard o.location != NSNotFound else { return false }
        return !ns.substring(to: o.location + 1).contains(body)
    }

    /// set_note 的基准：plan 里给了 base_note 用它，没给就用卡片上显示的旧备注（执行时现在的备注跟它不一样，就是别处改过了）
    static func effectiveBase(base: String?, shown: String?) -> String? { base ?? shown }

    enum Decision: Equatable {
        case same
        case conflict
        case write
    }

    /// 同电脑 remarks._decide：一样不写；给了 base_note 而现在的跟它不一样，是别处改过了，不写
    static func decide(cur: String, base: String?, new: String) -> Decision {
        if RemarkOps.same(cur, new) { return .same }
        if let base, !RemarkOps.same(cur, base) { return .conflict }
        return .write
    }

    static let conflictMessage = "这篇的备注在别处改过了，刷新后再写"
    static let noHeaderMessage = "这篇的文件没有文件头，手机上写不了备注"

    enum NoteResult: Equatable {
        case same
        case conflict
        case write(String)
        case refuse(String)
    }

    /// 备注写在文件里：现在的全文、新备注、plan 里的 base_note → 判断和新全文（头 note 和正文「- 备注：」一起改，别的字节不动）
    static func fileNote(_ text: String, note: String, base: String?) -> NoteResult {
        guard text.hasPrefix("---\n") else { return .refuse(noHeaderMessage) }
        let cur = RemarkOps.fileNote(text)
        switch decide(cur: cur, base: base, new: note) {
        case .conflict: return .conflict
        case .same where RemarkOps.fileNoteAgrees(text): return .same     // 头和正文不一致时，同电脑一样改写一次把两处对齐
        default:
            let new = RemarkOps.noted(text, note)
            return new == text ? .same : .write(new)
        }
    }

    /// 撤销备注（文件里）：现在的备注要等于当时写的那条，才写回原来的
    static func fileNoteUndo(_ text: String, rec: NoteRec) -> NoteResult {
        guard text.hasPrefix("---\n") else { return .refuse(noHeaderMessage) }
        guard RemarkOps.same(RemarkOps.fileNote(text), rec.new) else { return .refuse("备注后来又改过，没还原") }
        let new = RemarkOps.noted(text, rec.old)
        return new == text ? .same : .write(new)
    }

    // MARK: 卡片上的字

    /// 执行完的一句话
    static func resultLine(_ r: Record) -> String {
        switch r.action {
        case "set_note": return r.note?.new.isEmpty == true ? "已清除备注" : "已写好备注"
        default:
            var s = "已改 \(r.files.count) 篇"
            if r.hits > 0 { s += "，共 \(r.hits) 处" }
            if !r.skipped.isEmpty { s += "，跳过 \(r.skipped.count) 篇" }
            return s
        }
    }

    /// 撤销完的一句话
    static func undoLine(_ r: Record) -> String {
        if r.action == "set_note" { return "已撤销" }
        let n = r.files.count - r.undoSkipped.count
        return "已撤销：还原 \(max(0, n)) 篇" + (r.undoSkipped.isEmpty ? "" : "，\(r.undoSkipped.count) 篇没动")
    }
}
