import Foundation

/// 备注的纯逻辑（只用 Foundation，能用 swiftc 单独编；tests/test_remarks_ios.py 按场景跑）。规格 docs/规格-备注与智能助手.md。
///
/// - 剪藏、论文、剪藏写法的信息文章：备注在文件里，头 `note:` 和正文 `- 备注：` 两处一起改（noted）。走现有的 save 通路。
/// - 播客单集、演讲、旧写法信息文章、各种来源文件夹：电脑的 Spark/.remarks.json 里。手机写走任务 remark_set（task），
///   先记一份「待交副本」（Overlay）让界面马上显示，交完、同步回来再删（settle）。
/// 冲突只有一套规则：电脑的值保留，手机的值另存；手机上显示冲突，让人选「用我的」或「用电脑的」。
enum RemarkOps {
    /// 备注任务的队列路径：同一路径的任务按入队先后一件件交，连着改两次，旧的不会后到盖掉新的
    static let queuePath = "remark"
    static let taskType = "remark_set"
    /// 一条备注最长多少字（码位，同电脑 clip_capture 的 2000）；超长拒绝，不截断
    static let maxLen = 2000

    // MARK: 规范化

    /// 去首尾空白，换行换成空格（电脑 base_note 比较用的就是这一种写法）
    static func normalize(_ s: String) -> String {
        // 同电脑 core/remarks.py：去首尾空白，再把「换行和两边的空白」整个换成一个空格
        let trimmed = s.trimmingCharacters(in: .whitespacesAndNewlines)
            .replacingOccurrences(of: "\r\n", with: "\n").replacingOccurrences(of: "\r", with: "\n")
        return trimmed.replacingOccurrences(of: "\\s*\\n\\s*", with: " ", options: .regularExpression)
    }

    /// 比较两条备注是不是一回事：空白连续的几个压成一个，再比（电脑和手机对「多个换行」的换法不同也不会误判成改过）
    static func same(_ a: String, _ b: String) -> Bool { squash(a) == squash(b) }

    static func squash(_ s: String) -> String {
        s.split(whereSeparator: { $0.isWhitespace || $0.isNewline }).joined(separator: " ")
    }

    static func length(_ s: String) -> Int { s.unicodeScalars.count }

    enum Check: Equatable {
        case ok(String)        // 规范化以后的备注（空串：清除）
        case tooLong(Int)      // 规范化以后的字数
    }

    static func check(_ raw: String) -> Check {
        let n = normalize(raw)
        let c = length(n)
        return c > maxLen ? .tooLong(c) : .ok(n)
    }

    /// 12 位十六进制（电脑按它认重发）
    static func newOpID() -> String {
        String(UUID().uuidString.lowercased().replacingOccurrences(of: "-", with: "").prefix(12))
    }

    static func isOpID(_ s: String) -> Bool { s.count == 12 && s.allSatisfy { "0123456789abcdef".contains($0) } }

    // MARK: 目标

    /// 备注挂在谁身上：一期（folder + 条目 id）或来源文件夹（rel）。folder、rel 都相对 Spark/、NFC
    struct Target: Codable, Equatable, Hashable {
        var kind: String       // "item" 或 "source"
        var folder = ""
        var id = ""
        var rel = ""

        static func item(folder: String, id: String) -> Target { Target(kind: "item", folder: RemarkIndex.nfc(folder), id: id) }
        static func source(rel: String) -> Target { Target(kind: "source", rel: RemarkIndex.nfc(rel)) }

        /// 覆盖表里的键
        var key: String { kind == "item" ? "item|\(folder)|\(id)" : "source|\(rel)" }

        /// 交给电脑的 target 对象
        var json: [String: Any] {
            kind == "item" ? ["kind": "item", "folder": folder, "id": id] : ["kind": "source", "rel": rel]
        }
    }

    /// 交给电脑的任务：{type, op_id, target, note, base_note}。note 空串：清除。base_note：写的时候看到的旧备注
    static func task(opID: String, target: Target, note: String, base: String) -> [String: Any] {
        ["type": taskType, "op_id": opID, "target": target.json, "note": note, "base_note": base]
    }

    /// 任务页上的标题（不带备注原文）
    static func title(_ what: String, clear: Bool) -> String { clear ? "清除备注：\(what)" : "备注：\(what)" }

    // MARK: 待交副本和落定

    /// 手机写了、还没落定的一条备注（存在 App 自己的存储里，不在笔记库里）
    struct Overlay: Codable, Equatable {
        var target: Target
        var note: String              // 新值；空串：清除
        var base: String              // 写的时候看到的旧备注（重交「用我的」时换成电脑的 cur）
        var opID: String
        var queueID: String?          // 排进队列的那件；nil：没排进去（没配对）
        var at: Double
        var conflict: String?         // 电脑回 conflict 时，电脑上现在的备注
        var local: Bool?              // 解除配对时没交出去：只在这台手机上
        var key: String { target.key }
    }

    /// 一件任务的终结记录（ServerTasks.Record 里用得上的几项）
    struct Record: Equatable {
        var accepted: Bool            // 交成功（服务端任务号不空）
        var failed: String?           // 电脑没收（400）的原因
        var local: Bool               // 解除配对时没交、只留在这台手机上
        var status: String?           // 回包 result.status：applied / same / conflict
        var cur: String?              // 回包 result.cur
        var at: Double
    }

    enum Settled: Equatable {
        case keep                     // 还在等：在队列里、交上去了等同步带回来
        case local                    // 没交给电脑（没配对、解除了配对）：副本留着，界面说明
        case drop                     // 落定：以笔记库里的为准
        case conflict(String)         // 电脑上改过：副本留着，给人选
        case rejected(String)         // 电脑没接受：副本删掉，说明原因
    }

    /// 一条待交副本现在怎么样。synced：笔记库里（.remarks.json 同步来的）这个键现在的值，没有是空串
    static func settle(_ o: Overlay, synced: String, queued: Set<String>, record: Record?, lastSync: Double?) -> Settled {
        if let c = o.conflict { return .conflict(c) }          // 要人选，不自己落定
        guard let q = o.queueID else { return .local }
        if let r = record {
            if r.local { return .local }
            if let f = r.failed { return .rejected(f.isEmpty ? "没说原因" : f) }
        }
        if queued.contains(q) { return .keep }
        if let r = record {
            switch r.status {
            case "applied", "same": return .drop
            case "conflict": return .conflict(r.cur ?? "")
            default: break
            }
        }
        // 同步来的值已经等于手机写的：落定（清除要等任务有了结果，空值也可能是还没同步）
        if !o.note.isEmpty, same(synced, o.note) { return .drop }
        if let r = record, r.accepted, let last = lastSync, last > r.at, same(synced, o.note) { return .drop }
        return .keep
    }

    /// 界面上显示的备注：有待交副本用它，没有用笔记库里的
    static func displayed(synced: String, overlay: Overlay?) -> String { overlay?.note ?? synced }

    // MARK: 文件头和正文里的备注（剪藏、论文、剪藏写法的信息文章）

    /// 文件头里的 note（JSON 转义的字符串还原；同 Clips.frontmatter）
    static func headNote(_ text: String) -> String {
        guard let (start, end, lines) = headRange(text) else { return "" }
        for line in lines[start..<end] where line.hasPrefix("note:") {
            var v = line.dropFirst(5).trimmingCharacters(in: .whitespaces)
            if v.hasPrefix("\""), let data = v.data(using: .utf8),
               let s = try? JSONSerialization.jsonObject(with: data, options: .fragmentsAllowed) as? String { v = s }
            return v
        }
        return ""
    }

    /// 正文里「- 备注：」那一行的字（来源行之后、第一个「## 」之前）；没有是 nil
    static func bodyNote(_ text: String) -> String? {
        guard let (_, end, lines) = headRange(text), let i = bodyLine(lines, from: end + 1) else { return nil }
        return String(lines[i].dropFirst(Self.bodyPrefix.count)).trimmingCharacters(in: .whitespaces)
    }

    /// 这一篇现在的备注：头和正文不一致时以正文行为准（头里的换行比较前先换成空格）
    static func fileNote(_ text: String) -> String {
        bodyNote(text) ?? normalize(headNote(text))
    }

    static let bodyPrefix = "- 备注："

    /// 头和正文两处是否一致（头里的换行先换成空格）
    static func fileNoteAgrees(_ text: String) -> Bool {
        same(headNote(text), bodyNote(text) ?? "")
    }

    /// 改备注：文件头 `note:` 一行和正文来源行那一块里的 `- 备注：` 一行一起改，别的字节不动；空备注两处都删。
    /// 头里：有 note 行就原地换（JSON 写法，斜杠不转义），没有就加在文件头最后；正文里：有「- 备注：」行就原地换，
    /// 没有就加在来源行连着的那几行「- 」后面（没有来源行就加在「# 标题」后面）。只在第一个「## 」之前找，文章正文里的同名行不碰。
    /// 没有文件头的文件原样返回
    static func noted(_ text: String, _ note: String) -> String {
        let n = normalize(note)
        guard let (start, end, lines0) = headRange(text) else { return text }
        var lines = lines0
        // 先改正文（行号在文件头后面，不影响文件头的行号）
        let bodyFrom = end + 1
        let metaEnd = firstSection(lines, from: bodyFrom)
        if let i = bodyLine(lines, from: bodyFrom) {
            if n.isEmpty { lines.remove(at: i) } else { lines[i] = bodyPrefix + n }
        } else if !n.isEmpty {
            if let s = (bodyFrom..<metaEnd).first(where: { lines[$0].hasPrefix("- 来源：") }) {
                var j = s
                while j + 1 < metaEnd, lines[j + 1].hasPrefix("- ") { j += 1 }
                lines.insert(bodyPrefix + n, at: j + 1)
            } else if let t = (bodyFrom..<metaEnd).first(where: { lines[$0].hasPrefix("# ") }) {
                lines.insert(contentsOf: ["", bodyPrefix + n], at: t + 1)
            }
        }
        // 再改文件头
        let old = (start..<end).filter { lines[$0].hasPrefix("note:") }
        for i in old.reversed() { lines.remove(at: i) }
        if !n.isEmpty {
            lines.insert("note: \(yaml(n))", at: old.first ?? end - old.count)
        }
        return lines.joined(separator: "\n")
    }

    /// 文件头里的字符串：JSON 写法，斜杠不转义（同 Clips.yaml、电脑 clip_compose.yaml）
    static func yaml(_ s: String) -> String {
        let data = (try? JSONSerialization.data(withJSONObject: s, options: [.fragmentsAllowed, .withoutEscapingSlashes])) ?? Data("\"\"".utf8)
        return String(decoding: data, as: UTF8.self)
    }

    /// 文件头在哪几行：返回 (第一行文件头内容的行号, 收尾的 --- 的行号, 全部的行)
    private static func headRange(_ text: String) -> (Int, Int, [String])? {
        let lines = text.components(separatedBy: "\n")
        guard lines.first == "---", let end = lines.dropFirst().firstIndex(of: "---") else { return nil }
        return (1, end, lines)
    }

    /// 文件头后面第一个「## 」小标题的行号（没有就是文件末尾）
    private static func firstSection(_ lines: [String], from: Int) -> Int {
        (from..<lines.count).first { lines[$0].hasPrefix("## ") } ?? lines.count
    }

    /// 同电脑 core/remarks._body_block：文件头后第一个非空行是「# 标题」，标题后（隔开空行）连着的「- 」说明行里找「- 备注：」。
    /// 没有「# 标题」就是 nil（电脑读不到的，手机也不认），说明块以外的同名行不碰
    private static func bodyLine(_ lines: [String], from: Int) -> Int? {
        var i = from
        while i < lines.count, lines[i].trimmingCharacters(in: .whitespaces).isEmpty { i += 1 }
        guard i < lines.count, lines[i].hasPrefix("# ") else { return nil }
        i += 1
        while i < lines.count, lines[i].trimmingCharacters(in: .whitespaces).isEmpty { i += 1 }
        while i < lines.count, lines[i].hasPrefix("- ") {
            if lines[i].hasPrefix(bodyPrefix) { return i }
            i += 1
        }
        return nil
    }
}
