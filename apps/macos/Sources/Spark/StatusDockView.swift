import SwiftUI

/// 底部统一状态胶囊（设计文档 4.2）：收起时两行紧凑展示，点开 Popover 显示本机服务、iPhone、GitHub 三块。
struct StatusDockView: View {
    @ObservedObject var model: AppModel
    @State private var popoverOpen = false

    private var summary: StatusDockSummary {
        StatusDockSummary.build(
            state: model.state,
            activity: model.activity,
            transcribeCount: model.transcribeQueueCount,
            port: SparkServer.port
        )
    }

    var body: some View {
        VStack(spacing: 0) {
            Divider()
            Button {
                popoverOpen.toggle()
            } label: {
                VStack(alignment: .leading, spacing: 3) {
                    HStack(spacing: 7) {
                        Circle()
                            .fill(dotColor)
                            .frame(width: 7, height: 7)
                        Text(summary.title)
                            .font(.system(size: 12.5, weight: .medium))
                            .foregroundStyle(SparkTheme.inkPrimary)
                            .lineLimit(1)
                        Spacer(minLength: 0)
                    }
                    Text(summary.subtitle)
                        .font(.system(size: 11.5))
                        .foregroundStyle(summary.isErrorSubtitle ? Color.red : SparkTheme.inkMuted)
                        .lineLimit(1)
                        .padding(.leading, 14)
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 7)
                .frame(maxWidth: .infinity, alignment: .leading)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .padding(.horizontal, 6)
            .padding(.vertical, 6)
            .popover(isPresented: $popoverOpen, arrowEdge: .top) {
                StatusDockPopover(model: model, summary: summary, dismiss: { popoverOpen = false })
            }
        }
        .background(.bar)
        .alert("没看成", isPresented: Binding(
            get: { model.phoneCheckError != nil },
            set: { if !$0 { model.phoneCheckError = nil } }
        )) {
            Button("好", role: .cancel) {}
        } message: {
            Text(model.phoneCheckError ?? "")
        }
    }

    private var dotColor: Color {
        switch summary.tone {
        case .ok: return SparkTheme.statusOk
        case .warn: return SparkTheme.statusWarn
        case .error: return .red
        }
    }
}

private struct StatusDockPopover: View {
    @ObservedObject var model: AppModel
    let summary: StatusDockSummary
    let dismiss: () -> Void
    @State private var confirmRestart = false

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            // 1. 本机服务端
            serverSection
            Divider().padding(.vertical, 10)
            // 2. iPhone 数据线同步
            phoneSection
            Divider().padding(.vertical, 10)
            // 3. GitHub 备份
            githubSection
        }
        .padding(14)
        .frame(width: 306)
    }

    private var serverSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("本机服务端")
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundStyle(SparkTheme.inkPrimary)
                    Text("127.0.0.1:\(String(SparkServer.port)) · /api/v1")
                        .font(.system(size: 11.5))
                        .foregroundStyle(SparkTheme.inkMuted)
                        .monospacedDigit()
                }
                Spacer()
                Text(summary.serverBadge)
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(summary.tone == .ok ? SparkTheme.statusOk : summary.tone == .warn ? SparkTheme.statusWarn : Color.red)
            }
            HStack(spacing: 8) {
                Button(model.server.ownsProcess ? "重启服务" : "重新连接") {
                    if model.server.ownsProcess {
                        if model.activity.jobs > 0 {
                            confirmRestart = true
                        } else {
                            model.server.restart()
                        }
                    } else {
                        model.server.start()
                    }
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .confirmationDialog(
                    "还有 \(model.activity.jobs) 个任务在跑",
                    isPresented: $confirmRestart
                ) {
                    Button("仍然重启服务", role: .destructive) {
                        model.server.restart()
                    }
                    Button("取消", role: .cancel) {}
                } message: {
                    Text("重启本机服务会中断正在运行的任务。")
                }
                Button("查看日志") {
                    NSWorkspace.shared.open(SparkServer.logURL)
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                Spacer()
            }
        }
    }

    private var phoneSection: some View {
        let phone = model.activity.phone
        return HStack(alignment: .center, spacing: 8) {
            Button {
                dismiss()
                model.openSettings("cable")
            } label: {
                VStack(alignment: .leading, spacing: 2) {
                    Text("iPhone 数据线同步")
                        .font(.system(size: 13, weight: .medium))
                        .foregroundStyle(SparkTheme.inkPrimary)
                    Text(summary.phoneDetail)
                        .font(.system(size: 11.5))
                        .foregroundStyle((phone?.ok == false) ? Color.red : SparkTheme.inkMuted)
                        .lineLimit(2)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .help("打开设置里的数据线同步详情")

            if let phone {
                Button("再看一次") {
                    model.checkPhone()
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .disabled(phone.checking || model.state != .running)
            }
        }
    }

    private var githubSection: some View {
        HStack(alignment: .center, spacing: 8) {
            Button {
                dismiss()
                model.openSettings("sync")
            } label: {
                VStack(alignment: .leading, spacing: 2) {
                    Text("GitHub 备份")
                        .font(.system(size: 13, weight: .medium))
                        .foregroundStyle(SparkTheme.inkPrimary)
                    Text(summary.githubDetail)
                        .font(.system(size: 11.5))
                        .foregroundStyle(summary.githubSyncing ? SparkTheme.statusWarn : SparkTheme.inkMuted)
                        .lineLimit(2)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .help("打开设置里的 GitHub 同步状态")

            if summary.githubSyncing {
                Button("暂停同步") {
                    model.stopSync()
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .disabled(summary.githubPausing)
            } else {
                Text("空闲")
                    .font(.system(size: 12))
                    .foregroundStyle(SparkTheme.inkMuted)
            }
        }
    }
}
