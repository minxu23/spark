import Foundation
import SwiftUI

/// 手机本地执行 edit_front、replace_text、set_note 的执行和撤销（判断都在 AgentFileOps.swift，这里管读写）。
///
/// 写文件：每篇先存撤销快照，再走 Vault.saveEdited（原子写、记待确认修改、交给电脑覆盖），
/// 跟手机上手动改文档、划线、批注是同一条路；没连电脑也能执行，连上后自动交。不排 agent_op 任务。
/// 快照存在 App 自己的存储（agent-file-ops.json，不在笔记库里），最近 20 次。
/// set_note 写在文件里的（剪藏、论文、信息文章）走同一条路；单集、来源的备注在电脑的 .remarks.json 里，
/// 手机只能走手动写备注的老通道 RemarkStore.save（任务 remark_set，要配对），撤销也走它。
@MainActor
@Observable
final class AgentFileOpStore {
    static let shared = AgentFileOpStore()
    typealias Failure = OrganizeRules.Failure

    private(set) var records: [AgentFileOps.Record] = []
    /// 正在执行、正在撤销的卡片或记录：状态放在这里（不放在列表行的 @State 里），行重建、滚出去再滚回来都丢不了
    private(set) var gate = AgentFileOps.Gate()
    /// set_note 卡片上显示的旧备注（卡片 id → 备注）：plan 里没有 base_note 时拿它当基准
    private var shownNotes: [String: String] = [:]
    /// 记录文件存不下时的一句说明
    private(set) var problem: String?

    init() { records = Self.load() }

    nonisolated static var url: URL { Fixture.support(URL.applicationSupportDirectory).appending(path: "agent-file-ops.json") }

    /// 坏文件挪边（agent-file-ops.json.bad-<秒>），当空
    private static func load() -> [AgentFileOps.Record] {
        guard let data = try? Data(contentsOf: url) else { return [] }
        guard let list = AgentFileOps.parse(data) else {
            try? FileManager.default.moveItem(at: url, to: url.appendingPathExtension("bad-\(Int(Date().timeIntervalSince1970))"))
            return []
        }
        return list
    }

    @discardableResult
    private func persist() -> Bool {
        do {
            try FileManager.default.createDirectory(at: Self.url.deletingLastPathComponent(), withIntermediateDirectories: true)
            try AgentFileOps.encode(records).write(to: Self.url, options: .atomic)
            problem = nil
            return true
        } catch {
            problem = "撤销记录存不下：\(error.localizedDescription)"
            return false
        }
    }

    func record(_ id: String) -> AgentFileOps.Record? { records.first { $0.id == id } }

    /// 这张卡片（或这条记录）正在执行、撤销
    func busy(_ id: String) -> Bool { gate.isBusy(id) }
    func busy(_ card: UUID) -> Bool { gate.isBusy(card.uuidString) }

    func rememberShown(_ card: UUID, note: String?) { shownNotes[card.uuidString] = note }

    /// 卡片接上记录：只在还没有记录时写。已经有了就不覆盖，不然第一次的撤销就找不到了
    private func link(_ card: UUID, _ id: String, summary: String? = nil) {
        AgentChat.shared.update(card) {
            guard $0.localOpID == nil else { return }
            $0.localOpID = id; $0.runError = nil; $0.summary = summary
        }
    }

    private func fail(_ card: UUID, _ message: String) { AgentChat.shared.update(card) { $0.runError = message } }

    /// 进闸：这张卡已经有记录、或正在执行，不能再来一次
    private func enter(_ card: UUID) -> Bool {
        if AgentChat.shared.card(card)?.localOpID != nil { return false }
        return gate.begin(card.uuidString)
    }

    // MARK: 卡片点「执行」

    /// edit_front、replace_text：卡片点「执行」。结果和错误都记在卡片上（界面在不在都一样）
    func runFiles(card: UUID, plan: [String: Any], selected: [String: String], said: String, title: String, store: OrganizeStore) async {
        guard enter(card) else { return }
        defer { gate.end(card.uuidString) }
        do {
            let rec = try await executeFiles(plan, selected: selected, said: said, title: title, store: store)
            link(card, rec.id)
        } catch let e as Failure { fail(card, e.message) } catch { fail(card, error.localizedDescription) }
    }

    /// set_note：卡片点「执行」
    func runNote(card: UUID, plan: [String: Any], said: String, title: String, store: OrganizeStore) async {
        guard enter(card) else { return }
        defer { gate.end(card.uuidString) }
        do {
            let base = AgentFileOps.effectiveBase(base: plan["base_note"] as? String, shown: shownNotes[card.uuidString])
            if let rec = try await executeNote(plan, base: base, said: said, title: title, store: store) {
                link(card, rec.id)
            } else {
                link(card, "none", summary: "备注没有变化，没改")
            }
        } catch let e as Failure { fail(card, e.message) } catch { fail(card, error.localizedDescription) }
    }

    private func update(_ id: String, _ change: (inout AgentFileOps.Record) -> Void) {
        guard let i = records.firstIndex(where: { $0.id == id }) else { return }
        change(&records[i])
    }

    private func drop(_ id: String) { records.removeAll { $0.id == id } }

    private func now() -> Double { Date().timeIntervalSince1970 }

    // MARK: edit_front、replace_text

    /// 执行：selected 是用户勾选的篇（路径 → 预览时那份全文的 sha）。返回记录；一篇都没改抛 Failure（说明原因）
    func executeFiles(_ plan: [String: Any], selected: [String: String], said: String, title: String, store: OrganizeStore) async throws -> AgentFileOps.Record {
        guard let vault = store.agentVault else { throw Failure(message: "笔记库还没载入") }
        let read: (String) -> String? = { store.agentRead($0) }
        let prep = try AgentFileOps.prepare(plan, expect: selected, read: read, stale: { store.agentStale($0) })
        guard !prep.edits.isEmpty else {
            let why = prep.skipped.prefix(3).map { "\($0.path.split(separator: "/").last.map(String.init) ?? $0.path)：\($0.reason)" }.joined(separator: "；")
            throw Failure(message: "一篇都没改。" + why)
        }
        var rec = AgentFileOps.Record(id: AgentFileOps.newID(), action: plan["action"] as? String ?? "", title: title, said: String(said.prefix(2000)), at: now())
        rec.files = AgentFileOps.files(of: prep.edits)
        rec.skipped = prep.skipped
        rec.hits = prep.totalHits
        rec.writing = true
        // 先存快照：存不下就一篇都不改
        records = AgentFileOps.trimmed(records + [rec])
        guard persist() else {
            drop(rec.id)
            throw Failure(message: (problem ?? "撤销记录存不下") + "，没有改文章")
        }
        var done: [AgentFileOps.Edit] = []
        var failed: [AgentFileOps.Skip] = []
        for e in prep.edits {
            // 写之前再核对一次：这一篇手机上现在的全文还是预览时那份（核对和 saveEdited 之间没有等待）
            guard let cur = read(e.path), AgentOps.sha(cur) == e.oldSha else {
                failed.append(.init(path: e.path, reason: "刚才又被改过，这篇没改")); continue
            }
            guard !store.agentStale(e.path) else { failed.append(.init(path: e.path, reason: AgentOps.staleReason)); continue }
            var err: Error?
            do { try await vault.saveEdited(path: "Spark/" + e.path, text: e.new, from: cur) } catch { err = error }
            if let after = read(e.path), AgentOps.sha(after) == e.newSha {
                done.append(e)      // 文件已经是新文（交给电脑那步出错也算改了，撤销能还原）
            } else {
                failed.append(.init(path: e.path, reason: "写不进去" + (err.map { "：\($0.localizedDescription)" } ?? "")))
            }
        }
        update(rec.id) {
            $0.files = AgentFileOps.files(of: done)
            $0.hits = done.reduce(0) { $0 + $1.hits }
            $0.skipped = prep.skipped + failed
            $0.writing = false
        }
        guard !done.isEmpty else {
            drop(rec.id)
            persist()
            throw Failure(message: "一篇都没改。" + failed.prefix(3).map(\.reason).joined(separator: "；"))
        }
        persist()
        return record(rec.id) ?? rec
    }

    // MARK: set_note

    enum NoteRoute: Equatable {
        case file(String)                          // 备注写在文件里：相对 Spark/ 的路径
        case side(RemarkOps.Target, String)        // 单集、来源：电脑的 .remarks.json，手机走老通道；字符串是备注面板上的名字
        case refuse(String)
    }

    /// 备注写在哪（同电脑 core/remarks.locate）：
    /// 剪藏、论文的文件里；信息文章要「有文件头、不是旧写法」才写文件里，不然在电脑的旁路文件（单集的备注）；认不出的拒绝。
    /// 信息文章没下载到手机上、或手机上是旧副本时，判断不了写哪里，拒绝（不猜）
    func noteRoute(kind: String, path: String, store: OrganizeStore) -> NoteRoute {
        if kind == "source" {
            let name = store.sources.first { $0.rel.precomposedStringWithCanonicalMapping == path.precomposedStringWithCanonicalMapping }?.name ?? path
            return .side(.source(rel: path), name)
        }
        guard let m = store.member(path) else { return .refuse("找不到这篇文章") }
        switch m.item {
        case .doc:
            let full = "Spark/" + m.rel
            if PathRules.isClip(full) { return .file(m.rel) }
            guard PathRules.isFeedArticle(full) else { return .refuse("这个位置不能写备注") }
            switch feedRoute(rel: m.rel, store: store) {
            case .refuse(let why): return .refuse(why)
            case .file: return .file(m.rel)
            case .side:
                // 旧写法的信息文章：备注挂在它的单集上
                for other in store.members {
                    if case .episode(let e) = other.item, let a = e.articlePath, (a.hasPrefix("Spark/") ? a : "Spark/" + a) == full {
                        return .side(RemarkStore.target(e), e.title)
                    }
                }
                return .refuse("这篇是旧写法，手机上写不了备注")
            }
        case .episode(let e):
            if e.kind == .track, let a = e.articlePath {
                let full = a.hasPrefix("Spark/") ? a : "Spark/" + a
                if PathRules.isFeedArticle(full) {
                    let rel = String(full.dropFirst(6))
                    switch feedRoute(rel: rel, store: store) {
                    case .refuse(let why): return .refuse(why)
                    case .file: return .file(rel)
                    case .side: return .side(RemarkStore.target(e), e.title)
                    }
                }
            }
            return .side(RemarkStore.target(e), e.title)
        }
    }

    /// 信息文章的备注在文件里（file）还是旁路文件（side）：读手机上这篇的全文，用电脑同一条判断
    private func feedRoute(rel: String, store: OrganizeStore) -> NoteRoute {
        if store.agentStale(rel) { return .refuse(AgentOps.staleReason) }
        guard let text = store.agentRead(rel) else { return .refuse("这篇还没下载到手机上，写不了备注") }
        return AgentFileOps.feedFileBacked(text) ? .file(rel) : .side(.source(rel: rel), "")
    }

    /// 卡片上显示的旧备注；读不到是 nil
    func oldNote(_ route: NoteRoute, store: OrganizeStore) -> String? {
        switch route {
        case .file(let rel): return store.agentRead(rel).map(RemarkOps.fileNote)
        case .side(let t, _): return RemarkStore.shared.note(t)
        case .refuse: return nil
        }
    }

    /// 执行 set_note。返回 nil：备注本来就是这样，没有变化；否则是记录
    func executeNote(_ plan: [String: Any], base: String?, said: String, title: String, store: OrganizeStore) async throws -> AgentFileOps.Record? {
        guard let t = plan["target"] as? [String: Any], let kind = t["kind"] as? String, let path = t["path"] as? String,
              let note = plan["note"] as? String else { throw Failure(message: "指令不完整") }
        var rec = AgentFileOps.Record(id: AgentFileOps.newID(), action: "set_note", title: title, said: String(said.prefix(2000)), at: now())
        switch noteRoute(kind: kind, path: path, store: store) {
        case .refuse(let why):
            throw Failure(message: why)
        case .file(let rel):
            guard let vault = store.agentVault else { throw Failure(message: "笔记库还没载入") }
            guard !store.agentStale(rel) else { throw Failure(message: AgentOps.staleReason) }
            guard let text = store.agentRead(rel) else { throw Failure(message: "这篇还没下载到手机上，写不了备注") }
            switch AgentFileOps.fileNote(text, note: note, base: base) {
            case .same: return nil
            case .conflict: throw Failure(message: AgentFileOps.conflictMessage)
            case .refuse(let why): throw Failure(message: why)
            case .write(let new):
                rec.note = .init(route: "file", path: rel, target: nil, old: RemarkOps.fileNote(text), new: note)
                rec.files = [.init(path: rel, before: text, beforeSha: AgentOps.sha(text), afterSha: AgentOps.sha(new))]
                rec.writing = true
                records = AgentFileOps.trimmed(records + [rec])
                guard persist() else { drop(rec.id); throw Failure(message: (problem ?? "撤销记录存不下") + "，没有写备注") }
                var err: Error?
                do { try await vault.saveEdited(path: "Spark/" + rel, text: new, from: text) } catch { err = error }
                guard let after = store.agentRead(rel), AgentOps.sha(after) == AgentOps.sha(new) else {
                    drop(rec.id); persist()
                    throw Failure(message: "写不进去" + (err.map { "：\($0.localizedDescription)" } ?? ""))
                }
                update(rec.id) { $0.writing = false }
                persist()
                return record(rec.id)
            }
        case .side(let target, let what):
            let shown = RemarkStore.shared.note(target)
            switch AgentFileOps.decide(cur: shown, base: base, new: note) {
            case .same: return nil
            case .conflict: throw Failure(message: AgentFileOps.conflictMessage)
            case .write: break
            }
            // 老通道：先记副本让界面马上显示，再排 remark_set 任务（要配对）
            let out = RemarkStore.shared.save(target, raw: note, what: what)
            guard out == .saved else { throw Failure(message: out.message ?? "没存上") }
            rec.note = .init(route: "side", path: path, target: target, old: shown, new: note)
            records = AgentFileOps.trimmed(records + [rec])
            persist()
            return rec
        }
    }

    // MARK: 撤销

    /// 撤销一次本地操作。返回 nil：做完了；否则是没能（全部）还原的原因。
    /// 没还原的那几篇留在记录里，记录不标「已撤销」，可以再点一次。正在撤销时再点没有用（闸）
    @discardableResult
    func undo(_ id: String, store: OrganizeStore) async -> String? {
        guard let rec = record(id), !rec.undone else { return nil }
        guard gate.begin(id) else { return nil }
        defer { gate.end(id) }
        guard let vault = store.agentVault else { return "笔记库还没载入" }
        let read: (String) -> String? = { store.agentRead($0) }
        var skipped: [AgentFileOps.Skip] = []
        var restored = 0
        if let n = rec.note, n.route == "side", let target = n.target {
            guard RemarkOps.same(RemarkStore.shared.note(target), n.new) else { return "备注后来又改过，没还原" }
            let out = RemarkStore.shared.save(target, raw: n.old, what: "撤销")
            guard out == .saved else { return out.message ?? "没存上" }
            restored = 1
        } else if let n = rec.note {
            guard let text = read(n.path) else { return "这篇已经不在手机上了" }
            switch AgentFileOps.fileNoteUndo(text, rec: n) {
            case .refuse(let why): return why
            case .same, .conflict: restored = 1
            case .write(let new):
                try? await vault.saveEdited(path: "Spark/" + n.path, text: new, from: text)
                guard let after = read(n.path), AgentOps.sha(after) == AgentOps.sha(new) else { return "没还原：写不进去" }
                restored = 1
            }
        } else {
            let (todo, skip) = AgentFileOps.undoPrepare(rec, read: read)
            skipped = skip
            for r in todo {
                // 写之前再核对一次，核对和 saveEdited 之间没有等待
                guard let cur = read(r.path), cur == r.current else { skipped.append(.init(path: r.path, reason: "这篇后来又改过，没还原")); continue }
                try? await vault.saveEdited(path: "Spark/" + r.path, text: r.text, from: cur)
                if let after = read(r.path), after == r.text { restored += 1 } else { skipped.append(.init(path: r.path, reason: "写不进去，没还原")) }
            }
        }
        let fin = AgentFileOps.undoFinish(restored: restored, skipped: skipped)
        update(id) {
            $0.undone = fin.done
            $0.undoSkipped = fin.done ? skipped : skipped.filter { !$0.reason.hasPrefix("这篇没有改过") }
            if fin.done { $0.writing = false }
        }
        persist()
        return fin.message
    }
}
