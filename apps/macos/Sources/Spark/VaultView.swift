import SwiftUI

/// 侧栏「保险箱」：没建时建保险箱，锁着时只给解锁界面（不显示篇数以外的任何东西），解开后左边列表、右边阅读页。
/// 文案照 docs/方案-保险箱.md §8、§11.4
struct VaultView: View {
    @ObservedObject var vault: VaultModel

    var body: some View {
        Group {
            if let status = vault.status {
                if !status.exists {
                    VaultCreateView(vault: vault)
                } else if status.locked {
                    VaultGate(vault: vault, onCancel: nil)
                } else {
                    VaultOpenView(vault: vault)
                }
            } else if let e = vault.gateError {
                VaultMessage(symbol: "exclamationmark.triangle", title: "打不开保险箱", detail: e)
            } else {
                ProgressView().frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(SparkTheme.bgWindow)
        .onAppear { vault.startWatching() }
        .onDisappear { vault.stopWatching() }
    }
}

private struct VaultMessage: View {
    let symbol: String
    let title: String
    let detail: String

    var body: some View {
        VStack(spacing: 10) {
            Image(systemName: symbol).font(.system(size: 30)).foregroundStyle(SparkTheme.inkMuted)
            Text(title).font(.headline)
            Text(detail).foregroundStyle(SparkTheme.inkSecondary).multilineTextAlignment(.center).frame(maxWidth: 380)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

/// 居中的一张小卡片：解锁、建保险箱都用它
private struct VaultCard<Content: View>: View {
    let symbol: String
    let title: String
    @ViewBuilder let content: Content

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 10) {
                Image(systemName: symbol).font(.system(size: 20, weight: .medium)).foregroundStyle(SparkTheme.accent)
                Text(title).font(.title3.weight(.semibold))
            }
            content
        }
        .padding(24)
        .frame(width: 380)
        .background(SparkTheme.bgElevated, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).stroke(SparkTheme.borderHairline, lineWidth: 1))
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

/// 解锁：侧栏里锁着时显示；文章「放进保险箱」时也在弹框里用（onCancel 不为 nil）
struct VaultGate: View {
    @ObservedObject var vault: VaultModel
    let onCancel: (() -> Void)?
    @State private var password = ""
    @State private var bulkMax = 0          // 这一次输入里一下子多出来的最多字符数（诊断用，不记内容）
    @State private var diagnosis: String?
    @FocusState private var focused: Bool

    var body: some View {
        VaultCard(symbol: "lock.fill", title: "保险箱已锁") {
            Text(onCancel == nil ? "输入保险箱密码解锁。10 分钟没操作会自动锁上。" : "要先解锁，解开后接着放进保险箱。")
                .foregroundStyle(SparkTheme.inkSecondary)
                .fixedSize(horizontal: false, vertical: true)
            SecureField("保险箱密码", text: $password)
                .textFieldStyle(.roundedBorder)
                .focused($focused)
                .onSubmit(submit)
                .onChange(of: password) { old, new in
                    if new.isEmpty { bulkMax = 0 } else { bulkMax = max(bulkMax, new.unicodeScalars.count - old.unicodeScalars.count) }
                }
            if let w = VaultLogic.imeWarning(password) {
                Text(w).foregroundStyle(SparkTheme.statusWarn).font(.callout).fixedSize(horizontal: false, vertical: true)
            }
            if let e = vault.gateError {
                Text(e).foregroundStyle(.red).font(.callout).fixedSize(horizontal: false, vertical: true)
            }
            if let diagnosis, vault.gateError != nil {
                Text(diagnosis).foregroundStyle(SparkTheme.inkSecondary).font(.callout).fixedSize(horizontal: false, vertical: true)
            }
            HStack {
                if let onCancel { Button("取消", action: onCancel).keyboardShortcut(.cancelAction) }
                Spacer()
                Button(vault.retryLeft > 0 ? VaultLogic.retryHint(vault.retryLeft) : "解锁", action: submit)
                    .keyboardShortcut(.defaultAction)
                    .disabled(vault.busy || vault.retryLeft > 0 || password.isEmpty)
            }
        }
        .onAppear { focused = true }
    }

    private func submit() {
        guard !vault.busy, vault.retryLeft == 0 else { return }
        let pw = password
        let bulk = bulkMax
        Task {
            await vault.unlock(pw)
            diagnosis = vault.isOpen ? nil : VaultLogic.fieldDiagnosis(pw, bulkMax: bulk)
            // 成功、失败都清空：失败时框里留着旧字（只显示圆点看不出来），再输会接在后面，怎么输都不对
            password = ""
            if !vault.isOpen { focused = true }
        }
    }
}

/// 没建过：密码输两遍，说清楚忘了没有找回办法（§8.2）
private struct VaultCreateView: View {
    @ObservedObject var vault: VaultModel
    @State private var password = ""
    @State private var again = ""

    var body: some View {
        VaultCard(symbol: "lock.shield", title: "建一个保险箱") {
            Text("放进保险箱的文章会加密保存，要输入密码才能看。笔记库、GitHub 同步和备份里都是密文。")
                .foregroundStyle(SparkTheme.inkSecondary)
                .fixedSize(horizontal: false, vertical: true)
            SecureField("设一个保险箱密码", text: $password).textFieldStyle(.roundedBorder)
            SecureField("再输一遍", text: $again).textFieldStyle(.roundedBorder).onSubmit(submit)
            if let w = VaultLogic.imeWarning(password, again) {
                Text(w).foregroundStyle(SparkTheme.statusWarn).font(.callout).fixedSize(horizontal: false, vertical: true)
            }
            Label("忘了密码就打不开，没有找回办法。", systemImage: "exclamationmark.triangle.fill")
                .foregroundStyle(SparkTheme.statusWarn)
                .font(.callout.weight(.medium))
            if let e = vault.gateError {
                Text(e).foregroundStyle(.red).font(.callout)
            }
            HStack {
                Spacer()
                Button("建保险箱", action: submit)
                    .keyboardShortcut(.defaultAction)
                    .disabled(vault.busy || password.isEmpty || again.isEmpty)
            }
        }
    }

    private func submit() {
        guard !vault.busy else { return }
        let (pw, pw2) = (password, again)
        Task {
            await vault.create(pw, again: pw2)
            if vault.isOpen { password = ""; again = "" }
        }
    }
}

/// 解开以后：左边列表，右边阅读页；顶上「锁上」「改密码」
private struct VaultOpenView: View {
    @ObservedObject var vault: VaultModel
    @State private var changing = false
    @State private var confirmModel: String?        // "resummarize" / "translate"
    @State private var confirmDelete = false
    @State private var actionError: String?

    var body: some View {
        VStack(spacing: 0) {
            header
            Divider()
            HSplitView {
                list.frame(minWidth: 240, idealWidth: 300, maxWidth: 420)
                reader.frame(minWidth: 400)
            }
        }
        .sheet(isPresented: $changing) { VaultPasswordSheet(vault: vault) }
        .alert("这篇的正文会发给你配置的模型", isPresented: Binding(get: { confirmModel != nil }, set: { if !$0 { confirmModel = nil } })) {
            Button(confirmModel == "translate" ? "发送并翻译" : "发送并重写摘要") {
                if let action = confirmModel, let entry = vault.pickedEntry { Task { await vault.runModel(entry, action: action) } }
                confirmModel = nil
            }
            Button("取消", role: .cancel) { confirmModel = nil }
        } message: {
            Text("保险箱里的文章平常不发给模型。确认后，这一篇的正文会发出去一次。")
        }
        .confirmationDialog("删除这篇？", isPresented: $confirmDelete) {
            Button("删除", role: .destructive) {
                if let entry = vault.pickedEntry { Task { actionError = await vault.delete(entry) } }
            }
        } message: {
            Text("保险箱里这一篇的密文会移进废纸篓。")
        }
        .alert("没做成", isPresented: Binding(get: { actionError != nil }, set: { if !$0 { actionError = nil } })) {
            Button("好", role: .cancel) {}
        } message: {
            Text(actionError ?? "")
        }
    }

    private var header: some View {
        HStack(spacing: 10) {
            Image(systemName: "lock.open").foregroundStyle(SparkTheme.inkMuted)
            Text("保险箱").font(.headline)
            Text("\(vault.items.count) 篇").foregroundStyle(SparkTheme.inkMuted)
            if let hint = VaultLogic.lockHint(vault.status?.locks_in) {
                Text(hint).font(.caption).foregroundStyle(SparkTheme.inkMuted)
            }
            Spacer()
            Button("改密码…") { changing = true }
            Button { Task { await vault.lock() } } label: { Label("锁上", systemImage: "lock") }
                .help("现在就锁上保险箱")
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 8)
    }

    private var list: some View {
        Group {
            if vault.items.isEmpty {
                VaultMessage(symbol: "tray", title: "保险箱是空的",
                             detail: "在剪藏、论文或信息订阅的文章里，点工具栏的「更多」→「放进保险箱」。")
            } else {
                List(selection: $vault.picked) {
                    ForEach(vault.items) { entry in
                        VStack(alignment: .leading, spacing: 3) {
                            Text(entry.error == nil ? entry.shownTitle : "解不开的一篇")
                                .lineLimit(2)
                                .foregroundStyle(entry.error == nil ? SparkTheme.inkPrimary : .red)
                            Text(entry.error ?? [VaultLogic.kindTitle(entry.kind), entry.source, entry.date]
                                    .compactMap { ($0 ?? "").isEmpty ? nil : $0 }.joined(separator: "  "))
                                .font(.caption)
                                .foregroundStyle(SparkTheme.inkMuted)
                                .lineLimit(1)
                        }
                        .padding(.vertical, 3)
                        .tag(entry.id)
                    }
                }
                .listStyle(.inset)
            }
        }
        .background(SparkTheme.bgList)
    }

    private var reader: some View {
        VStack(spacing: 0) {
            if let entry = vault.pickedEntry {
                HStack(spacing: 8) {
                    Text(entry.shownTitle).font(.callout.weight(.medium)).lineLimit(1)
                    Spacer()
                    if let phase = vault.jobPhase {
                        ProgressView().controlSize(.small)
                        Text(phase).font(.caption).foregroundStyle(SparkTheme.inkMuted)
                    }
                    Menu {
                        Button("移出保险箱") { Task { actionError = await vault.take(entry) } }
                        Divider()
                        Button("重写摘要…") { confirmModel = "resummarize" }
                        Button("翻译成中文…") { confirmModel = "translate" }
                        Divider()
                        Button("删除…", role: .destructive) { confirmDelete = true }
                    } label: {
                        Image(systemName: "ellipsis.circle")
                    }
                    .menuStyle(.borderlessButton)
                    .fixedSize()
                    .disabled(vault.jobPhase != nil || entry.error != nil)
                    .help("移出保险箱、重写摘要、翻译、删除")
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 6)
                if let notice = vault.notice {
                    Text(notice)
                        .font(.caption)
                        .foregroundStyle(SparkTheme.inkSecondary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.horizontal, 14)
                        .padding(.bottom, 6)
                }
                Divider()
            }
            WebHost(pane: vault.pane)
        }
    }
}

/// 改密码：旧密码、新密码两遍。不用先解锁（§11.2）
private struct VaultPasswordSheet: View {
    @ObservedObject var vault: VaultModel
    @Environment(\.dismiss) private var dismiss
    @State private var old = ""
    @State private var new = ""
    @State private var again = ""
    @State private var error: String?
    @State private var done = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("改保险箱密码").font(.headline)
            if done {
                Text("改好了。下次解锁用新密码。").foregroundStyle(SparkTheme.inkSecondary)
                HStack { Spacer(); Button("好") { dismiss() }.keyboardShortcut(.defaultAction) }
            } else {
                SecureField("现在的密码", text: $old).textFieldStyle(.roundedBorder)
                SecureField("新密码", text: $new).textFieldStyle(.roundedBorder)
                SecureField("新密码再输一遍", text: $again).textFieldStyle(.roundedBorder)
                if let w = VaultLogic.imeWarning(old, new, again) {
                    Text(w).foregroundStyle(SparkTheme.statusWarn).font(.callout).fixedSize(horizontal: false, vertical: true)
                }
                Label("忘了密码就打不开，没有找回办法。", systemImage: "exclamationmark.triangle.fill")
                    .foregroundStyle(SparkTheme.statusWarn).font(.callout)
                if let error { Text(error).foregroundStyle(.red).font(.callout) }
                HStack {
                    Button("取消") { dismiss() }.keyboardShortcut(.cancelAction)
                    Spacer()
                    Button(vault.retryLeft > 0 ? VaultLogic.retryHint(vault.retryLeft) : "改密码") {
                        // 本机检查（没填现在的密码、两遍新密码不一样等）没过时不清；发到服务端后出错就清掉「现在的密码」，免得再输接在旧字后面
                        let sent = !old.isEmpty && VaultLogic.checkNewPassword(new, again: again) == nil
                        Task {
                            error = await vault.changePassword(old: old, new: new, again: again)
                            if error == nil { done = true; old = ""; new = ""; again = "" }
                            else if sent { old = "" }
                        }
                    }
                    .keyboardShortcut(.defaultAction)
                    .disabled(vault.busy || vault.retryLeft > 0)
                }
            }
        }
        .padding(22)
        .frame(width: 360)
    }
}
