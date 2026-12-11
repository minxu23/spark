import Foundation

/// 手机上执行过的整理操作的状态机（纯函数，只用 Foundation 和 OrganizeRules.swift）：
/// 现在生效的规则怎么算、一件操作什么时候算落定、撤销怎么做、改名和综述的待交副本什么时候删。
/// OrganizeStore 只管读写文件和队列，判断都在这里；tests/test_organize_ops.py 用 swiftc 单独编、按场景跑。

/// 手机上执行过的一条整理（存在 App 自己的存储 organize-ops.json 里）
struct OrganizeOp: Codable, Identifiable, Equatable {
    var id: String               // op_id：12 位十六进制
    var action: String
    var plan: String             // 交给 Mac 的 plan（JSON 文字）
    var said: String
    var at: Double
    var ruleID: String?
    var ruleJSON: String?        // fold：新规则；delete_rule：删掉的那条（撤销时放回）
    var name: String?            // 组名或标签名（给人看）
    var queueID: String?
    var undoQueueID: String?
    var undone = false
    var settled = false
    /// 服务端回 noop（fold 的条件 Mac 上已经有了、要删的规则 Mac 上已经没了）：本机不叠加
    var noop = false
    /// 解除配对时还没交的：没交给 Mac，只在这台手机上
    var localOnly = false
    /// Mac 没收（400）时的原因
    var rejected: String?

    init(id: String, action: String, plan: String, said: String, at: Double) {
        self.id = id; self.action = action; self.plan = plan; self.said = said; self.at = at
    }

    // 后加的字段旧文件里没有：缺了给默认值，不能整份解不开（那样 loadOps 返回空、下次保存就把全部操作覆盖掉）
    init(from d: Decoder) throws {
        let c = try d.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        action = try c.decode(String.self, forKey: .action)
        plan = try c.decodeIfPresent(String.self, forKey: .plan) ?? "{}"
        said = try c.decodeIfPresent(String.self, forKey: .said) ?? ""
        at = try c.decodeIfPresent(Double.self, forKey: .at) ?? 0
        ruleID = try c.decodeIfPresent(String.self, forKey: .ruleID)
        ruleJSON = try c.decodeIfPresent(String.self, forKey: .ruleJSON)
        name = try c.decodeIfPresent(String.self, forKey: .name)
        queueID = try c.decodeIfPresent(String.self, forKey: .queueID)
        undoQueueID = try c.decodeIfPresent(String.self, forKey: .undoQueueID)
        undone = try c.decodeIfPresent(Bool.self, forKey: .undone) ?? false
        settled = try c.decodeIfPresent(Bool.self, forKey: .settled) ?? false
        noop = try c.decodeIfPresent(Bool.self, forKey: .noop) ?? false
        localOnly = try c.decodeIfPresent(Bool.self, forKey: .localOnly) ?? false
        rejected = try c.decodeIfPresent(String.self, forKey: .rejected)
    }

    var isRule: Bool { action == "fold" || action == "delete_rule" }

    var rule: OrganizeRules.Rule? {
        guard let s = ruleJSON, let data = s.data(using: .utf8), let obj = try? JSONSerialization.jsonObject(with: data) else { return nil }
        return OrganizeRules.load(try? JSONSerialization.data(withJSONObject: ["rules": [obj]])).first
    }

    static func json(_ obj: [String: Any]) -> String {
        guard let d = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys, .withoutEscapingSlashes]) else { return "{}" }
        return String(decoding: d, as: UTF8.self)
    }
}

enum OrganizeOps {
    /// 整理指令、撤销、综述共用一个队列路径：按入队先后一件件到 Mac（综述排在建规则的指令后面，服务端才认得这条规则）
    static let queuePath = "organize"
    /// 改名的队列路径：连着改两次，旧名字不会后到盖掉新名字
    static let namePath = "agent/name"
    /// 这几种只走服务端：解除配对后不交回 GitHub 或发件箱（用户说的话、备注不进 Issue）。
    /// Shared/ServerTasks.swift 里还有一份同样的名单，两份要一致（tests/test_remarks_ios.py 核对）
    static let serverOnlyTypes: Set<String> = ["organize_plan", "organize_undo", "agent_name", "fold_digest", "remark_set", "agent_op"]

    /// 一件任务的终结记录（ServerTasks.Record 里用得上的几项）
    struct Record: Equatable {
        var queueID: String
        /// 交成功（服务端任务号不空）
        var accepted: Bool
        /// Mac 没收（终结的失败）的原因
        var failed: String?
        /// 解除配对时交回旧路的（没交给 Mac）
        var local: Bool
        /// 202 回包里的 result
        var result: [String: Any]?
        var at: Double
        static func == (a: Record, b: Record) -> Bool { a.queueID == b.queueID && a.accepted == b.accepted && a.failed == b.failed && a.local == b.local && a.at == b.at }
    }

    /// 现在生效的规则：文件里的，再叠上还没落定的本机操作（按执行先后）
    static func rules(file: [OrganizeRules.Rule], ops: [OrganizeOp]) -> [OrganizeRules.Rule] {
        var out = file
        for op in ops.sorted(by: { $0.at < $1.at }) where !op.settled && !op.noop {
            guard let id = op.ruleID else { continue }
            switch (op.action, op.undone) {
            case ("fold", false), ("delete_rule", true):
                if !out.contains(where: { $0.id == id }), let r = op.rule { out.append(r) }
            case ("fold", true), ("delete_rule", false):
                out.removeAll { $0.id == id }
            default: break
            }
        }
        return out
    }

    /// 按队列、终结记录、文件里的规则和上次同步成功的时刻，把能落定的操作标上落定。返回有没有改
    static func settle(_ ops: inout [OrganizeOp], file: [OrganizeRules.Rule], queued: Set<String>,
                       records: [String: Record], lastSync: Double?) -> Bool {
        var changed = false
        for i in ops.indices where !ops[i].settled {
            var op = ops[i]
            let ids = [op.queueID, op.undoQueueID].compactMap { $0 }
            // 解除配对时交回的：只在这台手机上，不再等 Mac
            if ids.contains(where: { records[$0]?.local == true }) && !op.localOnly {
                op.localOnly = true
            }
            if op.localOnly || op.queueID == nil {
                if !op.isRule { op.settled = true }   // 加标签、去标签没交出去：没什么要叠加的
                if op != ops[i] { ops[i] = op; changed = true }
                continue
            }
            let plan = op.queueID.flatMap { records[$0] }
            // Mac 没收：以文件为准，不再叠加
            if let f = plan?.failed { op.rejected = f; op.settled = true }
            // Mac 回 noop：本机不叠加（fold 换成 Mac 上已有那条的 id，撤销时按它）
            if let res = plan?.result, res["status"] as? String == "noop" {
                if op.action == "fold", !op.undone, let other = res["rule"] as? String, OrganizeRules.isRuleID(other), other != op.ruleID {
                    op.ruleID = other
                    if var raw = op.rule?.raw { raw["id"] = other; op.ruleJSON = OrganizeOp.json(raw) }
                }
                op.noop = true
                op.settled = true
            }
            if !op.settled {
                let pending = ids.contains(where: queued.contains)
                if !op.isRule {
                    if !pending { op.settled = true }
                } else if !pending, let id = op.ruleID {
                    let has = file.contains { $0.id == id }
                    if has == ((op.action == "fold") != op.undone) { op.settled = true }
                    // 兜底：任务都有终结记录，之后又从服务端同步成功过一次：以文件为准
                    let recs = ids.compactMap { records[$0] }
                    if recs.count == ids.count, recs.allSatisfy({ $0.accepted || $0.failed != nil }),
                       let last = lastSync, let latest = recs.map(\.at).max(), last > latest {
                        op.settled = true
                    }
                }
            }
            if op != ops[i] { ops[i] = op; changed = true }
        }
        return changed
    }

    /// 撤销以后这件操作的样子。noop 的不再叠加（Mac 上本来就是那样）；别的改成没落定，叠加出撤销后的状态
    static func undone(_ op: OrganizeOp) -> OrganizeOp {
        var o = op
        o.undone = true
        if !o.noop && !o.localOnly { o.settled = false }
        if o.localOnly { o.settled = !o.isRule }
        return o
    }

    /// delete_rule 要删的是本机一条还没落定的 fold：返回那条 fold 的操作（改成撤销它），不新建删除
    static func pendingFold(for ruleID: String, in ops: [OrganizeOp]) -> OrganizeOp? {
        ops.first { $0.action == "fold" && !$0.undone && !$0.settled && !$0.noop && $0.ruleID == ruleID }
    }

    // MARK: 改名、综述的待交副本

    enum Pending: Equatable {
        case keep                 // 还在等（在队列里、交上去了等同步带回来、没配对）
        case dropDone             // 交成功，之后又同步过：以笔记库里的为准
        case dropRejected(String) // Mac 没收：删掉副本，以电脑那份为准，给人一句说明
    }

    /// queue：排进队列的 id（空：没配对，一直留着）。saved：fold_digest 回包的 result.saved（false 也算没收）
    static func pending(queue: String, queued: Set<String>, record: Record?, lastSync: Double?) -> Pending {
        if queue.isEmpty || queued.contains(queue) { return .keep }
        guard let r = record else { return .keep }
        if r.local { return .keep }
        if let f = r.failed { return .dropRejected(f) }
        if let res = r.result, res["saved"] as? Bool == false {
            return .dropRejected((res["reason"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? "电脑没收")
        }
        if r.accepted, let last = lastSync, last > r.at { return .dropDone }
        return .keep
    }

    // MARK: 智能体的名字（core/agent_profile.clean_name）

    static let nameMax = 12
    /// 看不见的方向控制、零宽字符：U+202A–202E、U+2066–2069、U+200B–200F、U+FEFF
    static let invisible: Set<UInt32> = Set(Array(0x202A...0x202E) + Array(0x2066...0x2069) + Array(0x200B...0x200F) + [0xFEFF])

    /// 空白压成一个空格、去掉首尾后 1–12 个字（码位），不能带控制字符和看不见的字符；不合格是 nil
    static func cleanName(_ raw: Any?) -> String? {
        guard let s = raw as? String else { return nil }
        let n = OrganizeRules.strip(OrganizeRules.squashSpace(s))
        let c = OrganizeRules.count(n)
        guard c >= 1, c <= nameMax, !OrganizeRules.hasControl(n),
              !n.unicodeScalars.contains(where: { invisible.contains($0.value) }) else { return nil }
        return n
    }

    // MARK: 书架上的一篇算哪类条目（同电脑 core/tag_organize._entries）

    /// category：手机书架的分类（clip、paper、series、summit、track、note、report）；brief：是不是信息里的「简报」。
    /// 返回 _entries 的类型；随手记、报告、简报不是条目，给空串
    static func entryType(category: String, brief: Bool) -> String {
        switch category {
        case "clip": return "clip"
        case "paper": return "paper"
        case "series": return "episode"
        case "summit": return "talk"
        case "track": return brief ? "" : "track"
        default: return ""
        }
    }

    /// 一期节目的主文件（同 TagIndex.mainFile、电脑 tags.main_file）：notes/ → speech/ → transcripts/ 下按码位最小的；都没有取最小的
    static func mainFile(_ paths: [String]) -> String {
        for sub in ["notes", "speech", "transcripts"] {
            let hit = paths.filter { p in
                let c = p.split(separator: "/", omittingEmptySubsequences: false)
                return c.count >= 2 && c[c.count - 2] == sub
            }
            if let f = hit.min(by: OrganizeRules.less) { return f }
        }
        return paths.min(by: OrganizeRules.less) ?? ""
    }
}
