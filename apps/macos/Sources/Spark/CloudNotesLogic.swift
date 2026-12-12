import Foundation

/// 公共文章笔记（划线、批注、读后感、「N 人划过」）的纯逻辑：选区解析、按钮状态、分组、标记脚本的参数、错误提示。
/// 不依赖 SwiftUI、WebKit，单元测试直接验证。联网在共用的 CloudNotesAPI。
enum CloudNotesLogic {
    // MARK: 选区

    struct Selection: Equatable {
        /// 选中的文字（去首尾空白）
        let text: String
        /// 选中文字前面的几个字，已折成骨架、只留最后 40 个（PublicNoteRules.before）
        let before: String
    }

    /// 页面脚本 selection() 的返回：{"text": …, "before": …} 或 null。没选、只选了空白、格式不对：nil
    static func parseSelection(_ json: String?) -> Selection? {
        guard let json, let d = json.data(using: .utf8),
              let o = (try? JSONSerialization.jsonObject(with: d)) as? [String: Any],
              let raw = o["text"] as? String else { return nil }
        let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return nil }
        return Selection(text: text, before: PublicNoteRules.before(o["before"] as? String ?? ""))
    }

    // MARK: 按钮可用状态

    struct Buttons: Equatable {
        var highlight: Bool
        var note: Bool
        var reflection: Bool
    }

    /// available：这一篇能用笔记（公共文章、服务器取到了笔记）。划线、批注要先选字；读后感不用
    static func buttons(available: Bool, hasSelection: Bool, busy: Bool) -> Buttons {
        let on = available && !busy
        return Buttons(highlight: on && hasSelection, note: on && hasSelection, reflection: on)
    }

    // MARK: 分组

    struct Row: Equatable, Identifiable {
        let id: String
        let kind: CloudNoteKind
        let quote: String
        let text: String
        /// 别人的笔记才有
        let nickname: String?
        let isPublic: Bool
        /// 原文已变：服务端说找不到，或本地也定位不到（读后感没有原文，不算）
        let stale: Bool
        /// 在正文里有位置，能跳转
        let located: Bool
        let mine: Bool
    }

    struct Groups: Equatable {
        var reflection: Row?
        var mine: [Row] = []
        var others: [Row] = []
        static let empty = Groups()

        var count: Int { mine.count + others.count + (reflection == nil ? 0 : 1) }
    }

    static func kind(_ raw: String) -> CloudNoteKind { CloudNoteKind(rawValue: raw) ?? .note }

    /// 我的：读后感单列；划线、批注按正文位置排，找不到位置（原文已变）的排最后。别人的：读后感排在批注后面，各按发布时间新的在前
    static func groups(_ view: CloudNotesView, doc: PublicNoteDoc?) -> Groups {
        var g = Groups()
        var placed: [(Int, Int, Row)] = []
        for (i, n) in view.mine.enumerated() {
            let k = kind(n.kind)
            if k == .reflection { continue }
            let at = doc.flatMap { n.range(in: $0)?.lowerBound }
            let row = Row(id: n.id, kind: k, quote: n.quote, text: n.text, nickname: nil, isPublic: n.isPublic,
                          stale: n.stale || at == nil, located: at != nil, mine: true)
            placed.append((at ?? Int.max, i, row))
        }
        if let r = view.mine.filter({ kind($0.kind) == .reflection }).max(by: { $0.updatedAt < $1.updatedAt }) {
            g.reflection = Row(id: r.id, kind: .reflection, quote: "", text: r.text, nickname: nil, isPublic: r.isPublic, stale: false, located: false, mine: true)
        }
        g.mine = placed.sorted { ($0.0, $0.1) < ($1.0, $1.1) }.map { $0.2 }
        let others = view.others.sorted { $0.publishedAt > $1.publishedAt }.map { n -> Row in
            let k = kind(n.kind)
            let at = doc.flatMap { n.range(in: $0) }
            return Row(id: n.id, kind: k, quote: n.quote, text: n.text, nickname: n.nickname, isPublic: true,
                       stale: k != .reflection && at == nil, located: at != nil, mine: false)
        }
        g.others = others.filter { $0.kind != .reflection } + others.filter { $0.kind == .reflection }
        return g
    }

    // MARK: 标记脚本的参数

    /// 给页面脚本 apply() 的参数。自己的划线、批注：按选中文字搜，下标可信时带上骨架起点当提示（同一句出现多次时挑最近的）。
    /// 「N 人划过」：只有下标可信才画，用文章自己的片段搜；下标不可信不画。别人的批注不标，只登记位置给「点一条跳转」用。
    /// 原文已变（本地定位不到）的不标
    static func paintSpec(_ view: CloudNotesView, doc: PublicNoteDoc?) -> [String: Any] {
        var spans: [[String: Any]] = []
        for n in view.mine where kind(n.kind) != .reflection {
            guard let doc, n.range(in: doc) != nil else { continue }
            var s: [String: Any] = ["id": n.id, "paint": kind(n.kind) == .highlight ? "highlight" : "note", "quote": n.quote]
            if doc.trusted, let a = n.start { s["hint"] = a }
            spans.append(s)
        }
        for n in view.others where kind(n.kind) != .reflection {
            guard let doc, n.range(in: doc) != nil else { continue }
            var s: [String: Any] = ["id": n.id, "paint": "none", "quote": n.quote]
            if doc.trusted, let a = n.start { s["hint"] = a }
            spans.append(s)
        }
        if let doc {
            for (i, p) in view.people.enumerated() where !p.text.isEmpty && p.people >= 2 && doc.peopleRange(start: p.start, end: p.end) != nil {
                spans.append(["id": "people-\(i)", "paint": "people", "quote": p.text, "n": p.people, "hint": p.start, "len": p.end - p.start])
            }
        }
        return ["spans": spans]
    }

    /// 脚本 apply() 的返回：{"supported": Bool, "found": [id]}
    static func parseApply(_ json: String?) -> (supported: Bool, found: Set<String>)? {
        guard let json, let d = json.data(using: .utf8), let o = (try? JSONSerialization.jsonObject(with: d)) as? [String: Any] else { return nil }
        return (o["supported"] as? Bool ?? false, Set((o["found"] as? [String]) ?? []))
    }

    // MARK: 表单

    /// 批注、读后感输入框下面的计数：「12 / 2000」。按 NFC 后的字数，同服务端
    static func count(_ text: String, kind: CloudNoteKind) -> (used: Int, limit: Int, over: Bool) {
        let used = text.precomposedStringWithCanonicalMapping.trimmingCharacters(in: .whitespacesAndNewlines).unicodeScalars.count
        let limit = kind == .reflection ? CloudNoteRules.reflectionMax : CloudNoteRules.noteMax
        return (used, limit, used > limit)
    }

    static func countLabel(_ text: String, kind: CloudNoteKind) -> String {
        let c = count(text, kind: kind)
        return "\(c.used) / \(c.limit)"
    }

    /// 能不能保存：不空、不超限
    static func canSave(_ text: String, kind: CloudNoteKind, busy: Bool) -> Bool {
        !busy && CloudNoteRules.textProblem(kind: kind, text: text) == nil
    }

    // MARK: 错误

    /// 公开要先有昵称：共用层把 403 nickname_required 换成这句
    static func needsNickname(_ error: Error) -> Bool {
        (error as? CloudFormError)?.text == CloudNoteRules.nicknameText
    }

    /// 提示文字。引号、选区相关的错误码文字由共用层给（ambiguous_quote：「这句在文章里出现多次，请多选几个字」）
    static func message(_ error: Error) -> String { cloudMessage(error) }

    static let noSelection = "先在文章里选中一段文字"

    // MARK: 文案

    static func panelTitle(count: Int) -> String { count > 0 ? "笔记（\(count)）" : "笔记" }

    static func kindLabel(_ k: CloudNoteKind) -> String {
        switch k {
        case .highlight: return "划线"
        case .note: return "批注"
        case .reflection: return "读后感"
        }
    }

    static let staleLabel = "原文已变"
    static let socialTitle = "计入「N 人划过」"
}
