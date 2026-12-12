import SwiftUI
import UIKit

/// 云端账号：导出我的数据、注销账号、取消注销、注销中页（v0.7 批 7d，docs/云端规格/v0.7-社交与数据主权.md 第四、五节）。
/// 接口在 Shared/CloudClient.swift 的 CloudAccountAPI，规则和文案在 CloudAccountRules.swift。
/// 密码只放在表单的 @State 里，成败都清空，不存盘、不写日志。导出的 zip 只放临时目录，分享完或关掉页面就删。

// MARK: 进云端页前先问一次 GET /account

/// 每个会话代号问一次：问完才显示云端内容，免得注销中的账号先发出一堆被拒的请求。
/// 问失败（老服务器、断网）照常显示内容。注销中的状态在 CloudSession.closing
@MainActor @Observable
final class CloudAccountGate {
    static let shared = CloudAccountGate()
    private(set) var checked = -1
    private var inFlight = -1
    private init() {}

    func check() async {
        let session = CloudSession.shared
        let g = session.generation
        guard session.loggedIn, checked != g, inFlight != g else { return }
        inFlight = g
        defer { inFlight = -1 }
        _ = try? await CloudAccountAPI.info()
        if !Task.isCancelled, g == session.generation { checked = g }
    }

    /// 还没问完：云端页先显示转圈
    var pending: Bool {
        let s = CloudSession.shared
        return s.loggedIn && checked != s.generation
    }
}

// MARK: 导出

@MainActor @Observable
final class CloudExportModel {
    private(set) var state: CloudAccountRules.ExportState = .idle
    /// 下载好的 zip（临时目录里，用服务端给的名字）。分享完成或关掉页面就删
    private(set) var file: URL?
    private var dir: URL?
    private var task: Task<Void, Never>?

    func start() {
        guard !state.running else { return }
        cleanup()
        state = .downloading(bytes: 0)
        task = Task { [weak self] in
            do {
                let d = try await CloudAccountAPI.export { n in
                    Task { @MainActor [weak self] in self?.progress(n) }
                }
                guard let self else { try? FileManager.default.removeItem(at: d.file); return }
                if Task.isCancelled { try? FileManager.default.removeItem(at: d.file); return }
                self.finish(d)
            } catch is CancellationError {
                self?.stopped()
            } catch {
                self?.state = .failed(cloudMessage(error))
            }
        }
    }

    /// 取消下载，或下载完后放弃：删临时文件
    func cancel() {
        task?.cancel()
        task = nil
        stopped()
    }

    /// 分享完成：删临时文件
    func shared() {
        cleanup()
        state = .idle
    }

    private func progress(_ n: Int64) {
        if state.running { state = .downloading(bytes: n) }
    }

    private func stopped() {
        cleanup()
        state = .idle
    }

    private func finish(_ d: CloudDownload) {
        // 挪到一个自己的临时文件夹，文件名用服务端给的（分享面板和「文件」里看到的名字）
        let fm = FileManager.default
        let folder = fm.temporaryDirectory.appendingPathComponent("spark-export-" + UUID().uuidString, isDirectory: true)
        let name = Self.safeName(d.filename)
        do {
            try fm.createDirectory(at: folder, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            let dest = folder.appendingPathComponent(name)
            try fm.moveItem(at: d.file, to: dest)
            dir = folder
            file = dest
            state = .done(name: name)
        } catch {
            try? fm.removeItem(at: d.file)
            try? fm.removeItem(at: folder)
            state = .failed("没能保存导出的文件")
        }
    }

    private func cleanup() {
        if let dir { try? FileManager.default.removeItem(at: dir) }
        dir = nil
        file = nil
    }

    /// 只留文件名一段，空的或带路径的用默认名
    static func safeName(_ s: String) -> String {
        let n = (s as NSString).lastPathComponent
        return n.isEmpty || n == "." || n == ".." || n.contains("/") ? CloudDownloadName.fallback : n
    }
}

/// 系统分享面板，带完成回调（Clips.swift 里那个没有）。弹在 sheet 里，iPad 上是居中的表单
private struct ExportShareSheet: UIViewControllerRepresentable {
    let file: URL
    let onFinish: (Bool) -> Void

    func makeUIViewController(context: Context) -> UIActivityViewController {
        let c = UIActivityViewController(activityItems: [file], applicationActivities: nil)
        c.completionWithItemsHandler = { _, completed, _, _ in onFinish(completed) }
        return c
    }

    func updateUIViewController(_ c: UIActivityViewController, context: Context) {}
}

struct CloudExportSheet: View {
    @Environment(\.dismiss) private var dismiss
    @Environment(\.palette) private var p
    @State private var model = CloudExportModel()
    @State private var sharing = false

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    content
                    buttons
                }
                .padding(20)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .navigationTitle(CloudAccountRules.exportTitle)
            .navigationBarTitleDisplayMode(.inline)
            .interactiveDismissDisabled(model.state.running)
        }
        .task { model.start() }
        .onDisappear { model.cancel() }
        .sheet(isPresented: $sharing) {
            if let f = model.file {
                ExportShareSheet(file: f) { completed in
                    sharing = false
                    if completed { model.shared(); dismiss() }
                }
                .presentationDetents([.medium, .large])
            }
        }
    }

    @ViewBuilder
    private var content: some View {
        switch model.state {
        case .idle:
            ProgressView()
        case .downloading(let n):
            Text(CloudAccountRules.exportNotice).foregroundStyle(p.ink2).font(.system(size: 14))
            HStack(spacing: 10) {
                ProgressView()
                Text(CloudAccountRules.progressText(bytes: n)).foregroundStyle(p.ink)
            }
        case .done(let name):
            Label(CloudAccountRules.exportDone, systemImage: "checkmark.circle").foregroundStyle(p.ink).font(.system(size: 17, weight: .medium))
            Text(name).font(.system(size: 14)).foregroundStyle(p.ink2).textSelection(.enabled)
        case .failed(let msg):
            Text(msg).foregroundStyle(p.danger)
        }
    }

    @ViewBuilder
    private var buttons: some View {
        ForEach(CloudAccountRules.exportButtons(model.state), id: \.self) { b in
            switch b {
            case .cancel:
                big("取消") { model.cancel(); dismiss() }
            case .share:
                big("存储或分享", prominent: true) { sharing = true }
            case .done:
                big("完成") { model.cancel(); dismiss() }
            case .retry:
                big("重试", prominent: true) { model.start() }
            case .close:
                big("关闭") { dismiss() }
            }
        }
    }

    private func big(_ title: String, prominent: Bool = false, _ run: @escaping () -> Void) -> some View {
        Button(action: run) {
            Text(title).frame(maxWidth: .infinity, minHeight: 44)
        }
        .buttonStyle(.bordered)
        .controlSize(.large)
        .tint(prominent ? p.accent : p.ink2)
    }
}

// MARK: 注销账号、取消注销（输密码）

struct CloudPasswordSheet: View {
    enum Mode: String, Identifiable { case close, cancel; var id: String { rawValue } }
    let mode: Mode
    @Environment(\.dismiss) private var dismiss
    @Environment(\.palette) private var p
    @State private var form = CloudAccountRules.PasswordForm()
    @State private var pwGuard = PasswordGuard()
    @State private var confirm = false

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    if mode == .close {
                        ForEach(CloudAccountRules.closeNotice, id: \.self) { Text($0).fixedSize(horizontal: false, vertical: true) }
                        Text(CloudAccountRules.exportAdvice).foregroundStyle(p.ink2).fixedSize(horizontal: false, vertical: true)
                    } else {
                        Text(CloudAccountRules.cancelNotice).fixedSize(horizontal: false, vertical: true)
                    }
                }
                Section {
                    SecureField(CloudAccountRules.passwordPlaceholder, text: $form.password)
                        .textContentType(.password)
                        .keyboardType(.asciiCapable)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .frame(minHeight: 44)
                        .onChange(of: form.password) { old, new in
                            if let t = pwGuard.change(old: old, new: new) { form.password = t }
                        }
                    if pwGuard.rejected {
                        Text(PasswordInput.rejectMessage).font(.system(size: 13)).foregroundStyle(p.danger)
                    }
                }
                if let e = form.error { Section { Text(e).foregroundStyle(p.danger).fixedSize(horizontal: false, vertical: true) } }
                Section {
                    Button(role: mode == .close ? .destructive : nil) {
                        if mode == .close { confirm = true } else { Task { await submit() } }
                    } label: {
                        Text(form.busy ? "请稍等…" : (mode == .close ? CloudAccountRules.closeButton : CloudAccountRules.cancelButton))
                            .frame(maxWidth: .infinity, minHeight: 44)
                    }
                    .disabled(!form.canSubmit)
                }
            }
            .navigationTitle(mode == .close ? CloudAccountRules.closeTitle : CloudAccountRules.cancelTitle)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .cancellationAction) { Button("关闭") { dismiss() } } }
            .interactiveDismissDisabled(form.busy)
            .confirmationDialog(CloudAccountRules.confirmTitle, isPresented: $confirm, titleVisibility: .visible) {
                Button(CloudAccountRules.confirmButton, role: .destructive) { Task { await submit() } }
                Button("取消", role: .cancel) {}
            } message: {
                Text(CloudAccountRules.confirmMessage)
            }
        }
    }

    private func submit() async {
        let pw = form.password
        guard form.begin() else { return }
        do {
            if mode == .close { try await CloudAccountAPI.requestClosing(password: pw) }
            else { try await CloudAccountAPI.cancelClosing(password: pw) }
            form.finish(error: nil)
            dismiss()
        } catch is CancellationError {
            // 门拦下、或 403 account_closing：状态已更新。注销申请已经生效时关掉表单；其余静默
            form.finish(error: nil)
            if mode == .close, CloudSession.shared.closing != nil { dismiss() }
        } catch {
            form.finish(error: cloudMessage(error))
        }
    }
}

// MARK: 注销中页

/// 注销中：整个云端区换成这一页。只有白名单里的请求（导出、取消注销、退出登录）
struct CloudClosingPage: View {
    @Environment(\.palette) private var p
    @State private var session = CloudSession.shared
    @State private var showExport = false
    @State private var showCancel = false
    @State private var confirmLogout = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                Text(CloudAccountRules.closingTitle).font(.heading(24)).foregroundStyle(p.ink)
                if let c = session.closing {
                    ForEach(CloudAccountRules.closingLines(c), id: \.self) {
                        Text($0).font(.system(size: 16)).foregroundStyle(p.ink).lineSpacing(3).fixedSize(horizontal: false, vertical: true)
                    }
                }
                VStack(spacing: 10) {
                    Button { showExport = true } label: { Text(CloudAccountRules.exportTitle).frame(maxWidth: .infinity, minHeight: 44) }
                        .buttonStyle(.borderedProminent).tint(p.accent)
                    Button { showCancel = true } label: { Text(CloudAccountRules.cancelTitle).frame(maxWidth: .infinity, minHeight: 44) }
                        .buttonStyle(.bordered).tint(p.accent)
                    Button(role: .destructive) { confirmLogout = true } label: { Text("退出登录").frame(maxWidth: .infinity, minHeight: 44) }
                        .buttonStyle(.bordered).tint(p.danger)
                }
                .controlSize(.large)
                .padding(.top, 8)
            }
            .padding(.horizontal, 20).padding(.vertical, 24)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .readableColumn()
        .pageStyle()
        .sheet(isPresented: $showExport) { CloudExportSheet() }
        .sheet(isPresented: $showCancel) { CloudPasswordSheet(mode: .cancel) }
        .confirmationDialog("退出登录会清掉这台手机上云端内容的缓存。", isPresented: $confirmLogout, titleVisibility: .visible) {
            Button("退出登录", role: .destructive) { session.logout() }
        }
    }
}
