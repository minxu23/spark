import Foundation

/// 账号接口。真实的是 CloudAccountAPI（共用层）；测试换成假的
@MainActor
protocol CloudAccountBackend {
    func requestClosing(password: String) async throws -> CloudClosing
    func cancelClosing(password: String) async throws
    func export(progress: @escaping @Sendable (Int64) -> Void) async throws -> CloudDownload
}

struct LiveCloudAccountBackend: CloudAccountBackend {
    func requestClosing(password: String) async throws -> CloudClosing { try await CloudAccountAPI.requestClosing(password: password) }
    func cancelClosing(password: String) async throws { try await CloudAccountAPI.cancelClosing(password: password) }
    func export(progress: @escaping @Sendable (Int64) -> Void) async throws -> CloudDownload { try await CloudAccountAPI.export(progress: progress) }
}

/// 导出文件放哪：选位置、把下载好的临时文件移过去、在访达里显示。真实的在 ExportSaver.swift；测试换成假的
@MainActor
protocol ExportDestination {
    /// 用户选了位置：返回；取消：nil
    func chooseDestination(suggested: String) async -> URL?
    /// 把临时文件放到位（已存在的换掉）。放不了抛错，临时文件还在
    func place(_ temp: URL, at dest: URL) throws
    /// 删临时文件
    func discard(_ temp: URL)
    func reveal(_ dest: URL)
}

/// 导出我的数据、注销账号、取消注销的流程。
/// 注销：表单 → 点「申请注销」→ 确认框 → 提交。成功后云端页换成注销中页（状态在会话里，不在这里）。
/// 导出：选位置 → 下载到临时文件（显示进度，可取消）→ 移到所选位置 → 在访达里显示。zip 只写到用户选的位置。
/// 密码不管成败都清空，不存盘、不写日志
@MainActor
final class CloudAccountModel: ObservableObject {
    @Published var showClose = false
    @Published var showCloseConfirm = false
    @Published var showCancel = false
    @Published var closeForm = CloudAccountLogic.PasswordForm()
    @Published var cancelForm = CloudAccountLogic.PasswordForm()
    @Published private(set) var export: CloudAccountLogic.ExportState = .idle

    private let backend: CloudAccountBackend
    private let destination: ExportDestination
    private var exportTask: Task<Void, Never>?
    /// 每次开始导出加 1：旧任务收尾时发现变了，就不再动状态
    private var exportRound = 0

    init(backend: CloudAccountBackend, destination: ExportDestination) {
        self.backend = backend
        self.destination = destination
    }

    // MARK: 注销

    func openClose() {
        closeForm = .init()
        showCloseConfirm = false
        showClose = true
    }

    /// 点「申请注销」：先弹确认框，不直接提交
    func askCloseConfirm() {
        guard closeForm.canSubmit else { return }
        showCloseConfirm = true
    }

    /// 确认框里点「确认注销」
    func submitClose() async {
        guard closeForm.begin() else { return }
        let pw = closeForm.password
        do {
            _ = try await backend.requestClosing(password: pw)
            closeForm.finish(error: nil)
            showClose = false
        } catch is CancellationError {
            closeForm.finish(error: nil)       // 会话变了，或账号已经在注销中（状态已记下）：关表单
            showClose = false
        } catch {
            closeForm.finish(error: cloudMessage(error))
        }
    }

    func dismissClose() {
        guard !closeForm.busy else { return }
        closeForm = .init()
        showClose = false
    }

    // MARK: 取消注销

    func openCancel() {
        cancelForm = .init()
        showCancel = true
    }

    func submitCancel() async {
        guard cancelForm.begin() else { return }
        let pw = cancelForm.password
        do {
            try await backend.cancelClosing(password: pw)
            cancelForm.finish(error: nil)
            showCancel = false
        } catch is CancellationError {
            cancelForm.finish(error: nil)
            showCancel = false
        } catch {
            cancelForm.finish(error: cloudMessage(error))
        }
    }

    func dismissCancel() {
        guard !cancelForm.busy else { return }
        cancelForm = .init()
        showCancel = false
    }

    // MARK: 导出

    var exporting: Bool { export.running }

    /// 菜单、注销中页的「导出」按钮
    func startExport() {
        guard !exporting else { return }
        exportRound += 1
        let round = exportRound
        export = .choosing
        exportTask = Task { [weak self] in await self?.runExport(round: round) }
    }

    /// 选位置并下载。测试里直接 await 它
    func runExport(round: Int? = nil) async {
        let me = round ?? { exportRound += 1; return exportRound }()
        if round == nil { export = .choosing }
        guard let dest = await destination.chooseDestination(suggested: CloudDownloadName.suggested(now: Date())) else {
            if me == exportRound { export = .idle }
            return
        }
        guard me == exportRound else { return }
        export = .downloading(bytes: 0)
        do {
            let d = try await backend.export { [weak self] n in
                Task { @MainActor in self?.progressed(n, round: me) }
            }
            guard me == exportRound, !Task.isCancelled else { destination.discard(d.file); if me == exportRound { export = .idle }; return }
            do {
                try destination.place(d.file, at: dest)
            } catch {
                destination.discard(d.file)
                export = .failed("没能保存到所选位置，请换个位置再试")
                return
            }
            export = .done(name: dest.lastPathComponent)
            destination.reveal(dest)
        } catch is CancellationError {
            if me == exportRound { export = .idle }
        } catch {
            if me == exportRound { export = .failed(cloudMessage(error)) }
        }
    }

    private func progressed(_ bytes: Int64, round: Int) {
        guard round == exportRound, case .downloading = export else { return }
        export = .downloading(bytes: bytes)
    }

    /// 下载中点「取消」
    func cancelExport() {
        exportRound += 1
        exportTask?.cancel()
        exportTask = nil
        export = .idle
    }

    /// 进度框的「完成」「关闭」
    func dismissExport() {
        if exporting { cancelExport() } else { export = .idle }
    }

    /// 退出登录、换服务器、登录状态变了：丢掉表单和没做完的导出
    func sessionChanged() {
        if exporting { cancelExport() }
        showClose = false; showCloseConfirm = false; showCancel = false
        closeForm = .init(); cancelForm = .init()
        if export.sheetShown { export = .idle }
    }
}
