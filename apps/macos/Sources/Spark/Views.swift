import SwiftUI
import WebKit

struct RootView: View {
    @ObservedObject var model: AppModel
    @AppStorage("ui.appearance") private var appearance = "system"
    @Environment(\.colorScheme) private var systemScheme
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    private var colorScheme: ColorScheme? {
        switch appearance {
        case "light": return .light
        case "dark": return .dark
        default: return nil
        }
    }

    private var isDarkActive: Bool {
        switch appearance {
        case "dark": return true
        case "light": return false
        default: return systemScheme == .dark
        }
    }

    private func toggleAppearance() {
        appearance = isDarkActive ? "light" : "dark"
    }

    var body: some View {
        NavigationSplitView {
            SidebarView(model: model)
                .navigationSplitViewColumnWidth(min: 200, ideal: 236, max: 280)
        } detail: {
            if case .failed(let message) = model.state {
                FailureView(model: model, message: message)
                    .navigationTitle("Spark")
            } else {
                // 双模式在 ZStack 里同时保活：切走时不销毁、不重新载入正文与网页工具
                ZStack {
                    readingStage
                        .opacity(model.mode == .read ? 1 : 0)
                        .allowsHitTesting(model.mode == .read)
                        .accessibilityHidden(model.mode != .read)

                    workbenchStage
                        .opacity(model.mode == .workbench ? 1 : 0)
                        .allowsHitTesting(model.mode == .workbench)
                        .accessibilityHidden(model.mode != .workbench)
                }
                .navigationTitle(model.placeTitle)
            }
        }
        .toolbar {
            ToolbarItem(placement: .navigation) {
                NavHistoryButtons(
                    pane: model.currentPaneIfLoaded,
                    enabled: model.hasActiveWebPane
                )
            }
            ToolbarItemGroup(placement: .primaryAction) {
                // ⌘K 已是「快速跳转」，智能体用 ⌘J
                Button {
                    model.toggleAgent()
                } label: {
                    Label(model.agentName, systemImage: "sparkles")
                        .labelStyle(.titleAndIcon)
                }
                .keyboardShortcut("j")
                .help("和\(model.agentName)对话（⌘J）")
                .accessibilityLabel(model.agentName)
                .disabled(model.state != .running)

                Button {
                    model.openQuickCapture()
                } label: {
                    Label("收录", systemImage: "plus")
                }
                .help("收录网页、社交帖子或论文（⌘N）")
                .disabled(model.state != .running)

                Button {
                    toggleAppearance()
                } label: {
                    Image(systemName: isDarkActive ? "sun.max" : "moon")
                }
                .help(isDarkActive ? "切换为浅色外观" : "切换为深色外观")
                .accessibilityLabel(isDarkActive ? "切换为浅色外观" : "切换为深色外观")
            }
        }
        .overlay {
            if model.paletteVisible {
                CommandPaletteView(model: model)
            }
        }
        .overlay {
            // 打开、收起：120ms 淡入淡出加一点缩放；系统设了「减少动态效果」时直接出现
            ZStack {
                if model.agentVisible {
                    AgentOverlay(model: model)
                        .transition(.opacity.combined(with: .scale(scale: 0.98, anchor: .top)))
                }
            }
            .animation(reduceMotion ? nil : .easeOut(duration: 0.12), value: model.agentVisible)
        }
        .frame(minWidth: 960, minHeight: 600)
        // 标题栏和侧栏用同一个底色（设计文档 3.1 bg.sidebar）：系统默认侧栏是半透明材质、标题栏是另一种底色，
        // 窗口在前台时两块交界处颜色不一样
        .toolbarBackground(SparkTheme.bgSidebar, for: .windowToolbar)
        .toolbarBackground(.visible, for: .windowToolbar)
        .preferredColorScheme(colorScheme)
        .sheet(isPresented: $model.quickCaptureVisible) {
            QuickCaptureSheet(clipComposer: model.clipComposer, paperComposer: model.paperComposer, model: model)
        }
        .alert(item: $model.clipNotice) { n in
            n.path.isEmpty
                ? Alert(title: Text(n.title), message: Text(n.message), dismissButton: .cancel(Text("好")))
                : Alert(title: Text(n.title), message: Text(n.message),
                        primaryButton: .default(Text("打开剪藏")) { model.openClip(n.path) },
                        secondaryButton: .cancel(Text("好")))
        }
        .alert(item: $model.refetchPrompt) { p in
            p.canLogin
                ? Alert(title: Text("没重新抓成"), message: Text(p.message),
                        primaryButton: .default(Text("登录这个网站…")) {
                            if let origin = p.item.origin, let url = URL(string: origin) { model.loginSite = .init(url: url, item: p.item) }
                        },
                        secondaryButton: .cancel(Text("好")))
                : Alert(title: Text("没重新抓成"), message: Text(p.message), dismissButton: .cancel(Text("好")))
        }
        .alert(item: $model.videoConfirm) { c in
            Alert(title: Text("视频比较大"),
                  message: Text("这个视频\(c.sizeText)\(c.seconds > 0 ? "，时长 \(VideoDownload.durationText(c.seconds))" : "")，会存进笔记库。要下载吗？"),
                  primaryButton: .default(Text("下载")) { model.downloadVideo(c.item, confirmed: true) },
                  secondaryButton: .cancel(Text("不下载")))
        }
        .sheet(item: $model.loginSite) { site in
            ArticleLoginSheet(site: site, model: model)
        }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
            model.refresh()
        }
    }

    /// 阅读模式主舞台：三栏列表+正文保持存活；播客、信息、会议是宽屏目录页（第 3 批）
    private var readingStage: some View {
        ZStack {
            GeometryReader { geo in
                HSplitView {
                    ItemList(model: model)
                        .frame(minWidth: ReadingLayout.listMin, idealWidth: 316, maxWidth: 440)
                    HStack(spacing: 0) {
                        ReaderPane(model: model, pane: model.reader)
                            .frame(minWidth: ReadingLayout.readerMin)
                        // 放不下检视栏时不硬塞：各列最小宽度加起来超过窗口，SwiftUI 会把整排往左推，侧栏被挤出窗口
                        if model.inspectorOpen && ReadingLayout.inspectorFits(geo.size.width) {
                            Divider()
                            InspectorView(model: model, pane: model.reader)
                        }
                    }
                }
                .onAppear { model.inspectorFits = ReadingLayout.inspectorFits(geo.size.width) }
                .onChange(of: geo.size.width) { model.inspectorFits = ReadingLayout.inspectorFits(geo.size.width) }
            }
            .opacity(model.readPlace.isWideStage ? 0 : 1)
            .allowsHitTesting(!model.readPlace.isWideStage)

            if model.readPlace == .vault {
                VaultView(vault: model.vault)
            }

            if case .cloud(let tab) = model.readPlace {
                CloudView(model: model.cloud, tab: tab)
            }

            // 打开过的目录页都留着（切走时不销毁），返回时停在原来的滚动位置和筛选条件
            ForEach(model.openedDirectories) { kind in
                let active = model.readPlace == .directory(kind)
                DirectoryView(model: model, kind: kind)
                    .opacity(active ? 1 : 0)
                    .allowsHitTesting(active)
                    .accessibilityHidden(!active)
            }
        }
        // 文章「放进保险箱」时保险箱锁着：弹解锁框，解开后接着放
        .background(VaultUnlockSheetHost(vault: model.vault))
    }

    /// 工作台主舞台：已打开的网页工具在单一 AppKit 容器中保活，切回时不重载、滚动位置不变
    private var workbenchStage: some View {
        let webTools = model.openedTools.filter { !$0.isNative && $0 != .readingNotes }
        let panes: [(Tool, WebPane)] = webTools.compactMap { tool in
            model.existingPane(tool).map { (tool, $0) }
        }
        let showWebDeck = !model.workbenchTool.isNative && model.workbenchTool != .readingNotes
        return ZStack {
            WebPaneDeck(panes: panes, activeKey: showWebDeck ? model.workbenchTool : nil)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .allowsHitTesting(showWebDeck)
                .accessibilityHidden(!showWebDeck)

            if model.openedTools.contains(.readingNotes) || model.jottingsOpened || model.workbenchTool == .readingNotes {
                let active = model.workbenchTool == .readingNotes
                ReadingNotesWorkbenchView(model: model)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .opacity(active ? 1 : 0)
                    .allowsHitTesting(active)
                    .accessibilityHidden(!active)
            }

            if model.workbenchTool == .transcribe {
                TranscribeQueueView(model: model)
            }

            if model.state != .running {
                ProgressView("正在启动 Spark…")
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .background(SparkTheme.bgWindow)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .onAppear { model.ensureWorkbenchLoaded() }
    }
}

/// 工作台「读书笔记与随手记」合并视图：顶部分两页，各自保活对应 WebPane
private struct ReadingNotesWorkbenchView: View {
    @ObservedObject var model: AppModel

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Picker("分页", selection: $model.readingNotesTab) {
                    ForEach(ReadingNotesTab.allCases) { tab in
                        Text(tab.title).tag(tab)
                    }
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .frame(width: 220)
                Spacer()
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 8)
            .background(SparkTheme.bgList)
            Divider()
            WebPaneDeck(
                panes: [
                    model.existingPane(.readingNotes).map { (ReadingNotesTab.readingNotes, $0) },
                    model.existingJottingsPane().map { (ReadingNotesTab.jottings, $0) },
                ].compactMap { $0 },
                activeKey: model.readingNotesTab
            )
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .onAppear { model.ensureWorkbenchLoaded() }
        .onChange(of: model.readingNotesTab) { model.ensureWorkbenchLoaded() }
    }
}

private struct ItemList: View {
    @ObservedObject var model: AppModel
    @FocusState private var searching: Bool
    @AppStorage("clips.sort") private var clipsSort = ClipSort.clipped.rawValue
    /// 信息订阅文件夹自己的排法，默认按发布时间（批量抓来的旧文章不排成今天）
    @AppStorage("feed.sort") private var feedSort = ClipSort.published.rawValue
    private var clipSort: String {
        get { model.readPlace.isFeedFolder ? feedSort : clipsSort }
        nonmutating set { if model.readPlace.isFeedFolder { feedSort = newValue } else { clipsSort = newValue } }
    }
    @State private var clipTag: String?
    /// 按 Delete 键要删的那篇（先确认，同阅读栏「···」里的「删除」）
    @State private var deleting: Item?

    /// 剪藏：按标签筛、按选的方式排；搜索结果和别的位置原样。信息订阅里有文章的也一样（同一种列表）
    private var clipMode: Bool {
        guard model.search.isEmpty else { return false }
        return model.readPlace.isClipList || feedArticles
    }
    /// 信息订阅文件夹里有文章（也可能夹着单集）
    private var feedArticles: Bool { model.readPlace.isFeedFolder && model.items.contains { Place.isArticleID($0.id) } }
    private var shown: [Item] {
        guard clipMode else { return model.items }
        let sort = ClipSort(rawValue: clipSort) ?? .clipped
        let picked = model.items.filter {
            clipTag == nil || (clipTag == Self.starTag ? $0.starred == true : ($0.tags ?? []).contains(clipTag!))
        }
        // 置顶的排最前（同手机）
        let sorted = sort.apply(picked)
        return sorted.filter { $0.pinned == true } + sorted.filter { $0.pinned != true }
    }
    /// 列表的行：fold.id 相同的几篇收成一行（搜索结果不收）
    private var entries: [ListEntry] {
        model.search.isEmpty ? FoldLogic.group(shown) : shown.map { .item($0) }
    }
    /// 选中的行：折叠行用 fold:<id>，文章用路径；点折叠行在阅读栏打开折叠页
    private var listSelection: Binding<String?> {
        Binding(
            get: { model.pickedFold.map { FoldLogic.rowPrefix + $0 } ?? model.picked },
            set: { new in
                if let new, new.hasPrefix(FoldLogic.rowPrefix) {
                    model.openFold(String(new.dropFirst(FoldLogic.rowPrefix.count)))
                } else {
                    model.pickedFold = nil
                    model.picked = new
                }
            }
        )
    }
    /// 筛选里的「星标」：只看加了星标的剪藏（同手机书架的「星标」分类）
    static let starTag = "\u{1}starred"
    private var starCount: Int { model.items.filter { $0.starred == true }.count }
    /// 标签筛选按钮上的字：跟菜单里选中的那一项一样（「全部 72」「星标 3」「AI工具 5」）
    private var clipTagTitle: String {
        guard let t = clipTag else { return "全部 \(model.items.count)" }
        if t == Self.starTag { return "星标 \(starCount)" }
        return "\(t) \(clipTags.first { $0.0 == t }?.1 ?? 0)"
    }
    /// 标签按篇数从多到少
    private var clipTags: [(String, Int)] {
        var count: [String: Int] = [:]
        for item in model.items { for t in Set(item.tags ?? []) { count[t, default: 0] += 1 } }
        return count.sorted { ($0.value, $1.key) > ($1.value, $0.key) }
    }

    var body: some View {
        VStack(spacing: 0) {
            if let back = model.directoryReturn, case .show(let rel) = model.readPlace {
                DirectoryBreadcrumb(model: model, back: back, rel: rel)
                Divider()
            }
            HStack(spacing: 6) {
                Image(systemName: "magnifyingglass").foregroundStyle(.secondary)
                TextField("搜索全部笔记", text: $model.search)
                    .textFieldStyle(.plain)
                    .focused($searching)
                    .onChange(of: model.search) { model.runSearch() }
                if !model.search.isEmpty {
                    Button { model.search = "" } label: { Image(systemName: "xmark.circle.fill") }
                        .buttonStyle(.plain).foregroundStyle(.secondary)
                }
            }
            .padding(8)
            .background(.quaternary.opacity(0.6), in: RoundedRectangle(cornerRadius: 7))
            .padding(10)
            .background(Button("") { searching = true }.keyboardShortcut("f", modifiers: [.command, .shift]).hidden())

            if clipMode, !model.items.isEmpty { clipBar }
            PendingVideosBanner(model: model)   // 超过 100 MB 等确认的视频（core/clip_video.confirm_list）
            SeriesFoldBanner(model: model)   // 自动折叠了定期发布的系列：一行提示，能撤销（core/series_fold.py）
            if !model.homeURL.isEmpty, model.search.isEmpty {
                Button { model.openHome() } label: {
                    Label(feedArticles ? "订阅总览" : "节目总结", systemImage: "text.book.closed").frame(maxWidth: .infinity, alignment: .leading)
                }
                .buttonStyle(.plain).foregroundStyle(.tint)
                .padding(.horizontal, 16).padding(.bottom, 8)
            }
            Divider()

            if model.items.isEmpty {
                Group {
                    if model.loadingItems {
                        ProgressView()
                    } else {
                        Text(model.search.isEmpty ? "这里还没有内容" : "没有找到").foregroundStyle(.secondary)
                    }
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                List(selection: listSelection) {
                  ForEach(entries) { entry in
                    switch entry {
                    case .fold(let group):
                        FoldRow(group: group, selected: model.pickedFold == group.id)
                            .tag(group.rowID)
                            .listRowSeparator(.hidden)
                    case .item(let item):
                    ItemRow(item: item, source: item.show == model.placeTitle ? "" : item.show,
                            published: clipMode && clipSort == ClipSort.published.rawValue).tag(item.id)
                        .contextMenu {
                            // 右键：星标（剪藏、单集、会议、信息、报告都能加）；文章（剪藏、信息订阅里的）还能置顶（同手机列表右滑、长按）
                            if Place.isArticleID(item.id), item.legacy != true {
                                Button(item.pinned == true ? "取消置顶" : "置顶") { setFlag(item, "pinned", item.pinned != true) }
                            }
                            Button(item.starred == true ? "取消星标" : "加星标") { setFlag(item, "starred", item.starred != true) }
                            Button(item.later == true ? "移出稍后再读" : "稍后再读") { setFlag(item, "later", item.later != true) }
                            // 信息订阅的文章右键：存进剪藏（同手机右滑）
                            if let origin = item.origin {
                                Button(item.saved == true ? "已在剪藏里" : model.clipSaving.contains(origin) ? "正在存进剪藏…" : "存进剪藏") {
                                    model.saveToClips(item)
                                }
                                .disabled(item.saved == true || model.clipSaving.contains(origin))
                            }
                        }
                    }
                  }
                }
                .listStyle(.inset)
                // Delete 键：删当前选中的这一篇（折叠行不删）。能删的范围、确认框同阅读栏的「删除」
                .onDeleteCommand {
                    if model.canRetitle, model.pickedFold == nil, let item = model.pickedItem { deleting = item }
                }
            }
        }
        .confirmationDialog(deleting.map { "删掉这篇\(Place.articleKind($0.id))？" } ?? "删掉？",
                            isPresented: Binding(get: { deleting != nil }, set: { if !$0 { deleting = nil } }),
                            presenting: deleting) { item in
            Button("移到废纸篓", role: .destructive) {
                Task { flagTitle = "没删成"; flagError = await model.delete(item) }
            }
            Button("取消", role: .cancel) {}
        } message: { _ in
            Text("笔记库里这篇移进废纸篓，想要回来可以从废纸篓拖出来。")
        }
        .onChange(of: model.readPlace) { clipTag = nil }
        .alert(flagTitle, isPresented: Binding(get: { flagError != nil }, set: { if !$0 { flagError = nil } })) {
            Button("好", role: .cancel) {}
        } message: {
            Text(flagError ?? "")
        }
    }

    @State private var flagError: String?
    @State private var flagTitle = "没改成"
    private func setFlag(_ item: Item, _ key: String, _ on: Bool) {
        Task { flagTitle = "没改成"; flagError = await model.flag(item, key, on) }
    }

    /// 剪藏列表上面一行：标签筛选、排序
    private var clipBar: some View {
        VStack(spacing: 0) {
            HStack(spacing: 8) {
                // 用菜单按钮（同右边的排序）：弹出式 Picker 在这里量不出宽度，「全部 72」只剩一个箭头
                Menu {
                    Picker("标签", selection: $clipTag) {
                        Text("全部 \(model.items.count)").tag(String?.none)
                        if starCount > 0 { Text("星标 \(starCount)").tag(String?.some(Self.starTag)) }
                        ForEach(clipTags, id: \.0) { t, n in Text("\(t) \(n)").tag(String?.some(t)) }
                    }
                    .pickerStyle(.inline).labelsHidden()
                } label: {
                    Label(clipTagTitle, systemImage: "tag")
                }
                .menuStyle(.borderlessButton).fixedSize()
                .help("按标签筛")
                Spacer()
                Menu {
                    Picker("排序", selection: Binding(get: { clipSort }, set: { clipSort = $0 })) {
                        ForEach(ClipSort.allCases) { Text($0.title).tag($0.rawValue) }
                    }
                    .pickerStyle(.inline).labelsHidden()
                } label: {
                    Label((ClipSort(rawValue: clipSort) ?? .clipped).title, systemImage: "arrow.up.arrow.down")
                }
                .menuStyle(.borderlessButton).fixedSize()
                .help("排序")
            }
            .font(.callout)
            .padding(.horizontal, 12).padding(.bottom, model.fillStatus == nil && missing.isEmpty ? 8 : 4)
            fillRow
        }
    }

    /// 缺摘要或者英文没译完的剪藏
    private var missing: [String] { model.items.filter { $0.needs == true }.map(\.id) }

    /// 补全按钮和进度
    @ViewBuilder private var fillRow: some View {
        if model.filling || model.fillStatus != nil || !missing.isEmpty {
            HStack(spacing: 6) {
                if model.filling { ProgressView().controlSize(.small) }
                if let status = model.fillStatus {
                    Text(status).foregroundStyle(.secondary).lineLimit(2).textSelection(.enabled)
                }
                Spacer()
                if !model.filling, !missing.isEmpty {
                    Button("补全 \(missing.count) 篇") { model.fill(missing) }
                        .help("给缺摘要、英文没译完的文章补上，会调用模型")
                }
            }
            .font(.callout)
            .padding(.horizontal, 12).padding(.bottom, 8)
        }
    }
}

/// 从目录页点进来源后，列表顶上的面包屑：「← 返回播客」和「固定 / 已固定」
private struct DirectoryBreadcrumb: View {
    @ObservedObject var model: AppModel
    let back: SourceKind
    let rel: String

    var body: some View {
        let fixed = model.isFixed(rel)
        HStack(spacing: 8) {
            Button { model.backToDirectory() } label: {
                Label("返回\(back.title)", systemImage: "chevron.left")
            }
            .buttonStyle(.plain)
            .foregroundStyle(SparkTheme.accent)
            .help("回到\(back.title)目录（停在原来的位置）")
            Spacer()
            Button(fixed ? "已固定" : "固定") {
                if fixed { model.unpinSource(rel) } else { model.pinSource(rel) }
            }
            .buttonStyle(.bordered)
            .controlSize(.small)
            .help(fixed ? "取消固定" : "固定到侧栏")
        }
        .font(.system(size: 12.5))
        .padding(.horizontal, 12)
        .padding(.vertical, 8)
    }
}

/// 折叠行（A 样式）：组名加篇数徽标，下面写最新一篇的标题，再下面是未读数和日期跨度
private struct FoldRow: View {
    let group: FoldGroup
    let selected: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 6) {
                Text(group.name).font(.system(size: 13, weight: .semibold)).lineLimit(1)
                Text("\(group.count)")
                    .font(.system(size: 10.5, weight: .medium))
                    .foregroundStyle(SparkTheme.accent)
                    .padding(.horizontal, 5).padding(.vertical, 1)
                    .background(SparkTheme.accentSoft, in: Capsule())
                    .accessibilityLabel("\(group.count) 篇")
                Spacer(minLength: 0)
            }
            Text(group.latestLine).font(.caption).foregroundStyle(.secondary).lineLimit(1)
            Text(group.statusLine).font(.caption).foregroundStyle(SparkTheme.inkMuted).lineLimit(1)
        }
        .padding(.horizontal, 9).padding(.vertical, 7)
        .background(SparkTheme.bgHover, in: RoundedRectangle(cornerRadius: 7, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 7, style: .continuous)
            .stroke(selected ? SparkTheme.accent : SparkTheme.borderHairline, lineWidth: selected ? 1.5 : 0.5))
        .padding(.vertical, 2)
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(group.name)，\(group.count) 篇。\(group.latestLine)。\(group.statusLine)")
        .accessibilityHint("打开这一组")
    }
}

private struct ItemRow: View {
    let item: Item
    let source: String
    /// 按发表日期排时，日期写发表日期
    var published = false

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 7) {
            Circle().fill(item.read ? Color.clear : Color.accentColor).frame(width: 7, height: 7)
            VStack(alignment: .leading, spacing: 3) {
                HStack(alignment: .firstTextBaseline, spacing: 4) {
                    if item.pinned == true {
                        Image(systemName: "pin.fill").font(.system(size: 10)).foregroundStyle(.orange).accessibilityLabel("置顶")
                    }
                    Text(item.title).font(.system(size: 13, weight: item.read ? .regular : .medium)).lineLimit(2)
                    if item.starred == true {
                        Image(systemName: "star.fill").font(.system(size: 10)).foregroundStyle(.yellow).accessibilityLabel("星标")
                    }
                    if item.later == true {
                        Text("稍后再读").font(.system(size: 10)).foregroundStyle(.tint)
                            .padding(.horizontal, 4).padding(.vertical, 1)
                            .overlay(RoundedRectangle(cornerRadius: 3).stroke(.tint.opacity(0.6), lineWidth: 0.5))
                    }
                    if item.note == true {
                        Image(systemName: "note.text").font(.system(size: 10)).foregroundStyle(.secondary)
                            .accessibilityLabel(RemarkLogic.markLabel)
                    }
                    if item.stub == true {
                        Text("正文还没抓到").font(.system(size: 10)).foregroundStyle(.secondary)
                    }
                }
                let day = published && !(item.published ?? "").isEmpty ? "发布于 " + item.published! : item.date
                let meta = [source, day].filter { !$0.isEmpty }.joined(separator: "  ")
                if !meta.isEmpty {
                    Text(meta).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                }
                if let snippet = item.snippet, !snippet.isEmpty {
                    Text(snippet).font(.caption).foregroundStyle(.secondary).lineLimit(2)
                }
            }
        }
        .padding(.vertical, 4)
    }
}

private struct ReaderPane: View {
    @ObservedObject var model: AppModel
    @ObservedObject var pane: WebPane
    @State private var prefsOpen = false
    @State private var renaming = false
    @State private var newTitle = ""
    @State private var renameError: String?
    @State private var deleting: Item?
    /// 「放进保险箱」先确认（docs/方案-保险箱.md §8.1：已同步到 GitHub 的旧版本不会被抹掉）
    @State private var vaulting: Item?
    @State private var errorTitle = "没改成"
    @State private var cloudShare: CloudClipShareRequest?
    @State private var remarking: RemarkTarget?

    /// 推荐到广场：先从本机笔记库读这篇的原文（去笔记、挑图都在本机做），再打开面板
    private func shareToCloud(_ item: Item) {
        Task {
            guard let d = await model.localFile(item.id) else {
                errorTitle = "没打开"; renameError = "没读到这篇的原文，请确认 Spark 服务在运行"
                return
            }
            let folder = (item.id as NSString).deletingLastPathComponent
            cloudShare = CloudClipShareRequest(title: item.title, text: String(decoding: d, as: UTF8.self)) { [model] name in
                await model.localFile(folder + "/attachments/" + name)
            }
        }
    }

    var body: some View {
        WebHost(pane: pane)
            .overlay(alignment: .topTrailing) {
                if model.findVisible { FindBar(model: model, pane: pane) }
            }
            .alert("改名称", isPresented: $renaming) {
                TextField("名称", text: $newTitle)
                Button("改名称") {
                    let title = newTitle.trimmingCharacters(in: .whitespacesAndNewlines)
                    Task { errorTitle = "没改成"; renameError = title.isEmpty ? "名称不能是空的" : await model.retitle(title) }
                }
                Button("取消", role: .cancel) {}
            } message: {
                Text("只改显示的名称，文件名不变。")
            }
            .confirmationDialog(deleting.map { "删掉这篇\(Place.articleKind($0.id))？" } ?? "删掉？",
                                isPresented: Binding(get: { deleting != nil }, set: { if !$0 { deleting = nil } }),
                                presenting: deleting) { item in
                Button("移到废纸篓", role: .destructive) {
                    Task { errorTitle = "没删成"; renameError = await model.delete(item) }
                }
                Button("取消", role: .cancel) {}
            } message: { _ in
                Text("笔记库里这篇移进废纸篓，想要回来可以从废纸篓拖出来。")
            }
            .confirmationDialog("把这篇放进保险箱？", isPresented: Binding(get: { vaulting != nil }, set: { if !$0 { vaulting = nil } }),
                                presenting: vaulting) { item in
                Button("放进保险箱") {
                    Task { errorTitle = "没放进保险箱"; renameError = await model.vault.requestPut(item.id) }
                }
                Button("取消", role: .cancel) {}
            } message: { _ in
                Text("放进后要输入保险箱密码才能看，也不再发给模型、不进搜索。这篇之前已同步到 GitHub 的版本不会被抹掉。")
            }
            .sheet(item: $cloudShare) { CloudClipSharePanel($0) }
            .sheet(item: $remarking) { RemarkSheet(model: model, target: $0) }
            .alert(errorTitle, isPresented: Binding(get: { renameError != nil }, set: { if !$0 { renameError = nil } })) {
                Button("好") {}
            } message: {
                Text(renameError ?? "")
            }
            .navigationTitle(model.placeTitle)
            .toolbar {
                if model.mode == .read && !model.readPlace.isWideStage {
                    if let item = model.pickedItem, item.files.count > 1 {
                        ToolbarItem(placement: .principal) {
                            Picker("版本", selection: $model.fileIndex) {
                                ForEach(item.files.indices, id: \.self) { Text(item.files[$0].label).tag($0) }
                            }
                            .pickerStyle(.segmented).labelsHidden()
                        }
                    }
                    ToolbarItemGroup(placement: .primaryAction) {
                        // 星标：正在看的这篇（一期节目记在小结上），收进左边的「星标」
                        if let item = model.pickedItem {
                            Button {
                                Task { errorTitle = "没改成"; renameError = await model.flag(item, "starred", item.starred != true) }
                            } label: {
                                Label(item.starred == true ? "取消星标" : "加星标", systemImage: item.starred == true ? "star.fill" : "star")
                            }
                            .help(item.starred == true ? "取消星标" : "加星标，收进左边的「星标」")
                            .disabled(model.state != .running)
                            // 稍后再读：紧挨星标，收进左边的「稍后再读」；读完移出，文章留在原来的地方
                            Button {
                                Task { errorTitle = "没改成"; renameError = await model.flag(item, "later", item.later != true) }
                            } label: {
                                Label(item.later == true ? "移出稍后再读" : "稍后再读",
                                      systemImage: item.later == true ? "clock.fill" : "clock")
                            }
                            .help(item.later == true ? "移出稍后再读" : "稍后再读，收进左边的「稍后再读」")
                            .disabled(model.state != .running)
                        }
                        // 备注：文章、单集、演讲都有这个独立按钮（单集和演讲没有「更多」菜单）；有备注时用强调色
                        if model.canRemark, let item = model.pickedItem {
                            let has = item.note == true
                            Button { remarking = RemarkTarget(path: item.id, title: item.title) } label: {
                                Label(RemarkLogic.buttonTitle(hasNote: has), systemImage: "note.text")
                                    .foregroundStyle(has ? AnyShapeStyle(.tint) : AnyShapeStyle(.primary))
                            }
                            .help(has ? "改这篇的备注" : "给这篇写备注")
                            .disabled(model.state != .running)
                        }
                        // 信息订阅的文章：存进剪藏
                        if let item = model.pickedItem, let origin = item.origin {
                            let saving = model.clipSaving.contains(origin)
                            Button { model.saveToClips(item) } label: {
                                Label(item.saved == true ? "已在剪藏里" : "存进剪藏",
                                      systemImage: item.saved == true ? "bookmark.fill" : saving ? "hourglass" : "bookmark")
                            }
                            .help(item.saved == true ? "这篇已经在剪藏里了" : saving ? "正在抓全文和图片" : "存进剪藏：按原文链接抓全文和图片")
                            .disabled(item.saved == true || saving || model.state != .running)
                        }
                        // 文章（剪藏、信息订阅里的）和复盘的「更多」：改名称、置顶、补摘要、删除，跟手机文章里的「更多」一样
                        if model.canRetitle, let item = model.pickedItem {
                            let isClip = Place.isArticleID(item.id)
                            Menu {
                                Button("改名称…") { newTitle = item.title; renaming = true }
                                if model.canRemark {
                                    Button(item.note == true ? "改备注…" : "备注…") { remarking = RemarkTarget(path: item.id, title: item.title) }
                                }
                                if isClip {
                                    // 旧写法的信息文章（没有文件头）：服务不收置顶、重写摘要，不给这两项
                                    if item.legacy != true {
                                        Button(item.pinned == true ? "取消置顶" : "置顶") {
                                            Task { errorTitle = "没改成"; renameError = await model.flag(item, "pinned", item.pinned != true) }
                                        }
                                        Divider()
                                    }
                                    // 按缺什么起名：只缺译文写「翻译成中文」，只缺摘要写「补摘要」；都不缺就不放
                                    if let title = ArticleMenuLogic.fillTitle(fill: item.fill, needs: item.needs) {
                                        Button(title) { model.fill([item.id]) }.disabled(model.filling)
                                    }
                                    // 很短的文章、订阅源预告不写摘要（服务给 resummarize: false），不放这一项
                                    if ArticleMenuLogic.showsResummarize(legacy: item.legacy, resummarize: item.resummarize) {
                                        Button(ArticleMenuLogic.resummarizeTitle(lacksSummary: item.lacksSummary)) { model.fill([item.id], mode: "resummarize") }.disabled(model.filling)
                                    }
                                    // 存了视频链接、还没下载的推文：下载到文章旁边的 video 文件夹（超过 100 MB 先问）
                                    if let title = ArticleMenuLogic.videoTitle(video: item.video) {
                                        Button(title) { model.downloadVideo(item) }.disabled(model.filling)
                                    }
                                    // 订阅里的文章有原文链接：在这台 Mac 上抓原文页（带登录过的网站的 Cookie）换掉正文。旧写法的不放
                                    if item.legacy != true, item.origin != nil {
                                        Button("重新抓取正文") { model.refetchBody(item) }.disabled(model.filling)
                                        // 页面公开部分跟旧正文差不多长时服务不会报错、弹窗不出现：随时能直接打开登录窗口
                                        Button("登录这个网站…") {
                                            if let origin = item.origin, let url = URL(string: origin) { model.loginSite = .init(url: url, item: item) }
                                        }.disabled(model.filling)
                                    }
                                }
                                if CloudClipShareRequest.allowed(id: item.id, stub: item.stub == true) {
                                    Divider()
                                    Button("推荐到广场…") { shareToCloud(item) }
                                }
                                Divider()
                                if isClip {
                                    Button("放进保险箱…") { vaulting = item }
                                }
                                Button("删除\(Place.articleKind(item.id))…", role: .destructive) { deleting = item }
                            } label: {
                                Image(systemName: model.filling ? "hourglass" : "ellipsis.circle")
                            }
                            .help(model.filling ? (model.fillStatus ?? "正在补摘要") : "改名称、删除" + (isClip ? "、补摘要、翻译、重写摘要、重新抓取正文、登录这个网站" : ""))
                        }
                        if pane.isBilingual {
                            Picker("语言", selection: Binding(get: { pane.speech }, set: { pane.setSpeech($0) })) {
                                Text("中文").tag("zh")
                                Text("英文").tag("en")
                                Text("对照").tag("both")
                            }
                            .pickerStyle(.segmented).labelsHidden().help("中文、英文或中英对照")
                        }
                        if pane.hasDeck {
                            Button { pane.clickAction("a.btn[aria-label=\\\"看演示\\\"]") } label: {
                                Image(systemName: "play.rectangle")
                            }.help("看演示")
                        }
                        if pane.hasObsidian {
                            Button { pane.clickAction("a.btn[href^=\\\"obsidian:\\\"]") } label: {
                                Image(systemName: "arrow.up.forward.app")
                            }.help("在 Obsidian 打开")
                        }
                        Button { prefsOpen.toggle() } label: { Text("Aa").font(.system(size: 14, weight: .medium, design: .serif)) }
                            .help("阅读设置（和网页阅读页同一份）")
                            .popover(isPresented: $prefsOpen, arrowEdge: .bottom) { ReadPrefs(pane: pane) }
                        Button { model.inspectorOpen.toggle() } label: {
                            Image(systemName: "sidebar.right")
                        }
                        .disabled(!model.inspectorFits)
                        .help(!model.inspectorFits ? "窗口太窄，放宽一些才能显示检视栏"
                              : model.inspectorOpen ? "收起检视栏（目录、批注、相关）" : "展开检视栏（目录、批注、相关）")
                        .accessibilityLabel(model.inspectorOpen ? "收起检视栏" : "展开检视栏")
                    }
                }
            }
    }
}

private struct FindBar: View {
    @ObservedObject var model: AppModel
    let pane: WebPane
    @State private var text = ""
    @State private var missing = false
    @FocusState private var focused: Bool

    var body: some View {
        HStack(spacing: 6) {
            TextField("在这一篇里查找", text: $text)
                .textFieldStyle(.plain).frame(width: 180).focused($focused)
                .foregroundStyle(missing ? Color.red : Color.primary)
                .onSubmit { find(backwards: NSEvent.modifierFlags.contains(.shift)) }
            Button { find(backwards: true) } label: { Image(systemName: "chevron.up") }.buttonStyle(.plain)
            Button { find(backwards: false) } label: { Image(systemName: "chevron.down") }.buttonStyle(.plain)
            Button { model.findVisible = false } label: { Image(systemName: "xmark") }
                .buttonStyle(.plain).keyboardShortcut(.cancelAction)
        }
        .padding(8)
        .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 8))
        .padding(12)
        .onAppear { focused = true }
    }

    private func find(backwards: Bool) {
        guard !text.isEmpty else { return }
        let config = WKFindConfiguration()
        config.backwards = backwards
        config.wraps = true
        pane.webView.find(text, configuration: config) { missing = !$0.matchFound }
    }
}

/// 改的是网页阅读页同一份偏好（localStorage），设置页和所有文章都跟着变
private struct ReadPrefs: View {
    private struct Prefs: Decodable {
        var theme: String
        var font: String
        var width: String
        var size: Int?
        var themes: [[String]]
        var fonts: [[String]]          // [key, 名字, 分组]
        var customFont: String
        var widths: [[String]]
        var sizes: [Int]
        var lineGap: String
        var paraGap: String
        var lineGaps: [[String]]
        var paraGaps: [[String]]
    }

    let pane: WebPane
    @State private var prefs: Prefs?
    @State private var customDraft: String?
    @State private var customOpen = false

    var body: some View {
        Form {
            if let prefs {
                picker("配色", prefs.theme, prefs.themes, "theme")
                fontPicker(prefs)
                picker("栏宽", prefs.width, prefs.widths, "width")
                // size 来自网页 localStorage：可能越界，夹到 sizes 范围内；sizes 为空就不显示
                if !prefs.sizes.isEmpty {
                    Stepper("字号 \(prefs.sizes[min(max(prefs.size ?? 2, 0), prefs.sizes.count - 1)])",
                            onIncrement: { setSize(1) }, onDecrement: { setSize(-1) })
                }
                picker("行间距", prefs.lineGap, prefs.lineGaps, "lineGap")
                picker("段间距", prefs.paraGap, prefs.paraGaps, "paraGap")
            }
        }
        .frame(width: 280).padding(14)
        .onAppear(perform: reload)
    }

    private func picker(_ title: String, _ value: String, _ options: [[String]], _ key: String) -> some View {
        Picker(title, selection: Binding(get: { value }, set: { set("\(key): '\($0)'") })) {
            ForEach(options, id: \.self) { Text($0[1]).tag($0[0]) }
        }
    }

    /// 和网页设置页同一份字体表：按分组列出，只列本机装了的；当前选中的始终在列表里。
    /// 最后一项「已安装的其他字体」在下面填字体名。
    /// 字体名为空时，read-prefs.js 的 load() 会把 font:'custom' 退回宋体，所以空的时候只在这里
    /// 记「选了其他」（customOpen）显示输入框；填了有效的名字才一次写 font 和 customFont。
    private func fontPicker(_ prefs: Prefs) -> some View {
        let groups = prefs.fonts.reduce(into: [(String, [[String]])]()) { acc, f in
            if let i = acc.firstIndex(where: { $0.0 == f[2] }) { acc[i].1.append(f) } else { acc.append((f[2], [f])) }
        }
        let showCustom = customOpen || prefs.font == "custom"
        return Group {
            Picker("字体", selection: Binding(
                get: { showCustom ? "custom" : prefs.font },
                set: { key in
                    if key != "custom" { customOpen = false; customDraft = nil; set("font: '\(key)'") }
                    else if prefs.customFont.trimmingCharacters(in: .whitespaces).isEmpty { customOpen = true }
                    else { customOpen = true; set("font: 'custom'") }
                })) {
                ForEach(groups, id: \.0) { group in
                    Section(group.0) { ForEach(group.1, id: \.self) { Text($0[1]).tag($0[0]) } }
                }
                Section("其他") { Text("已安装的其他字体").tag("custom") }
            }
            if showCustom {
                TextField("字体名，逗号分开", text: Binding(get: { customDraft ?? prefs.customFont }, set: { customDraft = $0 }))
                    .onSubmit { setCustomFont() }
                    .help("填本机已安装的字体名，中英文逗号都行，按回车生效，例如 LXGW WenKai, Source Han Serif SC")
            }
        }
    }

    /// 回车：名字清理后为空就什么都不写；否则 font 和 customFont 一起写。
    private func setCustomFont() {
        guard let draft = customDraft,
              let json = (try? JSONSerialization.data(withJSONObject: [draft])).flatMap({ String(data: $0, encoding: .utf8) })
        else { return }
        set("font: (window.SparkRead.cleanFamilies(\(json)[0]) ? 'custom' : window.SparkRead.load().font), customFont: (window.SparkRead.cleanFamilies(\(json)[0]) ? \(json)[0] : window.SparkRead.load().customFont)")
        customDraft = nil
    }

    private func setSize(_ step: Int) {
        guard let prefs, !prefs.sizes.isEmpty else { return }
        let cur = min(max(prefs.size ?? 2, 0), prefs.sizes.count - 1)
        let at = min(max(cur + step, 0), prefs.sizes.count - 1)
        set("size: \(at)")
    }

    private func set(_ change: String) {
        let script = "(() => { const r = window.SparkRead; const p = { ...r.load(), \(change) }; r.save(p); r.apply(p); })()"
        pane.webView.evaluateJavaScript(script) { _, _ in reload() }
    }

    private func reload() {
        let script = """
            (() => { const r = window.SparkRead; const p = r.load();
              return JSON.stringify({ theme: p.theme, font: p.font, width: p.width, size: p.size, themes: r.THEMES.map(t => t.slice(0, 2)),
                customFont: p.customFont || '', fonts: r.FONTS.filter(f => f.key === p.font || !f.probe || f.probe.some(n => r.installed(n) !== false)).map(f => [f.key, f.label, f.group]), widths: r.WIDTHS.map(w => w.slice(0, 2)), sizes: r.SIZES,
                lineGap: p.lineGap, paraGap: p.paraGap, lineGaps: r.LINE_GAPS.map(g => g.slice(0, 2)), paraGaps: r.PARA_GAPS.map(g => g.slice(0, 2)) }); })()
            """
        pane.webView.evaluateJavaScript(script) { result, _ in
            if let text = result as? String {
                prefs = try? JSONDecoder().decode(Prefs.self, from: Data(text.utf8))
            }
        }
    }
}

private struct NavHistoryButtons: View {
    @ObservedObject var pane: WebPane
    let enabled: Bool

    var body: some View {
        ControlGroup {
            Button { pane.webView.goBack() } label: { Image(systemName: "chevron.left") }
                .disabled(!enabled || !pane.canGoBack)
                .help("后退（⌘[）")
            Button { pane.webView.goForward() } label: { Image(systemName: "chevron.right") }
                .disabled(!enabled || !pane.canGoForward)
                .help("前进（⌘]）")
        }
    }
}

private struct FailureView: View {
    let model: AppModel
    let message: String

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 10) {
                Image(systemName: "exclamationmark.triangle.fill")
                    .font(.title2)
                    .foregroundStyle(SparkTheme.statusWarn)
                Text("本机服务没有启动")
                    .font(.title2.weight(.semibold))
                    .foregroundStyle(SparkTheme.inkPrimary)
            }
            Text("列表与正文需要连接本机 Spark 服务（127.0.0.1:\(String(SparkServer.port))）。可以尝试重新启动，或查看日志排查原因。")
                .font(.callout)
                .foregroundStyle(SparkTheme.inkSecondary)
            if !message.isEmpty {
                ScrollView {
                    Text(message)
                        .font(.system(.caption, design: .monospaced))
                        .textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .padding(10)
                .frame(maxHeight: 220)
                .background(SparkTheme.bgList, in: RoundedRectangle(cornerRadius: 8))
            }
            HStack(spacing: 10) {
                Button("重新启动") { model.server.start() }
                    .buttonStyle(.borderedProminent)
                    .keyboardShortcut(.defaultAction)
                Button("查看日志") { NSWorkspace.shared.open(SparkServer.logURL) }
                    .buttonStyle(.bordered)
            }
        }
        .padding(40)
        .frame(maxWidth: 640, maxHeight: .infinity)
    }
}

private struct WebPaneDeck<Key: Hashable>: NSViewRepresentable {
    let panes: [(Key, WebPane)]
    let activeKey: Key?

    func makeNSView(context: Context) -> NSView {
        let container = NSView(frame: .zero)
        container.autoresizesSubviews = true
        sync(container)
        return container
    }

    func updateNSView(_ container: NSView, context: Context) {
        sync(container)
    }

    private func sync(_ container: NSView) {
        for (key, pane) in panes {
            let webView = pane.webView
            if webView.superview !== container {
                webView.removeFromSuperview()
                webView.frame = container.bounds
                webView.autoresizingMask = [.width, .height]
                container.addSubview(webView)
            }
            webView.isHidden = (key != activeKey)
        }
    }
}

struct WebHost: NSViewRepresentable {
    let pane: WebPane
    func makeNSView(context: Context) -> WKWebView { pane.webView }
    func updateNSView(_ view: WKWebView, context: Context) {}
}


/// 阅读区三栏的宽度：列表、正文的最小宽度和检视栏的宽度。检视栏只在放得下时显示
enum ReadingLayout {
    static let listMin: CGFloat = 260
    static let readerMin: CGFloat = 400
    static let inspectorWidth: CGFloat = 268

    /// 侧栏右边整块阅读区有多宽，能不能再放下检视栏（两条分隔线各算 1）
    static func inspectorFits(_ width: CGFloat) -> Bool {
        width >= listMin + readerMin + inspectorWidth + 2
    }
}


/// 智能体浮层：跟快速跳转一样盖在窗口上，里面是 /read/spark 的网页。
/// 关闭：右上角 ×、Esc、点外面。打开后光标直接在输入框里。
/// Esc 由网页处理（WebPane.addEscapeClose）：改名、菜单开着时网页自己先收那一层，不会连浮层一起关掉

private struct AgentOverlay: View {
    @ObservedObject var model: AppModel

    var body: some View {
        ZStack(alignment: .top) {
            Color.black.opacity(0.18)
                .ignoresSafeArea()
                .onTapGesture { model.agentVisible = false }
                .accessibilityHidden(true)
            WebHost(pane: model.agentPane)
                .frame(width: 640)
                .frame(maxHeight: 640)
                .frame(minHeight: 420)
                .background(SparkTheme.bgElevated, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).stroke(SparkTheme.borderStrong, lineWidth: 0.5))
                .shadow(color: .black.opacity(0.22), radius: 24, y: 10)
                .padding(.top, 48).padding(.bottom, 24)
                .accessibilityElement(children: .contain)
                .accessibilityLabel(model.agentName)
                .onKeyPress(.escape) { model.agentVisible = false; return .handled }
                .onAppear { model.focusAgent() }
        }
    }
}


/// 挂在阅读舞台上：文章「放进保险箱」时保险箱锁着，弹解锁框（取消就不放了）
private struct VaultUnlockSheetHost: View {
    @ObservedObject var vault: VaultModel

    var body: some View {
        Color.clear
            .sheet(isPresented: Binding(get: { vault.unlockSheetVisible }, set: { if !$0 { vault.cancelPendingPut() } })) {
                VaultGate(vault: vault, onCancel: { vault.cancelPendingPut() })
                    .frame(width: 440, height: 300)
            }
    }
}


/// 备注面板要写的是什么：一篇（path 是相对 Spark/ 的路径），或一个来源（rel）
struct RemarkTarget: Identifiable {
    let id = UUID()
    var path: String? = nil
    var rel: String? = nil
    let title: String
}

/// 备注面板：多行输入，「保存」「清除备注」「取消」。打开时先读当前备注，作为 base_note 一起交给服务；
/// 别处改过了（409）时输入的文字留在面板里，不丢
struct RemarkSheet: View {
    @ObservedObject var model: AppModel
    let target: RemarkTarget
    @Environment(\.dismiss) private var dismiss
    @State private var text = ""
    @State private var base = ""
    @State private var loaded = false
    @State private var busy = false
    @State private var problem: String?
    @State private var conflict: String?
    @FocusState private var focused: Bool

    private var noun: String { target.rel == nil ? "这篇" : "这个来源" }
    private var tooLong: Bool { RemarkLogic.isTooLong(text) }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(target.rel == nil ? "备注" : "来源备注").font(.headline)
            Text(target.title).font(.caption).foregroundStyle(.secondary).lineLimit(1)
            if !loaded && problem == nil {
                ProgressView().controlSize(.small).frame(maxWidth: .infinity, minHeight: 140)
            } else {
                TextEditor(text: $text)
                    .font(.body)
                    .focused($focused)
                    .frame(minWidth: 380, minHeight: 140)
                    .overlay(RoundedRectangle(cornerRadius: 6).stroke(SparkTheme.borderStrong, lineWidth: 0.5))
                    .disabled(!loaded || busy)
                    .accessibilityLabel("备注")
                    .accessibilityHint("写给\(noun)的备注，最多 \(RemarkLogic.maxLength) 字")
                HStack {
                    Text(RemarkLogic.counter(text)).font(.caption).monospacedDigit()
                        .foregroundStyle(tooLong ? Color.red : Color.secondary)
                    Spacer()
                }
            }
            if let conflict {
                Text(RemarkLogic.conflictText(cur: conflict)).font(.callout).foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityLabel(RemarkLogic.conflictText(cur: conflict))
                if !conflict.isEmpty {
                    Button("载入电脑上的备注") { text = conflict; self.conflict = nil }.controlSize(.small)
                }
            }
            if let problem {
                Text(problem).font(.callout).foregroundStyle(.red).fixedSize(horizontal: false, vertical: true)
            }
            HStack {
                Button("清除备注", role: .destructive) { submit("") }
                    .disabled(!loaded || busy || !RemarkLogic.canClear(base: base))
                Spacer()
                Button("取消", role: .cancel) { dismiss() }.keyboardShortcut(.cancelAction)
                Button("保存") { submit(text) }
                    .keyboardShortcut(.return, modifiers: .command)
                    .buttonStyle(.borderedProminent)
                    .disabled(!loaded || busy || !RemarkLogic.canSave(text: text, base: base))
            }
        }
        .padding(20)
        .frame(width: 440)
        .task { await load() }
    }

    private func load() async {
        let result: RemarkLogic.Loaded
        if let rel = target.rel { result = await model.sourceRemark(rel: rel) }
        else { result = await model.remark(path: target.path ?? "") }
        switch result {
        case .note(let note):
            base = note; text = note; loaded = true; focused = true
        case .failed(let message):
            problem = message
        }
    }

    private func submit(_ note: String) {
        busy = true; problem = nil
        Task {
            let out: RemarkLogic.Outcome
            if let rel = target.rel { out = await model.setSourceRemark(rel: rel, note: note, base: base) }
            else { out = await model.setRemark(path: target.path ?? "", note: note, base: base) }
            busy = false
            switch out {
            case .saved: dismiss()
            case .conflict(let cur): conflict = cur; base = cur
            case .failed(let message): problem = message
            }
        }
    }
}
