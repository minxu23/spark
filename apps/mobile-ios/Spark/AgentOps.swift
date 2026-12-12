import Foundation
import CryptoKit

/// 智能助手的六种新操作（docs/规格-备注与智能助手.md §6.4、§6.9）：手机这一份的校验和本机预览。
/// 只用 Foundation、CryptoKit、OrganizeRules、RemarkOps、DocTime，tests/test_agent_ops_ios.py 用 swiftc 单独编出来跑。
///
/// - 校验规则、错误文字跟电脑 core/agent_ops/files.py、icons.py 一致：两边读同一份用例表 tests/fixtures/agent_ops_cases.json。
/// - 分两类：
///   手机本地执行（localNames）：set_note、edit_front、replace_text。改的是笔记库里的 .md，手机在本地改，走 Vault.saveEdited，
///   同步通道带回电脑（AgentFileOps.swift、AgentFileOpStore）。
///   交给电脑（macNames）：rename_source、set_icon、clear_icon。显示名和自选图标存在电脑的设置目录里（source-names.json、
///   source-icons/），不在笔记库，不同步；候选图要电脑生成。点「执行」排任务 agent_op（OrganizeStore.executeAgentOp）。
/// - 预览（replace_text、edit_front 的逐篇改前改后）用手机上现在的那份文章算；执行时逐篇再核对 sha（AgentFileOps.prepare）。
enum AgentOps {
    typealias Failure = OrganizeRules.Failure

    static let names = ["set_note", "rename_source", "edit_front", "replace_text", "set_icon", "clear_icon"]
    /// 手机本地执行的三种
    static let localNames = ["set_note", "edit_front", "replace_text"]
    /// 只能电脑执行的三种：来源显示名和自选图标存在电脑的设置目录里，手机同步不到
    static let macNames = ["rename_source", "set_icon", "clear_icon"]
    static let editMax = 50          // 一次最多改几篇（同电脑 EDIT_MAX）
    static let hitsMax = 500         // replace_text 一次最多几处
    static let findMax = 200
    static let showHits = 5          // 预览里每篇最多显示几处
    static let context = 30          // 每处前后各显示几个字
    static let frontKeys = ["title", "source", "author", "published", "tldr", "lang"]
    static let frontValueMax = 300
    static let frontForbidden = ["url", "clipped", "clipped_at", "published_at", "tags", "later", "starred", "pinned", "paid", "stub", "note"]
    static let notAllowedTypes = ["episode", "talk"]
    static let iconIDs = ["c1", "c2", "c3"]
    static let nameMax = 60

    static func isAgentOp(_ action: String) -> Bool { names.contains(action) }
    static func isLocal(_ action: String) -> Bool { localNames.contains(action) }

    /// 校验要对照的手机本地数据。nil：不查（共用用例表里纯参数的用例）
    struct Known {
        var sources: Set<String>?     // 来源的 rel（NFC）
        var paths: Set<String>?       // 文章的路径（相对 Spark/，NFC）
        init(sources: Set<String>? = nil, paths: Set<String>? = nil) { self.sources = sources; self.paths = paths }
    }

    private static func nfc(_ s: String) -> String { s.precomposedStringWithCanonicalMapping }
    private static func count(_ s: String) -> Int { s.unicodeScalars.count }
    private static func hasControl(_ s: String) -> Bool { s.unicodeScalars.contains { $0.value < 32 || $0.value == 127 } }
    private static func isBool(_ v: Any?) -> Bool {
        guard let n = v as? NSNumber else { return false }
        return CFGetTypeID(n) == CFBooleanGetTypeID()
    }

    private static let fields: [String: [String]] = [
        "set_note": ["action", "target", "note", "base_note"],
        "rename_source": ["action", "rel", "name"],
        "edit_front": ["action", "where", "key", "value"],
        "replace_text": ["action", "where", "find", "replace", "case_sensitive"],
        "set_icon": ["action", "rel", "candidate"],
        "clear_icon": ["action", "rel"],
    ]

    /// 校验一条新操作。返回规范化的指令；不合格抛 Failure（说明直接给用户看）。
    /// draft：set_icon 可以还没选候选（模型没说选哪个：卡片先显示三张图，用户点一张以后再出完整的指令）
    static func validate(_ any: Any?, known: Known = Known(), draft: Bool = false) throws -> [String: Any] {
        guard let raw = any as? [String: Any] else { throw Failure(message: "指令要是一个 JSON 对象") }
        guard let action = raw["action"] as? String, let allowed = fields[action] else {
            throw Failure(message: "不认识的动作：\(OrganizeRules.pyStr(raw["action"]))")
        }
        let unknown = raw.keys.filter { !allowed.contains($0) }.sorted(by: OrganizeRules.less)
        if !unknown.isEmpty { throw Failure(message: "不认识的字段：\(unknown.joined(separator: "、"))") }
        switch action {
        case "set_note": return try validateNote(raw, known)
        case "rename_source": return try validateRename(raw, known)
        case "edit_front": return try validateFront(raw)
        case "replace_text": return try validateReplace(raw)
        case "set_icon": return try validateSetIcon(raw, known, draft: draft)
        default: return ["action": "clear_icon", "rel": try checkRel(raw["rel"], known)]
        }
    }

    // MARK: 公共

    static func checkRel(_ v: Any?, _ known: Known) throws -> String {
        guard let rel = v as? String, !rel.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { throw Failure(message: "缺 rel") }
        if rel.split(separator: "/", omittingEmptySubsequences: false).contains(where: { $0 == ".." || $0 == "." }) {
            throw Failure(message: "找不到这个来源")
        }
        if let s = known.sources, !s.contains(nfc(rel)) { throw Failure(message: "找不到这个来源") }
        return rel
    }

    private static func checkWhere(_ raw: Any?) throws -> [String: Any] {
        let w = try OrganizeRules.normalizedWhere(raw, action: "files")
        if let t = w["types"] as? [String], t.contains(where: { notAllowedTypes.contains($0) }) {
            throw Failure(message: "单集和演讲不能用这个操作：重新生成时整篇会重写，改动会丢")
        }
        return w
    }

    // MARK: set_note、rename_source

    private static func validateNote(_ raw: [String: Any], _ known: Known) throws -> [String: Any] {
        guard let t = raw["target"] as? [String: Any], Set(t.keys).isSubset(of: ["kind", "path"]) else {
            throw Failure(message: "target 要是 {kind, path}")
        }
        guard let kind = t["kind"] as? String, kind == "path" || kind == "source" else { throw Failure(message: "target.kind 要是 path 或 source") }
        guard let p = t["path"] as? String, !p.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              !p.replacingOccurrences(of: "\\", with: "/").split(separator: "/", omittingEmptySubsequences: false).contains(where: { $0 == ".." || $0 == "." }) else {
            throw Failure(message: "target.path 要是相对 Spark/ 的路径")
        }
        let path = p.trimmingCharacters(in: .whitespacesAndNewlines).trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        guard let note = raw["note"] as? String else { throw Failure(message: "note 要是文字（要清除备注就给空串）") }
        let clean: String
        switch RemarkOps.check(note) {
        case .ok(let v): clean = v
        case .tooLong(let n): throw Failure(message: "备注最多 \(RemarkOps.maxLen) 个字，现在 \(n) 个")
        }
        var out: [String: Any] = ["action": "set_note", "target": ["kind": kind, "path": path], "note": clean]
        if let b = raw["base_note"] {
            guard let bs = b as? String else { throw Failure(message: "base_note 要是文字") }
            out["base_note"] = RemarkOps.normalize(bs)
        }
        if path.split(separator: "/").first.map({ nfc(String($0)) }) == "保险箱" { throw Failure(message: "保险箱里的内容不能写备注") }
        if kind == "source", let s = known.sources, !s.contains(nfc(path)) { throw Failure(message: "找不到这个来源") }
        if kind == "path", let s = known.paths, !s.contains(nfc(path)) { throw Failure(message: "找不到这篇文章") }
        return out
    }

    private static func validateRename(_ raw: [String: Any], _ known: Known) throws -> [String: Any] {
        let rel = try checkRel(raw["rel"], known)
        guard let name = raw["name"] as? String else { throw Failure(message: "名称要是文字") }
        let n = name.trimmingCharacters(in: .whitespacesAndNewlines)
        if n.isEmpty || count(n) > nameMax { throw Failure(message: "名称要 1 到 \(nameMax) 个字") }
        if n.contains("/") || n.contains("\\") || hasControl(n) { throw Failure(message: "名称不能含 / 和换行") }
        return ["action": "rename_source", "rel": rel, "name": n]
    }

    // MARK: set_icon

    private static func validateSetIcon(_ raw: [String: Any], _ known: Known, draft: Bool) throws -> [String: Any] {
        let rel = try checkRel(raw["rel"], known)
        if raw["candidate"] == nil, draft { return ["action": "set_icon", "rel": rel] }
        guard let c = raw["candidate"] as? String, iconIDs.contains(c) else { throw Failure(message: "candidate 要是 c1、c2、c3 之一") }
        return ["action": "set_icon", "rel": rel, "candidate": c]
    }

    // MARK: edit_front

    private static func validateFront(_ raw: [String: Any]) throws -> [String: Any] {
        let key = raw["key"] as? String
        if let k = key, frontForbidden.contains(k) {
            let hint = k == "tags" ? "（改标签用标签操作）" : k == "note" ? "（改备注用 set_note）" : ""
            throw Failure(message: "\(k) 不能改\(hint)")
        }
        guard let k = key, frontKeys.contains(k) else { throw Failure(message: "key 要从 \(frontKeys.joined(separator: "、")) 里选") }
        guard let v = raw["value"] as? String, !v.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              count(v.trimmingCharacters(in: .whitespacesAndNewlines)) <= frontValueMax, !hasControl(v) else {
            throw Failure(message: "value 要是 1 到 \(frontValueMax) 字的一行文字")
        }
        let value = v.trimmingCharacters(in: .whitespacesAndNewlines)
        if k == "published", DocTime.parse(value) == nil { throw Failure(message: "published 认不出这个日期：\(value)") }
        if k == "lang", count(value) > 20 { throw Failure(message: "lang 最多 20 字") }
        return ["action": "edit_front", "where": try checkWhere(raw["where"]), "key": k, "value": value]
    }

    // MARK: replace_text

    private static let badReplace = ["==", "[^", "%%", "```"]

    private static func validateReplace(_ raw: [String: Any]) throws -> [String: Any] {
        guard let find = raw["find"] as? String, !find.isEmpty, count(find) <= findMax else {
            throw Failure(message: "find 要是 1 到 \(findMax) 字的文字")
        }
        guard let repl = raw["replace"] as? String, count(repl) <= findMax else { throw Failure(message: "replace 要是 0 到 \(findMax) 字的文字") }
        if find.contains("\n") || find.contains("\r") || repl.contains("\n") || repl.contains("\r") { throw Failure(message: "find 和 replace 不能含换行") }
        if hasControl(find + repl) { throw Failure(message: "find 和 replace 不能含控制字符") }
        if badReplace.contains(where: { repl.contains($0) }) { throw Failure(message: "replace 不能含 ==、[^、%%、```（会弄坏划线、批注、注释、代码块）") }
        if find == repl { throw Failure(message: "find 和 replace 一样，没有可改的") }
        var cs = false
        if let v = raw["case_sensitive"] {
            guard isBool(v), let b = v as? Bool else { throw Failure(message: "case_sensitive 要是 true 或 false") }
            cs = b
        }
        return ["action": "replace_text", "find": find, "replace": repl, "case_sensitive": cs, "where": try checkWhere(raw["where"])]
    }

    // MARK: 指纹

    /// 全文 UTF-8 字节的 SHA-256，小写十六进制 64 位（同电脑 writer.sha）
    static func sha(_ text: String) -> String {
        SHA256.hash(data: Data(text.utf8)).map { String(format: "%02x", $0) }.joined()
    }

    // MARK: replace_text 的预览（同电脑 files.replace_in_text）

    struct Hit: Equatable {
        let line: Int
        let before: String
        let after: String
    }

    private static let structStart = ["#", "---", "- 备注", "```", "%%", "[^", "!"]
    private static let skipSections = ["## 读后感", "## 以前的划线"]

    private static func headEnd(_ lines: [String]) -> Int {
        for i in 1..<max(1, lines.count) where lines[i] == "---" { return i }
        return -1
    }

    /// 正文开头那块「- 」说明行的 [起, 止)（同 remarks._body_block）；找不到 (-1, -1)
    private static func bodyBlock(_ lines: [String], _ start: Int) -> (Int, Int) {
        var i = start
        func blank(_ s: String) -> Bool { s.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
        while i < lines.count, blank(lines[i]) { i += 1 }
        guard i < lines.count, lines[i].hasPrefix("# ") else { return (-1, -1) }
        i += 1
        while i < lines.count, blank(lines[i]) { i += 1 }
        var j = i
        while j < lines.count, lines[j].hasPrefix("- ") { j += 1 }
        return (i, j)
    }

    private static func isHeading(_ ln: String) -> Bool {
        var n = 0
        for u in ln.unicodeScalars { if u == "#" { n += 1 } else { break } }
        guard (1...6).contains(n) else { return false }
        let rest = ln.unicodeScalars.dropFirst(n)
        return rest.first.map { OrganizeRules.pySpace($0) } ?? false
    }

    private static func isNoteDef(_ ln: String) -> Bool {
        // ^\[\^note-\d+\]:
        guard ln.hasPrefix("[^note-") else { return false }
        let rest = ln.dropFirst(7)
        let digits = rest.prefix { $0.isASCII && $0.isNumber }
        return !digits.isEmpty && rest.dropFirst(digits.count).hasPrefix("]:")
    }

    /// 每一行能不能改字（同 _editable_lines）：不能改的有文件头、标题行、开头那块「- 」说明、备注行、含图片的行、批注定义行、
    /// 读后感和以前的划线两节、%% 注释、代码块
    static func editableLines(_ lines: [String]) -> [Bool] {
        var ok = [Bool](repeating: false, count: lines.count)
        let end = !lines.isEmpty && lines[0] == "---" ? headEnd(lines) : -1
        let start = end + 1
        let (a, b) = bodyBlock(lines, start)
        var inCode = false, inComment = false, inSkip = false
        var i = start
        while i < lines.count {
            defer { i += 1 }
            let ln = lines[i]
            if ln.drop(while: { $0.isWhitespace }).hasPrefix("```") { inCode.toggle(); continue }
            if inCode { continue }
            if isHeading(ln) {
                if ln.hasPrefix("## ") { inSkip = skipSections.contains(rstrip(ln)) }
                continue
            }
            let n = ln.components(separatedBy: "%%").count - 1
            if inComment {
                if n % 2 == 1 { inComment = false }
                continue
            }
            if n > 0 {
                if n % 2 == 1 { inComment = true }
                continue
            }
            if inSkip || (a >= 0 && i >= a && i < b) || ln.hasPrefix("- 备注：") || ln.contains("![") || isNoteDef(ln) { continue }
            ok[i] = !ln.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        }
        return ok
    }

    private static func rstrip(_ s: String) -> String {
        var u = Array(s.unicodeScalars)
        while let l = u.last, OrganizeRules.pySpace(l) { u.removeLast() }
        return String(String.UnicodeScalarView(u))
    }

    private static func fold(_ s: Unicode.Scalar) -> Unicode.Scalar {
        let l = String(s).lowercased().unicodeScalars
        return l.count == 1 ? l.first! : s
    }

    /// 被保护的区间（划线 ==…==、批注号 [^note-N]），scalar 下标，左闭右开
    private static func protected(_ u: [Unicode.Scalar]) -> [(Int, Int)] {
        var out: [(Int, Int)] = []
        var i = 0
        while i + 4 < u.count {
            if u[i] == "=", u[i + 1] == "=" {
                var k = i + 3
                var hit = -1
                while k + 1 < u.count { if u[k] == "=", u[k + 1] == "=" { hit = k; break }; k += 1 }
                if hit >= 0 { out.append((i, hit + 2)); i = hit + 2; continue }
            }
            i += 1
        }
        let pre = Array("[^note-".unicodeScalars)
        i = 0
        while i + pre.count < u.count {
            if Array(u[i..<(i + pre.count)]) == pre {
                var k = i + pre.count
                while k < u.count, u[k].value >= 48, u[k].value <= 57 { k += 1 }
                if k > i + pre.count, k < u.count, u[k] == "]" { out.append((i, k + 1)); i = k + 1; continue }
            }
            i += 1
        }
        return out
    }

    private static func replaceInLine(_ ln: String, _ find: [Unicode.Scalar], _ repl: String, cs: Bool) -> (String, [(Int, Int)]) {
        let u = Array(ln.unicodeScalars)
        let f = cs ? find : find.map(fold)
        let hay = cs ? u : u.map(fold)
        let prot = protected(u)
        var out = String.UnicodeScalarView(), last = 0, spans: [(Int, Int)] = []
        var i = 0
        while i + f.count <= hay.count {
            if Array(hay[i..<(i + f.count)]) == f {
                let s = i, e = i + f.count
                i = e
                if prot.contains(where: { s < $0.1 && e > $0.0 }) { continue }
                out.append(contentsOf: u[last..<s])
                out.append(contentsOf: repl.unicodeScalars)
                spans.append((s, e))
                last = e
            } else { i += 1 }
        }
        out.append(contentsOf: u[last...])
        let new = String(out)
        if !spans.isEmpty, structStart.contains(where: { new.hasPrefix($0) }), !structStart.contains(where: { ln.hasPrefix($0) }) {
            return (ln, [])      // 替换后这一行会变成小节标题、分隔线之类：不改这一行
        }
        return (new, spans)
    }

    /// (新文, 每处的前后各 30 字上下文)。只改普通正文行，规则见 §6.4 replace_text
    static func replaceInText(_ text: String, find: String, replace: String, caseSensitive: Bool) -> (String, [Hit]) {
        var lines = text.components(separatedBy: "\n")
        let ok = editableLines(lines)
        let f = Array(find.unicodeScalars)
        var hits: [Hit] = []
        for i in lines.indices where ok[i] {
            let (new, spans) = replaceInLine(lines[i], f, replace, cs: caseSensitive)
            if spans.isEmpty { continue }
            let u = Array(lines[i].unicodeScalars)
            func sub(_ a: Int, _ b: Int) -> String { String(String.UnicodeScalarView(u[max(0, a)..<min(u.count, max(a, b))])) }
            for (s, e) in spans {
                hits.append(Hit(line: i + 1, before: sub(s - context, e + context), after: sub(s - context, s) + replace + sub(e, e + context)))
            }
            lines[i] = new
        }
        return (lines.joined(separator: "\n"), hits)
    }

    // MARK: edit_front 的预览（同电脑 files._edit_front_text）

    private static func jsonString(_ s: String) -> String {
        let d = (try? JSONSerialization.data(withJSONObject: s, options: [.fragmentsAllowed, .withoutEscapingSlashes])) ?? Data("\"\"".utf8)
        return String(decoding: d, as: UTF8.self)
    }

    /// 文件头里 key 那一行换成 line（nil 删掉）；没有就接在 after 里最后出现的键后面，再没有放在头的最后。没有文件头返回 nil
    private static func setHead(_ text: String, _ key: String, _ line: String?, after: [String] = []) -> String? {
        var lines = text.components(separatedBy: "\n")
        let end = headEnd(lines)
        guard lines.first == "---", end > 0 else { return nil }
        if let idx = (1..<end).first(where: { lines[$0].hasPrefix(key + ":") }) {
            if let line { lines[idx] = line } else { lines.remove(at: idx) }
        } else if let line {
            var pos = end
            for i in 1..<end where after.contains(where: { lines[i].hasPrefix($0 + ":") }) { pos = i + 1 }
            lines.insert(line, at: pos)
        }
        return lines.joined(separator: "\n")
    }

    private static func frontValue(_ text: String, _ key: String) -> String {
        let lines = text.components(separatedBy: "\n")
        let end = headEnd(lines)
        guard lines.first == "---", end > 0, let l = (1..<end).first(where: { lines[$0].hasPrefix(key + ":") }) else { return "" }
        var v = lines[l].dropFirst(key.count + 1).trimmingCharacters(in: .whitespaces)
        if v.hasPrefix("\""), v.hasSuffix("\""), v.count >= 2,
           let d = try? JSONSerialization.jsonObject(with: Data(v.utf8), options: [.fragmentsAllowed]) as? String { return d }
        if v.hasPrefix("'"), v.hasSuffix("'"), v.count >= 2 { v = String(v.dropFirst().dropLast()) }
        return v
    }

    /// 改标题：文件头的 title 和第一行「# 标题」（同 retitled）
    static func retitled(_ text: String, _ title: String) -> String {
        var lines = text.components(separatedBy: "\n")
        var inHead = lines.first == "---"
        for i in lines.indices {
            if inHead {
                if i > 0, lines[i] == "---" { inHead = false } else if i > 0, lines[i].hasPrefix("title:") { lines[i] = "title: " + jsonString(title) }
                continue
            }
            if lines[i].hasPrefix("# ") { lines[i] = "# \(title)"; break }
        }
        return lines.joined(separator: "\n")
    }

    /// 改文件头一项后的全文；改不了（没有文件头、日期认不出）返回 nil
    static func editFrontText(_ text: String, key: String, value: String) -> String? {
        switch key {
        case "title":
            return retitled(text, value)
        case "published":
            guard let (when, off) = DocTime.parseFull(value), let day = DocTime.writtenDay(value),
                  let out = setHead(text, "published", "published: \(day)", after: ["url", "source", "title"]) else { return nil }
            if case .at(let d) = when, let off, let tz = TimeZone(secondsFromGMT: off * 60) {
                return setHead(out, "published_at", "published_at: " + jsonString(DocTime.iso(d, tz: tz)), after: ["published"])
            }
            return setHead(out, "published_at", nil)
        case "source":
            let old = frontValue(text, "source")
            guard var out = setHead(text, "source", "source: " + jsonString(value), after: ["title"]) else { return nil }
            if !old.isEmpty, let r = out.range(of: "\n- 来源：\(old)\n") { out.replaceSubrange(r, with: "\n- 来源：\(value)\n") }
            return out
        case "author":
            return setHead(text, "author", "author: " + jsonString(value), after: ["source", "url", "published_at", "published"])
        case "tldr":
            return setHead(text, "tldr", "tldr: " + jsonString(value), after: ["tags"])
        default:
            return setHead(text, "lang", "lang: " + jsonString(value), after: ["tldr", "tags"])
        }
    }

    /// 改前改后的行：每处连续改动一块 {before, after}
    static func lineDiff(_ old: String, _ new: String) -> [(before: String, after: String)] {
        let a = old.components(separatedBy: "\n"), b = new.components(separatedBy: "\n")
        var rem = Set<Int>(), ins = Set<Int>()
        for c in b.difference(from: a) {
            switch c {
            case .remove(let o, _, _): rem.insert(o)
            case .insert(let o, _, _): ins.insert(o)
            }
        }
        var out: [(before: String, after: String)] = []
        var i = 0, j = 0
        while i < a.count || j < b.count {
            if rem.contains(i) || ins.contains(j) {
                var x: [String] = [], y: [String] = []
                while i < a.count, rem.contains(i) { x.append(a[i]); i += 1 }
                while j < b.count, ins.contains(j) { y.append(b[j]); j += 1 }
                out.append((x.joined(separator: "\n"), y.joined(separator: "\n")))
            } else { i += 1; j += 1 }
        }
        return out
    }

    // MARK: 逐篇改动

    /// 一篇的预览
    struct Change: Identifiable, Equatable {
        let path: String
        let title: String
        let sha: String
        /// replace_text：最多 5 处；edit_front：空
        var hits: [Hit] = []
        /// replace_text 的总处数
        var count = 0
        /// edit_front：被改的行的前后
        var diff: [Line] = []
        var id: String { path }
        struct Line: Equatable { let before: String; let after: String }
        var more: Int { max(0, count - hits.count) }
    }

    /// 一次预览：要改的篇、筛到了但不在范围的篇、总处数
    struct Preview: Equatable {
        var changes: [Change] = []
        var skipped: [(path: String, reason: String)] = []
        var matched = 0
        var totalHits = 0
        var over: String?          // 超过上限的说明
        static func == (a: Preview, b: Preview) -> Bool {
            a.changes == b.changes && a.matched == b.matched && a.totalHits == b.totalHits && a.over == b.over
                && a.skipped.map(\.path) == b.skipped.map(\.path)
        }
    }

    /// 能改的篇：.md、不是 索引.md、路径没有点开头的段、不在保险箱（同 §6.3；类型和筛选由调用方先做）
    static func pathOK(_ path: String) -> Bool {
        let parts = path.split(separator: "/", omittingEmptySubsequences: false).map(String.init)
        guard path.hasSuffix(".md"), parts.last != "索引.md", !parts.contains(where: { $0.hasPrefix(".") || $0.isEmpty }) else { return false }
        return nfc(parts[0]) != "保险箱"
    }

    /// 算预览。files：筛到的文章（路径、标题、全文；读不出来的全文给 nil）
    /// 手机上这篇是旧副本：电脑上有新版（文件树的 sha 跟手机上的文件不一样），又没有待确认的修改。以它为基准改会盖掉电脑的新版
    static let staleReason = "电脑上有新版，先同步"
    static let bomReason = "文件开头有 BOM，没动"

    /// stale：手机上是旧副本的篇（路径），预览和执行都跳过
    static func preview(_ plan: [String: Any], files: [(path: String, title: String, text: String?)], stale: Set<String> = []) -> Preview {
        var out = Preview()
        guard let action = plan["action"] as? String else { return out }
        out.matched = files.count
        for f in files {
            guard pathOK(f.path) else { out.skipped.append((f.path, "不是文章文件")); continue }
            guard let text = f.text else { out.skipped.append((f.path, "读不出来")); continue }
            guard !stale.contains(f.path) else { out.skipped.append((f.path, staleReason)); continue }
            guard !text.hasPrefix("\u{FEFF}") else { out.skipped.append((f.path, bomReason)); continue }
            guard text.hasPrefix("---\n") else { out.skipped.append((f.path, "旧写法，没有文件头")); continue }
            if action == "replace_text" {
                let (new, hits) = replaceInText(text, find: plan["find"] as? String ?? "", replace: plan["replace"] as? String ?? "",
                                                caseSensitive: plan["case_sensitive"] as? Bool ?? false)
                guard !hits.isEmpty, new != text else { continue }
                out.totalHits += hits.count
                out.changes.append(Change(path: f.path, title: f.title, sha: sha(text), hits: Array(hits.prefix(showHits)), count: hits.count))
            } else {
                guard let new = editFrontText(text, key: plan["key"] as? String ?? "", value: plan["value"] as? String ?? "") else {
                    out.skipped.append((f.path, "改不了这一项")); continue
                }
                guard new != text else { continue }
                out.changes.append(Change(path: f.path, title: f.title, sha: sha(text),
                                          diff: lineDiff(text, new).map { Change.Line(before: $0.before, after: $0.after) }))
            }
        }
        if out.changes.count > editMax { out.over = "超过 \(editMax) 篇（命中 \(out.changes.count) 篇），请缩小范围" }
        else if out.totalHits > hitsMax { out.over = "超过 \(hitsMax) 处（命中 \(out.totalHits) 处），请缩小范围" }
        return out
    }

    // MARK: 卡片上的字

    /// 卡片标题
    static func title(_ plan: [String: Any]) -> String {
        switch plan["action"] as? String ?? "" {
        case "set_note":
            let t = plan["target"] as? [String: Any]
            let clear = (plan["note"] as? String ?? "").isEmpty
            return (clear ? "清除备注" : "写备注") + "：" + ((t?["path"] as? String).map { String($0.split(separator: "/").last ?? "") } ?? "")
        case "rename_source": return "改显示名：" + (plan["rel"] as? String).map { String($0.split(separator: "/").last ?? "") }.orEmpty
        case "edit_front": return "改文件头：" + keyLabel(plan["key"] as? String ?? "")
        case "replace_text": return "替换文字：「\(plan["find"] as? String ?? "")」→「\(plan["replace"] as? String ?? "")」"
        case "set_icon": return "换图标：" + (plan["rel"] as? String).map { String($0.split(separator: "/").last ?? "") }.orEmpty
        default: return "清除自选图标：" + (plan["rel"] as? String).map { String($0.split(separator: "/").last ?? "") }.orEmpty
        }
    }

    static func keyLabel(_ k: String) -> String {
        ["title": "标题", "source": "来源", "author": "作者", "published": "发布时间", "tldr": "一句话摘要", "lang": "语言"][k] ?? k
    }

    /// 电脑回的结果（agent_op 的 202 回包 result）→ 卡片上的一句话。电脑回 noop 表示没有变化
    static func resultLine(_ r: [String: Any]) -> String {
        let warning = r["warning"] as? String ?? ""
        if r["status"] as? String == "noop" { return "没有变化" + (warning.isEmpty ? "" : "：\(warning)") }
        return "✓ 已执行"
    }

    static func shortened(_ s: String, _ n: Int) -> String {
        let one = s.split(whereSeparator: { $0.isWhitespace || $0.isNewline }).joined(separator: " ")
        return one.unicodeScalars.count <= n ? one : String(String.UnicodeScalarView(one.unicodeScalars.prefix(n - 1))) + "…"
    }
}

private extension Optional where Wrapped == String {
    var orEmpty: String { self ?? "" }
}
