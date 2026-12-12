import SwiftUI

/// 助手页里在手机本地执行的三种卡片：改文件头（edit_front）、替换文字（replace_text）、写备注（set_note）。
/// - 预览：用手机上现在的那份文章算（命中几篇、每篇改几处、改前改后），每篇可以勾选；没下载到手机上的篇跳过并说明。
/// - 点「执行」：逐篇核对 sha、先存撤销快照、再写（AgentFileOpStore），改动走 Vault.saveEdited 同步回电脑。没连上电脑也能执行。
/// - 撤销：这篇后来没再改过才还原（最近 20 次）。
/// 判断在 AgentFileOps.swift、AgentOps.swift；这里只管界面。
struct AgentLocalOpCardView: View {
    let card: AgentCard
    let said: String
    @Environment(\.palette) private var p
    @State private var preview: AgentOps.Preview?
    @State private var matched = 0
    @State private var extraSkipped = 0
    @State private var selected: Set<String> = []
    @State private var expanded = false
    @State private var route: AgentFileOpStore.NoteRoute?
    @State private var oldNote: String?
    @State private var noteStale = false
    private var store: OrganizeStore { .shared }
    private var ops: AgentFileOpStore { .shared }
    private var chat: AgentChat { .shared }
    private var plan: [String: Any] { card.plan ?? [:] }
    private var action: String { plan["action"] as? String ?? "" }
    private var isFiles: Bool { action == "edit_front" || action == "replace_text" }
    /// 逐篇显示最多几篇，其余点开
    private static let shownMax = 5

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(AgentOps.title(plan)).font(.system(size: 15, weight: .semibold)).foregroundStyle(p.ink)
                .fixedSize(horizontal: false, vertical: true)
            if card.localOpID == nil, !card.dismissed { content }
            else if let s = card.summary { Text(s).font(.system(size: 13.5)).foregroundStyle(p.ink2) }
            actions
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(p.paper2, in: RoundedRectangle(cornerRadius: 12))
        .overlay(RoundedRectangle(cornerRadius: 12).stroke(p.rule))
        .opacity(card.dismissed ? 0.55 : 1)
        .task(id: card.localOpID) { if card.localOpID == nil { await load() } }
    }

    // MARK: 内容

    private func line(_ text: String, _ color: Color? = nil) -> some View {
        Text(text).font(.system(size: 13.5)).foregroundStyle(color ?? p.ink2).fixedSize(horizontal: false, vertical: true)
    }

    private func change(_ text: String, old: Bool) -> some View {
        Text(text.isEmpty ? "（空）" : text)
            .font(.system(size: 13, design: .monospaced)).foregroundStyle(p.ink)
            .padding(.horizontal, 8).padding(.vertical, 4)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background((old ? Color.red : Color.green).opacity(p.isDark ? 0.22 : 0.14), in: RoundedRectangle(cornerRadius: 6))
            .accessibilityLabel((old ? "改前：" : "改后：") + (text.isEmpty ? "空" : text))
    }

    @ViewBuilder
    private var content: some View {
        if action == "set_note" { noteContent } else { filesContent }
    }

    @ViewBuilder
    private var noteContent: some View {
        let t = plan["target"] as? [String: Any]
        let note = plan["note"] as? String ?? ""
        let where_ = (t?["kind"] as? String) == "source" ? "来源" : "文章"
        line("\(where_)：\((t?["path"] as? String) ?? "")")
        if let route {
            switch route {
            case .refuse(let why):
                line(why, p.danger)
            case .file:
                if let old = oldNote { change(AgentOps.shortened(old, 120), old: true) }
                change(note.isEmpty ? "（清除备注）" : AgentOps.shortened(note, 120), old: false)
                line("写进这篇的文件里，马上生效，同步回电脑。没连上电脑也能写。")
            case .side:
                if let old = oldNote { change(AgentOps.shortened(old, 120), old: true) }
                change(note.isEmpty ? "（清除备注）" : AgentOps.shortened(note, 120), old: false)
                line("这类备注存在电脑的备注文件里，手机用写备注的办法交给电脑，要先配对。手机上马上显示新备注。")
            }
        } else {
            line("正在核对…")
        }
    }

    @ViewBuilder
    private var filesContent: some View {
        if let pv = preview {
            if let over = pv.over {
                line(over, p.danger)
            } else if pv.changes.isEmpty {
                line("命中 \(matched + extraSkipped) 篇，没有要改的。" + (pv.skipped.isEmpty ? "" : "另有 \(pv.skipped.count) 篇不能改（\(skipText(pv))）。"))
            } else {
                line("命中 \(matched + extraSkipped) 篇，要改 \(pv.changes.count) 篇" + (pv.totalHits > 0 ? "，共 \(pv.totalHits) 处" : "")
                     + (pv.skipped.isEmpty ? "。" : "，跳过 \(pv.skipped.count) 篇（\(skipText(pv))）。"))
                let shown = expanded ? pv.changes : Array(pv.changes.prefix(Self.shownMax))
                ForEach(shown) { c in changeBlock(c) }
                if pv.changes.count > Self.shownMax {
                    Button(expanded ? "收起 ˄" : "还有 \(pv.changes.count - Self.shownMax) 篇 ˅") { expanded.toggle() }
                        .font(.system(size: 13)).foregroundStyle(p.accent).buttonStyle(.plain).frame(minHeight: 44, alignment: .leading)
                }
                if action == "replace_text" { line("只改正文里普通的字，不动划线、批注、读后感、代码块。") }
                line("改在手机上，马上生效，同步回电脑。没连上电脑也能改。执行时每篇再核对一次，变过的跳过。")
            }
        } else {
            line("正在核对手机上的文章…")
        }
    }

    private func skipText(_ pv: AgentOps.Preview) -> String {
        var counts: [String: Int] = [:]
        for s in pv.skipped { counts[s.reason, default: 0] += 1 }
        return counts.sorted { $0.value != $1.value ? $0.value > $1.value : $0.key < $1.key }.prefix(3).map { "\($0.key) \($0.value)" }.joined(separator: "、")
    }

    @ViewBuilder
    private func changeBlock(_ c: AgentOps.Change) -> some View {
        let on = selected.contains(c.path)
        VStack(alignment: .leading, spacing: 4) {
            Toggle(isOn: Binding(get: { on }, set: { v in if v { selected.insert(c.path) } else { selected.remove(c.path) } })) {
                Text(Markdown.latinQuotes(c.title)).font(.system(size: 14, weight: .medium)).foregroundStyle(p.ink).lineLimit(2)
            }
            .tint(p.accent).frame(minHeight: 44)
            if c.diff.isEmpty {
                ForEach(Array(c.hits.enumerated()), id: \.offset) { _, h in
                    change(h.before, old: true)
                    change(h.after, old: false)
                }
                if c.more > 0 { line("另有 \(c.more) 处") }
            } else {
                ForEach(Array(c.diff.enumerated()), id: \.offset) { _, d in
                    change(d.before, old: true)
                    change(d.after, old: false)
                }
            }
        }
        .opacity(on ? 1 : 0.5)
    }

    // MARK: 载入

    private func load() async {
        if action == "set_note" {
            let t = plan["target"] as? [String: Any]
            let r = ops.noteRoute(kind: t?["kind"] as? String ?? "", path: t?["path"] as? String ?? "", store: store)
            route = r
            oldNote = ops.oldNote(r, store: store)
            if case .file(let rel) = r { noteStale = store.agentStale(rel) }
            ops.rememberShown(card.id, note: oldNote)
            return
        }
        let matches = store.agentMatches(plan)
        // 电脑只改信息文章的正文（clips.is_feed_article）：信息里别的 .md 不改
        let eligible = matches.filter { $0.full.type != "track" || PathRules.isFeedArticle("Spark/" + $0.rel) }
        extraSkipped = matches.count - eligible.count
        matched = eligible.count
        if matches.count > 300 {
            preview = AgentOps.Preview(matched: matches.count, over: "命中 \(matches.count) 篇，超过一次 \(AgentOps.editMax) 篇的上限，请缩小范围")
            return
        }
        // 读的是手机上现在看到的那份（含还没交给电脑的修改），执行时核对的也是它
        let files = eligible.map { (path: $0.rel, title: $0.title, text: store.agentRead($0.rel)) }
        let stale = Set(eligible.map(\.rel).filter { store.agentStale($0) })
        let plan = self.plan
        var pv = await Task.detached(priority: .userInitiated) { AgentOps.preview(plan, files: files, stale: stale) }.value
        if extraSkipped > 0 {
            pv.skipped += matches.filter { $0.full.type == "track" && !PathRules.isFeedArticle("Spark/" + $0.rel) }
                .map { (path: $0.rel, reason: "不是信息文章的正文") }
        }
        preview = pv
        selected = Set(pv.changes.map(\.path))
    }

    // MARK: 按钮和状态

    private var blocked: String? {
        if ops.busy(card.id) { return "正在执行…" }
        if action == "set_note" {
            guard let route else { return "正在核对" }
            if case .refuse(let why) = route { return why }
            if noteStale { return AgentOps.staleReason }
            return nil
        }
        guard let pv = preview else { return "正在核对" }
        if pv.over != nil { return pv.over }
        if pv.changes.isEmpty { return "没有要改的文章" }
        if selected.isEmpty { return "没有勾选的文章" }
        return nil
    }

    private func run() {
        guard blocked == nil else { return }
        let plan = self.plan, id = card.id, said = self.said
        // 执行和结果记录都在 AgentFileOpStore（按卡片 id 防重复），行被重建也不会再执行一次
        if action == "set_note" {
            Task { await ops.runNote(card: id, plan: plan, said: said, title: AgentOps.title(plan), store: store) }
        } else if let pv = preview {
            let expect = Dictionary(pv.changes.filter { selected.contains($0.path) }.map { ($0.path, $0.sha) }, uniquingKeysWith: { a, _ in a })
            Task { await ops.runFiles(card: id, plan: plan, selected: expect, said: said, title: AgentOps.title(plan), store: store) }
        }
    }

    @ViewBuilder
    private var actions: some View {
        if let id = card.localOpID {
            executed(id)
        } else if card.dismissed {
            Text("不要了").font(.system(size: 13)).foregroundStyle(p.ink2)
        } else {
            if let why = blocked { Text(why).font(.system(size: 13)).foregroundStyle(p.ink2) }
            if let e = card.runError { Text(e).font(.system(size: 13)).foregroundStyle(p.danger) }
            HStack(spacing: 18) {
                Button("执行") { run() }
                    .font(.system(size: 14, weight: .semibold)).foregroundStyle(blocked == nil ? p.accent : p.ink2)
                    .disabled(blocked != nil).frame(minHeight: 44)
                Button("不要这条") { chat.update(card.id) { $0.dismissed = true } }
                    .font(.system(size: 14)).foregroundStyle(p.ink2).frame(minHeight: 44)
            }
            .buttonStyle(.plain)
        }
    }

    @ViewBuilder
    private func executed(_ id: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            if let r = ops.record(id) {
                if r.undone {
                    headline(AgentFileOps.undoLine(r), undo: false, id: id)
                    ForEach(Array(r.undoSkipped.prefix(3).enumerated()), id: \.offset) { _, s in skipLine(s) }
                } else {
                    headline("✓ " + AgentFileOps.resultLine(r), undo: true, id: id)
                    if !r.undoSkipped.isEmpty { Text("上次撤销有 \(r.undoSkipped.count) 篇没还原，可以再试").font(.system(size: 12.5)).foregroundStyle(p.ink2) }
                    ForEach(Array((r.undoSkipped.isEmpty ? r.skipped : r.undoSkipped).prefix(3).enumerated()), id: \.offset) { _, s in skipLine(s) }
                    if r.note?.route == "side" { Text("备注已记下，交给电脑的任务在队列里").font(.system(size: 12.5)).foregroundStyle(p.ink2) }
                    Text("只能撤销最近 \(AgentFileOps.keepMax) 次操作").font(.system(size: 12.5)).foregroundStyle(p.ink2)
                }
            } else if id != "none" {
                Text("撤销记录已经过期，不能撤销").font(.system(size: 12.5)).foregroundStyle(p.ink2)
            }
            if let e = card.runError { Text(e).font(.system(size: 12.5)).foregroundStyle(p.danger) }
            if let why = ops.problem { Text(why).font(.system(size: 12.5)).foregroundStyle(p.danger) }
        }
    }

    private func skipLine(_ s: AgentFileOps.Skip) -> some View {
        Text("\(s.path.split(separator: "/").last.map(String.init) ?? s.path)：\(s.reason)")
            .font(.system(size: 12.5)).foregroundStyle(p.ink2).lineLimit(2)
    }

    private func headline(_ text: String, undo: Bool, id: String) -> some View {
        HStack(spacing: 14) {
            Text(text).font(.system(size: 13.5, weight: .semibold)).foregroundStyle(p.ink).fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 0)
            if undo {
                Button(ops.busy(id) ? "正在撤销…" : "撤销") {
                    Task {
                        let why = await ops.undo(id, store: store)
                        chat.update(card.id) { $0.runError = why }
                    }
                }
                .disabled(ops.busy(id))
                .font(.system(size: 14, weight: .medium)).foregroundStyle(p.accent).buttonStyle(.plain).frame(minHeight: 44)
            }
        }
    }
}
