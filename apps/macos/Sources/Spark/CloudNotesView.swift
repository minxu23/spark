import SwiftUI

/// 公共文章阅读页上的笔记界面：工具栏按钮、下方的「笔记」面板、批注和读后感的输入框、「计入「N 人划过」」开关。
/// 公共文章本身只读；这里只是在文章上划线、写自己的话。「我的」里的文件不显示。

/// 阅读页标题栏右边的按钮：划线、批注…、读后感…、笔记（开关面板）。划线和批注要先在文章里选字
struct CloudNotesBar: View {
    @ObservedObject var notes: CloudNotesModel

    var body: some View {
        if notes.phase == .ready {
            let b = notes.buttons
            HStack(spacing: 10) {
                Button { Task { await notes.highlightSelection() } } label: { Label("划线", systemImage: "highlighter") }
                    .disabled(!b.highlight)
                    .help("先在文章里选中一段文字")
                    .keyboardShortcut("h", modifiers: [.command, .shift])
                Button { Task { await notes.startNote() } } label: { Label("批注…", systemImage: "text.bubble") }
                    .disabled(!b.note)
                    .help("先在文章里选中一段文字，再写批注")
                    .keyboardShortcut("a", modifiers: [.command, .shift])
                Button { notes.startReflection() } label: { Label("读后感…", systemImage: "square.and.pencil") }
                    .disabled(!b.reflection)
                    .help("写这一篇的读后感（每篇一条）")
                Button { notes.panelOpen.toggle() } label: {
                    Label(CloudNotesLogic.panelTitle(count: notes.groups.count), systemImage: notes.panelOpen ? "rectangle.bottomhalf.inset.filled" : "list.bullet.rectangle")
                }
                .help(notes.panelOpen ? "收起笔记" : "展开笔记")
            }
            .buttonStyle(.borderless)
            .labelStyle(.titleAndIcon)
            .sheet(item: $notes.editor) { _ in CloudNoteEditorSheet(notes: notes) }
        }
    }
}

/// 阅读页下方的面板。没取到笔记（phase 不是 ready）或没展开时什么都不放
struct CloudNotesDock: View {
    @ObservedObject var notes: CloudNotesModel

    var body: some View {
        if notes.phase == .ready {
            if let hint = notes.hint, notes.editor == nil {
                Text(hint).font(.caption).foregroundStyle(.red)
                    .frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal, 14).padding(.vertical, 4)
            }
            if !notes.paintSupported && notes.panelOpen {
                Text("这个系统版本不能在文中标出划线，列表照常使用。").font(.caption).foregroundStyle(SparkTheme.inkMuted)
                    .frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal, 14).padding(.vertical, 2)
            }
            if notes.panelOpen {
                Divider()
                CloudNotesPanel(notes: notes).frame(height: 240)
            }
        }
    }
}

private struct CloudNotesPanel: View {
    @ObservedObject var notes: CloudNotesModel
    @State private var deleting: CloudNotesLogic.Row?

    var body: some View {
        let g = notes.groups
        List {
            Section("读后感") {
                if let r = g.reflection {
                    row(r)
                } else {
                    Text("还没写。点上面的「读后感…」。").font(.callout).foregroundStyle(SparkTheme.inkMuted)
                }
            }
            Section("我的划线和批注") {
                if g.mine.isEmpty {
                    Text("在文章里选中文字，点「划线」或「批注…」。").font(.callout).foregroundStyle(SparkTheme.inkMuted)
                }
                ForEach(g.mine) { row($0) }
            }
            if !g.others.isEmpty {
                Section("别人公开的") {
                    ForEach(g.others) { row($0) }
                }
            }
        }
        .listStyle(.inset)
        .confirmationDialog("删除这条\(deleting.map { CloudNotesLogic.kindLabel($0.kind) } ?? "笔记")？", isPresented: Binding(get: { deleting != nil }, set: { if !$0 { deleting = nil } }),
                            titleVisibility: .visible) {
            Button("删除", role: .destructive) { if let r = deleting { Task { await notes.delete(r) } }; deleting = nil }
        }
    }

    private func row(_ r: CloudNotesLogic.Row) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                Text(r.mine ? CloudNotesLogic.kindLabel(r.kind) : "\(r.nickname ?? "")")
                    .font(.caption.weight(.semibold)).foregroundStyle(SparkTheme.inkSecondary)
                if !r.mine { Text(CloudNotesLogic.kindLabel(r.kind)).font(.caption).foregroundStyle(SparkTheme.inkMuted) }
                if r.stale {
                    Text(CloudNotesLogic.staleLabel).font(.caption2).padding(.horizontal, 5).padding(.vertical, 1)
                        .background(SparkTheme.statusWarn.opacity(0.2), in: Capsule()).foregroundStyle(SparkTheme.statusWarn)
                }
                if r.mine && r.isPublic { Text("公开").font(.caption2).foregroundStyle(SparkTheme.inkMuted) }
                Spacer(minLength: 0)
                if r.mine { controls(r) }
            }
            if !r.quote.isEmpty {
                Text(r.quote).font(.callout).foregroundStyle(SparkTheme.inkSecondary).lineLimit(3)
                    .padding(.leading, 8).overlay(alignment: .leading) { Rectangle().fill(SparkTheme.inkMuted.opacity(0.5)).frame(width: 2) }
            }
            if !r.text.isEmpty { Text(r.text).font(.callout).foregroundStyle(SparkTheme.inkPrimary).textSelection(.enabled) }
        }
        .padding(.vertical, 3)
        .contentShape(Rectangle())
        .onTapGesture { notes.jump(r) }
    }

    @ViewBuilder
    private func controls(_ r: CloudNotesLogic.Row) -> some View {
        HStack(spacing: 8) {
            if r.kind != .highlight {
                Toggle("公开", isOn: Binding(get: { r.isPublic }, set: { v in Task { await notes.setPublic(r, v) } }))
                    .toggleStyle(.switch).controlSize(.mini).disabled(notes.busy)
                    .help("公开后，别人读这一篇时能看到你的昵称和这条")
                Button { notes.edit(r) } label: { Image(systemName: "pencil") }.help("修改文字").disabled(notes.busy)
            }
            Button { deleting = r } label: { Image(systemName: "trash") }.help("删除").disabled(notes.busy)
        }
        .buttonStyle(.borderless)
    }
}

/// 写批注（最多 2000 字）、读后感（最多 10000 字）。显示字数；保存失败的提示留在框里
struct CloudNoteEditorSheet: View {
    @ObservedObject var notes: CloudNotesModel

    var body: some View {
        if let e = notes.editor {
            let c = CloudNotesLogic.count(e.text, kind: e.kind)
            VStack(alignment: .leading, spacing: 10) {
                Text(title(e)).font(.headline)
                if case .newNote(let sel) = e.target {
                    Text(sel.text).font(.callout).foregroundStyle(SparkTheme.inkSecondary).lineLimit(4)
                        .padding(.leading, 8).overlay(alignment: .leading) { Rectangle().fill(SparkTheme.inkMuted.opacity(0.5)).frame(width: 2) }
                }
                TextEditor(text: Binding(get: { notes.editor?.text ?? "" }, set: { notes.editor?.text = $0 }))
                    .font(.body).frame(minHeight: 140)
                    .overlay(RoundedRectangle(cornerRadius: 6).stroke(SparkTheme.inkMuted.opacity(0.4)))
                HStack {
                    Text("\(c.used) / \(c.limit)").font(.caption).monospacedDigit()
                        .foregroundStyle(c.over ? Color.red : SparkTheme.inkMuted)
                    if let hint = notes.hint { Text(hint).font(.caption).foregroundStyle(.red).lineLimit(2) }
                    Spacer()
                    if notes.busy { ProgressView().controlSize(.small) }
                    Button("取消") { notes.cancelEditor() }.keyboardShortcut(.cancelAction)
                    Button("保存") { Task { await notes.saveEditor() } }
                        .keyboardShortcut(.defaultAction)
                        .disabled(!CloudNotesLogic.canSave(e.text, kind: e.kind, busy: notes.busy))
                }
            }
            .padding(18)
            .frame(width: 460)
        }
    }

    private func title(_ e: CloudNotesModel.Editor) -> String {
        switch e.target {
        case .newNote: return "写批注"
        case .note: return "修改批注"
        case .reflection(let id): return id == nil ? "写读后感" : "修改读后感"
        }
    }
}

/// 「···」菜单里的「计入「N 人划过」」开关：关了，你的划线不再算进别人看到的人数。服务器没有这个接口时不显示
struct CloudSocialToggle: View {
    @ObservedObject var social: CloudSocialSetting

    var body: some View {
        if social.visible {
            Toggle(CloudNotesLogic.socialTitle, isOn: Binding(get: { social.isOn }, set: { v in Task { await social.set(v) } }))
                .disabled(social.busy)
                .help("开着时，你的划线会算进别人读这一篇时看到的「N 人划过」。只有人数，没有你的名字")
        }
    }
}

/// 开关拨失败的提示（已回滚）
struct CloudSocialAlert: ViewModifier {
    @ObservedObject var social: CloudSocialSetting

    func body(content: Content) -> some View {
        content.alert("没能保存", isPresented: Binding(get: { social.note != nil }, set: { if !$0 { social.note = nil } })) {
            Button("好") { social.note = nil }
        } message: { Text(social.note ?? "") }
    }
}
