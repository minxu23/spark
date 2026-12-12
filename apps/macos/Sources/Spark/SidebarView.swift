import SwiftUI

struct SidebarView: View {
    @ObservedObject var model: AppModel
    /// 「云端」一节折叠了没有（记住）
    @AppStorage("ui.cloudSectionOpen") private var cloudOpen = true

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
        .safeAreaInset(edge: .bottom) { StatusDockView(model: model) }
        // 实色底，不用系统的半透明侧栏材质：和标题栏同一个颜色，交界处看不出缝
        .background(SparkTheme.bgSidebar.ignoresSafeArea())
    }

    // MARK: - 阅读模式侧栏（流式入口 / 书架 / 固定 / 常看）

    private var readingSidebar: some View {
        List(selection: Binding<Place?>(
            get: {
                // 存着的云端栏没有了（种类栏消失等）：高亮落在回落后的那一栏
                if case .cloud(let tab) = model.readPlace { return .cloud(tab: model.cloud.shownTab(tab)) }
                return model.readPlace
            },
            set: { if let value = $0 { model.readPlace = value } }
        )) {
            Section {
                Label("最新", systemImage: "tray").tag(Place.latest)
                Label("稍后再读", systemImage: "clock").badge(model.laterCount).tag(Place.later)
                Label("星标", systemImage: "star").tag(Place.starred)
                Label("保险箱", systemImage: "lock").tag(Place.vault)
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

            if CloudLogic.entryVisible(fixtureOn: Fixture.isOn) {
                Section(isExpanded: $cloudOpen) {
                    ForEach(model.cloud.rows(), id: \.tab) { row in
                        Label(row.title, systemImage: row.symbol).tag(Place.cloud(tab: row.tab))
                    }
                } header: {
                    CloudSectionHeader(cloud: model.cloud)
                }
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
                            hasCover: model.source(show.rel)?.hasCover == true,
                            iconV: model.source(show.rel)?.iconV,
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
                            hasCover: model.source(show.rel)?.hasCover == true,
                            iconV: model.source(show.rel)?.iconV,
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
        .scrollContentBackground(.hidden)
        .modifier(CloudDialogs(cloud: model.cloud))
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
        .scrollContentBackground(.hidden)
    }
}

/// 「云端」节标题：名字，右边「···」菜单（订阅目录、账号、更换服务器、退出登录）。没填服务器地址时没有菜单
private struct CloudSectionHeader: View {
    @ObservedObject var cloud: CloudModel

    var body: some View {
        let a = cloud.account
        let closing = cloud.closing != nil
        let menu = CloudAccountLogic.menu(loggedIn: a.loggedIn, closing: closing, exporting: cloud.accountFlow.exporting)
        HStack {
            Text("云端")
                .font(.system(size: 12, weight: .semibold))
                .foregroundStyle(SparkTheme.inkMuted)
            Spacer(minLength: 0)
            if a.hasEndpoint && a.loggedIn && !closing {
                // 新用户找关注入口：菜单旁放一个直接的按钮，打开同一个订阅目录
                Button { cloud.showFollows = true } label: {
                    Image(systemName: "plus.circle")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(SparkTheme.inkMuted)
                }
                .buttonStyle(.borderless)
                .help("订阅目录：选要关注的订阅")
                .accessibilityLabel("订阅目录")
            }
            if a.hasEndpoint {
                Menu {
                    Button("订阅目录…") { cloud.showFollows = true }.disabled(!menu.others)
                    Divider()
                    if a.loggedIn {
                        Text("账号：\(a.email)")
                        if let exp = a.expires { Text("有效期到 \(exp.formatted(date: .abbreviated, time: .omitted))") }
                        if let t = CloudLogic.nicknameMenuTitle(a.nickname) { Button(t) { cloud.showNickname = true }.disabled(!menu.others) }
                    } else {
                        Text("账号：未登录")
                    }
                    Text("服务器：\(a.host)")
                    Divider()
                    if menu.others { CloudSocialToggle(social: cloud.social) }
                    if menu.others { FetchHelpToggle() }
                    if a.loggedIn {
                        Divider()
                        Button("导出我的数据…") { cloud.accountFlow.startExport() }.disabled(!menu.export)
                        if closing { Button("取消注销…") { cloud.accountFlow.openCancel() }.disabled(!menu.cancel) }
                        else { Button("注销账号…") { cloud.accountFlow.openClose() }.disabled(!menu.close) }
                        Divider()
                    }
                    Button("更换服务器…") { cloud.confirmChange = true }
                    Button("退出登录") { cloud.logout() }.disabled(!a.loggedIn)
                } label: {
                    Image(systemName: "ellipsis")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(SparkTheme.inkMuted)
                }
                .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize()
                .help("云端菜单")
                .accessibilityLabel("云端菜单")
            }
        }
        .padding(.top, 6)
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
    var hasCover = false
    var iconV: Int64? = nil
    let actionSymbol: String
    let actionHelp: String
    let onAction: () -> Void
    @State private var hovering = false
    @FocusState private var focused: Bool

    var body: some View {
        HStack(spacing: 8) {
            SourceCover(name: show.name, rel: show.rel, hasCover: hasCover, iconV: iconV, corner: 4)
                .frame(width: 18, height: 18)
            Text(show.name)
                .lineLimit(1)
            Spacer(minLength: 4)
            // 按钮一直在，鼠标不在行上时只是看不见（opacity 0）：键盘 Tab 和 VoiceOver 都能到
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
            .opacity(hovering || focused ? 1 : 0)
            .focused($focused)
        }
        .contentShape(Rectangle())
        .onHover { hovering = $0 }
    }
}
