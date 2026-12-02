import SwiftUI

struct SidebarView: View {
    @ObservedObject var model: AppModel

    var body: some View {
        VStack(spacing: 0) {
            Picker("主模式", selection: $model.mode) {
                ForEach(AppMode.allCases) { m in
                    Text(m.title).tag(m)
                }
            }
            .pickerStyle(.segmented)
            .labelsHidden()
            .padding(.horizontal, 12)
            .padding(.top, 10)
            .padding(.bottom, 8)

            if model.mode == .read {
                readingSidebar
            } else {
                workbenchSidebar
            }
        }
        .safeAreaInset(edge: .bottom) { footer }
    }

    // MARK: - 阅读模式侧栏（流式入口 / 书架 / 固定 / 常看）

    private var readingSidebar: some View {
        List(selection: Binding<Place?>(
            get: { model.readPlace },
            set: { if let value = $0 { model.readPlace = value } }
        )) {
            Section {
                Label("最新", systemImage: "tray").tag(Place.latest)
                Label("稍后再读", systemImage: "clock").badge(model.laterCount).tag(Place.later)
                Label("星标", systemImage: "star").tag(Place.starred)
            }

            Section {
                ForEach(model.shelfOrder) { item in
                    Label(item.title, systemImage: item.symbol)
                        .tag(Place.forShelf(item))
                }
                .onMove(perform: model.moveShelf)
            } header: {
                SidebarSectionHeader(title: "书架", hint: "可拖拽")
            }

            Section {
                if model.fixedShows.isEmpty {
                    Text("在播客、信息或会议中固定常看来源")
                        .font(.caption)
                        .foregroundStyle(SparkTheme.inkMuted)
                        .padding(.vertical, 2)
                } else {
                    ForEach(model.fixedShows) { show in
                        SidebarSourceRow(
                            show: show,
                            actionSymbol: "xmark",
                            actionHelp: "取消固定",
                            onAction: { model.unpinSource(show.rel) }
                        )
                        .tag(Place.show(show.rel))
                    }
                    .onMove(perform: model.moveFixed)
                }
            } header: {
                SidebarSectionHeader(title: "固定", hint: model.fixedShows.isEmpty ? nil : "\(model.fixedShows.count)")
            }

            if !model.frequentShows.isEmpty {
                Section {
                    ForEach(model.frequentShows) { show in
                        SidebarSourceRow(
                            show: show,
                            actionSymbol: "plus",
                            actionHelp: "固定到上方",
                            onAction: { model.pinSource(show.rel) }
                        )
                        .tag(Place.show(show.rel))
                    }
                } header: {
                    SidebarSectionHeader(title: "常看", hint: "自动")
                }
            }
        }
        .listStyle(.sidebar)
    }

    // MARK: - 工作台模式侧栏（采集与处理 / 思考与整理 / 系统）

    private var workbenchSidebar: some View {
        List(selection: Binding<Tool?>(
            get: { model.workbenchTool },
            set: { if let value = $0 { model.workbenchTool = value } }
        )) {
            ForEach(ToolGroup.allCases) { group in
                Section {
                    ForEach(group.tools) { tool in
                        HStack(spacing: 6) {
                            Label(tool.title, systemImage: tool.symbol)
                            Spacer(minLength: 0)
                            if tool == .transcribe, model.transcribeQueueCount > 0 {
                                Circle()
                                    .fill(SparkTheme.statusWarn)
                                    .frame(width: 6, height: 6)
                            }
                        }
                        .badge(tool == .transcribe ? model.transcribeQueueCount : 0)
                        .tag(tool)
                    }
                } header: {
                    SidebarSectionHeader(title: group.title)
                }
            }
        }
        .listStyle(.sidebar)
    }

    // MARK: - 底部状态栏（保留现有功能，2b 升级为统一状态胶囊 Popover）

    private var footer: some View {
        VStack(alignment: .leading, spacing: 0) {
            Divider()
            if model.activity.jobs > 0 {
                Label("\(model.activity.jobs) 个任务在跑", systemImage: "arrow.triangle.2.circlepath")
                    .font(.footnote).foregroundStyle(.secondary)
                    .padding(.horizontal, 12).padding(.top, 8)
            }
            ForEach(model.activity.syncs ?? [], id: \.self) { s in
                let github = s.hasPrefix("推到 GitHub") || s == "正在暂停"
                HStack(spacing: 6) {
                    Button { model.openSettings(github ? "sync" : "cable") } label: {
                        Label(s == "正在暂停" ? "正在暂停 GitHub 同步" : "正在" + s,
                              systemImage: "arrow.triangle.2.circlepath").lineLimit(1)
                    }
                    .buttonStyle(.plain)
                    .help("打开设置里的同步状态")
                    Spacer(minLength: 0)
                    if github {
                        Button { model.stopSync() } label: { Image(systemName: "pause.circle") }
                            .buttonStyle(.borderless).disabled(s == "正在暂停")
                            .help("暂停 GitHub 同步；推上去的留着，下次接着推")
                            .accessibilityLabel("暂停 GitHub 同步")
                    }
                }
                .font(.footnote).foregroundStyle(.secondary)
                .padding(.horizontal, 12).padding(.top, 8)
            }
            if let phone = model.activity.phone { phoneRow(phone) }
            Spacer().frame(height: 8)
        }
        .background(.bar)
    }

    private func phoneRow(_ p: SparkServer.Phone) -> some View {
        let when = Date(timeIntervalSince1970: p.at).formatted(date: .omitted, time: .shortened)
        let text = p.checking ? "正在看\(p.device)…"
            : !p.ok ? "\(p.device)：没看成"
            : "\(p.device)：\(when) 看过" + (p.saved > 0 ? "，带回 \(p.saved) 篇" : p.tasks > 0 ? "，收到 \(p.tasks) 个任务" : "")
        return HStack(spacing: 6) {
            Button { model.openSettings("cable") } label: {
                Label(text, systemImage: "iphone").lineLimit(1)
            }
            .buttonStyle(.plain)
            .help(p.ok ? "数据线连着时每分钟看一眼手机上新加的剪藏、复盘和任务；点开看同步详情" : p.error)
            Spacer(minLength: 0)
            Button { model.checkPhone() } label: { Image(systemName: "arrow.clockwise") }
                .buttonStyle(.borderless).disabled(p.checking).help("马上看手机上有没有新内容")
                .accessibilityLabel("检查手机")
        }
        .font(.footnote).foregroundStyle(p.ok ? Color.secondary : Color.red)
        .padding(.horizontal, 12).padding(.top, 8)
        .alert("没看成", isPresented: Binding(get: { model.phoneCheckError != nil }, set: { if !$0 { model.phoneCheckError = nil } })) {
            Button("好", role: .cancel) {}
        } message: { Text(model.phoneCheckError ?? "") }
    }
}

private struct SidebarSectionHeader: View {
    let title: String
    var hint: String? = nil

    var body: some View {
        HStack {
            Text(title)
                .font(.system(size: 12, weight: .semibold))
                .foregroundStyle(SparkTheme.inkMuted)
            Spacer(minLength: 0)
            if let hint, !hint.isEmpty {
                Text(hint)
                    .font(.system(size: 11))
                    .foregroundStyle(SparkTheme.inkMuted)
                    .monospacedDigit()
            }
        }
        .padding(.top, 6)
    }
}

private struct SidebarSourceRow: View {
    let show: ShowInfo
    let actionSymbol: String
    let actionHelp: String
    let onAction: () -> Void
    @State private var hovering = false

    var body: some View {
        HStack(spacing: 8) {
            Text(SidebarLogic.sourceAbbr(show.name))
                .font(.system(size: 10, weight: .semibold))
                .foregroundStyle(.white)
                .frame(width: 18, height: 18)
                .background(SparkTheme.badgeColor(for: show.rel), in: RoundedRectangle(cornerRadius: 5))
            Text(show.name)
                .lineLimit(1)
            Spacer(minLength: 4)
            if hovering {
                Button(action: onAction) {
                    Image(systemName: actionSymbol)
                        .font(.system(size: 10, weight: .semibold))
                        .foregroundStyle(SparkTheme.inkSecondary)
                        .frame(width: 18, height: 18)
                        .background(SparkTheme.bgHover, in: RoundedRectangle(cornerRadius: 4))
                }
                .buttonStyle(.plain)
                .help(actionHelp)
                .accessibilityLabel(actionHelp)
            }
        }
        .contentShape(Rectangle())
        .onHover { hovering = $0 }
    }
}
