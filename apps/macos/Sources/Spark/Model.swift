import AppKit
import Foundation

struct ShowInfo: Codable, Identifiable, Hashable {
    let rel: String
    let name: String
    let kind: String
    let count: String
    let latest: Double
    var id: String { rel }
    /// 「41 期」「12 个议题」「30 篇」前面的数字
    var number: Int { Int(count.prefix { $0.isNumber }) ?? 0 }
}

enum ShowSort: String, CaseIterable, Identifiable {
    case latest, name, count, manual
    var id: String { rawValue }

    var title: String {
        switch self {
        case .latest: return "最近更新"
        case .name: return "名称"
        case .count: return "数量"
        case .manual: return "手动（拖动排序）"
        }
    }

    var shortTitle: String { self == .manual ? "手动" : title }

    func apply(_ shows: [ShowInfo], order: [String]) -> [ShowInfo] {
        switch self {
        case .latest: return shows.sorted { $0.latest > $1.latest }
        case .name: return shows.sorted { $0.name.localizedStandardCompare($1.name) == .orderedAscending }
        case .count: return shows.sorted { $0.number > $1.number }
        case .manual:
            // 新出现的节目还没排过，放在最前面
            let rank = Dictionary(zip(order, order.indices)) { first, _ in first }
            return shows.sorted { (rank[$0.rel] ?? -1, $1.latest) < (rank[$1.rel] ?? -1, $0.latest) }
        }
    }
}

struct ItemFile: Codable, Hashable {
    let label: String
    let url: String
}

struct Item: Codable, Identifiable, Hashable {
    let id: String
    let title: String
    let date: String
    let show: String
    let files: [ItemFile]
    var read: Bool
    var snippet: String?
    /// 剪藏才有：标签、发表日期（YYYY-MM-DD 或空）
    var tags: [String]?
    var published: String?
    /// 剪藏才有：发表、收录的时刻（ISO 8601 带时差，老文件没有）
    var publishedAt: String?
    var clippedAt: String?
    /// 剪藏缺摘要或者英文没译完
    var needs: Bool?
    /// 缺的是哪样："summary"、"translate"、"both"（服务 clip_capture.fill_parts）；「更多」菜单按它给补的那一项起名
    var fill: String?
    /// 能不能重写摘要（服务端 _clip_text_flags）：很短的文章、订阅源预告不写摘要，为 false；旧服务没有这个字段
    var resummarize: Bool?
    /// 文件里没有「## 摘要」（服务端 _clip_text_flags，clip_compose.lacks_summary）：菜单叫「写摘要」；旧服务没有这个字段，按有摘要算
    var lacksSummary: Bool?
    /// 文章里的视频（服务端 core/clip_video.state）：link 只存了链接（菜单给「下载视频」）、pending 手机上点了待下载、have 已下载；没有视频没有这个字段
    var video: String?
    /// 星标（能做笔记的都能加：一期节目记在小结上）、置顶（只有剪藏）：文件头 starred / pinned，跟手机同一份
    var starred: Bool?
    var pinned: Bool?
    /// 稍后再读（能加星标的都能加，记在同一份稿子上）：文件头 later: <加入的时刻>；laterAt 是那个时刻，写的是 true 时为空
    var later: Bool?
    var laterAt: String?
    /// 剪藏才有：占位剪藏（存了链接、正文还没抓到），阅读页上能补抓正文
    var stub: Bool?
    /// 信息订阅里旧写法的文章（没有文件头）：不能置顶、不能重写摘要
    var legacy: Bool?
    /// 信息订阅的文章才有：原文链接、是不是已经存进剪藏
    var origin: String?
    var saved: Bool?
    /// 属于某个折叠组：同一个 fold.id 的几篇在列表里收成一行（FoldLogic.group）
    var fold: FoldRef?
    /// 有备注才有（服务 /read/api/items，规格 docs/规格-备注与智能助手.md §4.1）；列表行显示小标记
    var note: Bool?
}

/// 剪藏列表的排法，跟手机（ClipSort）一样三种
enum ClipSort: String, CaseIterable, Identifiable {
    case clipped, published, name
    var id: String { rawValue }

    var title: String {
        switch self {
        case .clipped: return "收录时间"
        case .published: return "发布时间"
        case .name: return "名称"
        }
    }

    func apply(_ items: [Item]) -> [Item] {
        switch self {
        // 同手机 ClipShelf、电脑 core/clips.order_clipped / order_published：同一天里有时刻的按时刻排，
        // 只知道哪天的排在有时刻的后面；一样的再按收录时刻、路径
        case .clipped: return items.sorted { Self.clippedKey($0) > Self.clippedKey($1) }
        case .published: return items.sorted { Self.publishedKey($0) > Self.publishedKey($1) }
        case .name: return items.sorted { $0.title.lowercased().localizedStandardCompare($1.title.lowercased()) == .orderedAscending }
        }
    }
}

extension ClipSort {
    static func clippedKey(_ i: Item) -> String {
        DocTime.sortKey(at: i.clippedAt ?? "", day: i.date) + "|" + i.id
    }

    static func publishedKey(_ i: Item) -> String {
        let pub = (i.published ?? "").isEmpty && (i.publishedAt ?? "").isEmpty
            ? DocTime.sortKey(at: i.clippedAt ?? "", day: i.date)
            : DocTime.sortKey(at: i.publishedAt ?? "", day: i.published ?? "")
        return pub + "|" + clippedKey(i)
    }
}

enum ToolGroup: String, CaseIterable, Identifiable {
    case capture
    case think
    case system

    var id: String { rawValue }

    var title: String {
        switch self {
        case .capture: return "采集与处理"
        case .think: return "思考与整理"
        case .system: return "系统"
        }
    }

    var tools: [Tool] {
        Tool.allCases.filter { $0.group == self }
    }
}

enum ReadingNotesTab: String, CaseIterable, Identifiable {
    case readingNotes
    case jottings

    var id: String { rawValue }

    var title: String {
        switch self {
        case .readingNotes: return "读书笔记"
        case .jottings: return "随手记"
        }
    }

    var path: String {
        switch self {
        case .readingNotes: return "read/notes"
        case .jottings: return "read/jottings"
        }
    }
}

enum Tool: String, CaseIterable, Identifiable {
    case summit, podcast, track, transcribe, notes, review, readingNotes, cleanup, settings
    var id: String { rawValue }

    var group: ToolGroup {
        switch self {
        case .summit, .podcast, .track, .transcribe: return .capture
        case .notes, .review, .readingNotes: return .think
        case .cleanup, .settings: return .system
        }
    }

    var isNative: Bool { self == .transcribe }

    var title: String {
        switch self {
        case .summit: return "会议整理"
        case .podcast: return "播客订阅"
        case .track: return "信息订阅"
        case .transcribe: return "转写队列"
        case .notes: return "洞察分析"
        case .review: return "定期复盘"
        case .readingNotes: return "批注随记"
        case .cleanup: return "数据清理"
        case .settings: return "系统设置"
        }
    }

    var symbol: String {
        switch self {
        case .transcribe: return "waveform"
        case .podcast: return "mic"
        case .track: return "dot.radiowaves.up.forward"
        case .summit: return "calendar"
        case .notes: return "doc.text.magnifyingglass"
        case .review: return "arrow.counterclockwise"
        case .readingNotes: return "highlighter"
        case .cleanup: return "trash"
        case .settings: return "gearshape"
        }
    }

    var path: String {
        switch self {
        case .transcribe: return ""
        case .podcast: return "summit/?mode=series"
        case .track: return "summit/?mode=track"
        case .summit: return "summit/?mode=summit"
        case .notes: return "insight/"
        case .review: return "review/"
        case .readingNotes: return "read/notes"
        case .cleanup: return "cleanup"
        case .settings: return "settings"
        }
    }
}

/// 侧边栏选中的位置。存成字符串，下次打开回到这里
enum Place: Hashable {
    case latest, starred, later, clips, papers, reports
    /// 保险箱：整页自己的界面（VaultView），不走列表接口
    case vault
    /// Spark Cloud：侧栏「云端」一节里的一栏（tab 是 CloudKinds 的取值，比如 "kind:papers"）。
    /// 整页自己的界面（CloudView），不走列表接口，不进「最新」和搜索
    case cloud(tab: String)
    case directory(SourceKind)
    case show(String)
    case tool(Tool)

    var key: String {
        switch self {
        case .latest: return "latest"
        case .starred: return "starred"
        case .later: return "later"
        case .clips: return "clips"
        case .papers: return "papers"
        case .reports: return "reports"
        case .vault: return "vault"
        case .cloud(let tab): return "cloud:" + tab
        case .directory(let kind): return "dir:" + kind.rawValue
        case .show(let rel): return "show:" + rel
        case .tool(let tool): return "tool:" + tool.rawValue
        }
    }

    init(key: String) {
        if key.hasPrefix("show:") {
            self = .show(String(key.dropFirst(5)))
        } else if key.hasPrefix("dir:"), let kind = SourceKind(rawValue: String(key.dropFirst(4))) {
            self = .directory(kind)
        } else if key == "cloud" || key.hasPrefix("cloud:") {
            // 旧的 "cloud"（单入口时存的）回到默认栏（论文）
            let tab = String(key.dropFirst(6))
            self = .cloud(tab: tab.isEmpty ? CloudKinds.defaultTab : tab)
        } else if key.hasPrefix("tool:") {
            let raw = String(key.dropFirst(5))
            if raw == "jottings" {
                self = .tool(.readingNotes)
            } else if let tool = Tool(rawValue: raw) {
                self = .tool(tool)
            } else {
                self = .latest
            }
        } else {
            self = key == "clips" ? .clips : key == "papers" ? .papers : key == "reports" ? .reports : key == "starred" ? .starred
                : key == "later" ? .later : key == "vault" ? .vault : .latest
        }
    }

    static func forShelf(_ item: ShelfItem) -> Place {
        switch item {
        case .series: return .directory(.series)
        case .track: return .directory(.track)
        case .summit: return .directory(.summit)
        case .clips: return .clips
        case .papers: return .papers
        case .reports: return .reports
        }
    }

    var query: String {
        if case .show(let rel) = self { return rel }
        return key
    }

    var isDirectory: Bool {
        if case .directory = self { return true }
        return false
    }

    /// 整页自己的界面（播客、信息、会议的目录页，保险箱）：不显示三栏列表和阅读页，也不取列表
    var isWideStage: Bool { isDirectory || self == .vault || isCloud }

    /// 「云端」一节里的某一栏
    var isCloud: Bool {
        if case .cloud = self { return true }
        return false
    }

    /// 剪藏式的列表（剪藏、论文）：按标签筛、按选的方式排，条目一个样子
    var isClipList: Bool { self == .clips || self == .papers }

    /// 阅读页路径是不是一篇剪藏式文档（剪藏/…、论文/…；同手机 PathRules.isClip）
    static func isClipID(_ id: String) -> Bool { MacPathRules.isClip(id) }

    /// 阅读页路径是不是一篇文章：剪藏式文档，或信息订阅里直接放着的一篇（信息/<订阅>/x.md，老名字 信息跟进/）。
    /// 列表条目、右键菜单、工具栏「更多」都按它认：信息文章和剪藏是同一种东西。规则在 MacPathRules
    static func isArticleID(_ id: String) -> Bool { MacPathRules.isArticle(id) }

    /// 文章的叫法：论文、剪藏、文章（信息订阅里的），复盘等其他返回「复盘」
    static func articleKind(_ id: String) -> String { MacPathRules.articleKind(id) }

    /// 信息订阅文件夹（信息/<订阅>，老名字 信息跟进/<订阅>）：里面有文章的话，列表和剪藏一样
    var isFeedFolder: Bool {
        if case .show(let rel) = self { return MacPathRules.isFeedFolder(rel) }
        return false
    }
}

@MainActor
final class AppModel: ObservableObject {
    static let shared = AppModel()

    let server = SparkServer()
    let reader = WebPane()
    /// 保险箱（侧栏「保险箱」、文章「更多」里的「放进保险箱」）
    let vault = VaultModel()
    /// Spark Cloud 界面的状态（建的时候不碰云端会话，进了「云端」才建）
    let cloud = CloudModel()
    private var toolPanes: [Tool: WebPane] = [:]
    private var jottingsPane: WebPane?
    /// 本次运行中打开过的网页工具（在 ZStack 里保活，切走时不销毁、不重新载入）
    @Published var openedTools: [Tool] = []
    @Published var jottingsOpened = false
    @Published var readingNotesTab: ReadingNotesTab = .readingNotes {
        didSet {
            if readingNotesTab == .jottings {
                _ = ensureJottingsPane()
            }
            if readingNotesTab != oldValue {
                reloadActiveNotesPane()
            }
        }
    }

    @Published var state = SparkServer.State.starting
    @Published var activity = SparkServer.Activity()
    @Published var shows: [ShowInfo] = []
    @Published var items: [Item] = []
    @Published var homeURL = ""
    @Published var loadingItems = false
    @Published var search = ""
    @Published var findVisible = false
    /// 补摘要和翻译：正在做时显示进度，做完显示结果
    @Published var fillStatus: String?
    @Published var filling = false
    @Published var quickCaptureVisible = false
    @Published var clipComposer = ClipComposer()
    @Published var paperComposer = PaperComposer()
    // 第 4 批：检视栏
    /// 右侧检视栏开着没有，重启后保持（设计文档 6.2 reader.inspectorOpen）
    @Published var inspectorOpen: Bool = UserDefaults.standard.object(forKey: "reader.inspectorOpen") as? Bool ?? true {
        didSet { UserDefaults.standard.set(inspectorOpen, forKey: "reader.inspectorOpen") }
    }
    @Published var inspectorTab: InspectorTab = .toc
    /// 当前窗口放不放得下检视栏（阅读区量出来的）；放不下时检视栏先不显示，开关记录不变
    @Published var inspectorFits = true
    /// 侧栏「稍后再读」后面的条数（/read/api/later 的 count）
    @Published var laterCount = 0
    /// 侧栏「转写队列」后面的条数（/api/v1/transcribe-queue 的 count）
    @Published var transcribeQueueCount = 0

    // MARK: 第 3 批：目录页与 ⌘K

    /// /api/v1/sources：目录页、⌘K、侧栏封面用
    @Published var sources: [SourceInfo] = []
    /// 每个目录页自己的搜索、排序、筛选（本次运行内保持，返回时不丢）
    @Published var directoryQueries: [SourceKind: DirectoryQuery] = [:]
    /// 本次运行里打开过的目录页：切走时不销毁，滚动位置不变
    @Published var openedDirectories: [SourceKind] = []
    /// 从哪个目录页点进当前来源的：列表顶上显示「← 返回…」
    @Published var directoryReturn: SourceKind?
    private var pendingDirectoryReturn: SourceKind?
    @Published var paletteVisible = false

    // MARK: 智能体与折叠

    /// 工具栏按钮上的智能体名字（/read/api/agent），默认 Spark
    @Published var agentName = AgentLogic.defaultName
    /// 收起时把键盘焦点交回工具栏的智能体按钮（设计文档 3.2）
    @Published var agentVisible = false {
        didSet { if oldValue && !agentVisible { returnFocusToAgentButton() } }
    }
    private var agentPaneStore: WebPane?
    /// 浮层所在的窗口：收起后网页已经不在窗口里，要靠这个找回工具栏
    private weak var agentWindow: NSWindow?
    /// 阅读栏里正打开的折叠页（rule id）；选中的是折叠行时有值
    @Published var pickedFold: String?
    /// 在阅读栏打开文章时附带的查询串（?fold=<id>），让阅读页顶上有「回到〈组名〉」
    private var readerSuffix = ""

    /// 书架 6 项自定义顺序（持久化至 sidebar.shelfOrder）
    @Published var shelfOrder: [ShelfItem] {
        didSet {
            UserDefaults.standard.set(SidebarLogic.encodeShelfOrder(shelfOrder), forKey: "sidebar.shelfOrder")
        }
    }
    /// 固定来源的 rel 顺序（持久化至 sidebar.fixedOrder）
    @Published var fixedOrder: [String] {
        didSet {
            UserDefaults.standard.set(SidebarLogic.encodeStringList(fixedOrder), forKey: "sidebar.fixedOrder")
        }
    }
    /// 来源打开时刻记录（仅留近 30 天，驱动「常看（自动）」）
    @Published var sourceStats: [String: [Double]] {
        didSet {
            UserDefaults.standard.set(SidebarLogic.encodeSourceStats(sourceStats), forKey: "sidebar.sourceStats")
        }
    }

    /// 统一 ⌘N 收录弹窗（合并原剪藏与论文弹窗）
    func openQuickCapture() {
        if !clipComposer.savedPath.isEmpty { clipComposer = ClipComposer() }
        if !paperComposer.savedPath.isEmpty || !paperComposer.error.isEmpty { paperComposer = PaperComposer() }
        quickCaptureVisible = true
    }

    func addClip() { openQuickCapture() }
    func addPaper() { openQuickCapture() }

    /// 顶层双模式（阅读 | 工作台），各自记住独立位置，切换时不销毁另一边
    @Published var mode: AppMode {
        didSet {
            UserDefaults.standard.set(mode.rawValue, forKey: "ui.mode")
            if mode == .workbench {
                ensureWorkbenchLoaded()
            }
        }
    }

    @Published var readPlace: Place {
        didSet {
            if case .tool = readPlace {
                readPlace = oldValue
                return
            }
            UserDefaults.standard.set(readPlace.key, forKey: "ui.readPlace")
            switch readPlace {
            case .show:
                directoryReturn = pendingDirectoryReturn
            case .directory(let kind):
                directoryReturn = nil
                if !openedDirectories.contains(kind) { openedDirectories.append(kind) }
            default:
                directoryReturn = nil
            }
            pendingDirectoryReturn = nil
            if readPlace != oldValue {
                if case .show(let rel) = readPlace { recordSourceOpen(rel) }
                readPlaceChanged()
            }
        }
    }

    @Published var workbenchTool: Tool {
        didSet {
            UserDefaults.standard.set(workbenchTool.rawValue, forKey: "ui.workbenchTool")
            if workbenchTool != oldValue {
                ensureWorkbenchLoaded()
                // 读书笔记与随手记每次主动切入时重新读一遍，保证刚划的线和手机同步的随手记立刻可见
                if workbenchTool == .readingNotes { reloadActiveNotesPane() }
            }
        }
    }

    /// 兼容现有读取与跳转：阅读模式返回 readPlace，工作台模式返回 .tool(workbenchTool)
    var place: Place {
        get { mode == .read ? readPlace : .tool(workbenchTool) }
        set {
            if case .tool(let tool) = newValue {
                mode = .workbench
                workbenchTool = tool
            } else {
                mode = .read
                readPlace = newValue
            }
        }
    }

    @Published var picked: Item.ID? {
        didSet {
            UserDefaults.standard.set(picked, forKey: "picked")
            if picked != oldValue { pickChanged() }
        }
    }
    @Published var fileIndex = 0 {
        didSet { if fileIndex != oldValue { openPicked() } }
    }

    private var listTask: Task<Void, Never>?
    private var searchTask: Task<Void, Never>?
    private var keepAwake: NSObjectProtocol?
    private var wasBusy = false
    private var needsFirstPage = true

    init() {
        let defaults = UserDefaults.standard
        let legacyPlaceKey = defaults.string(forKey: "place") ?? "latest"
        let legacyPlace = Place(key: legacyPlaceKey)

        // 恢复双模式与各自位置（首次升级时兼容旧 place 键）
        if let savedMode = defaults.string(forKey: "ui.mode").flatMap(AppMode.init(rawValue:)) {
            mode = savedMode
        } else if case .tool = legacyPlace {
            mode = .workbench
        } else {
            mode = .read
        }

        if let savedRead = defaults.string(forKey: "ui.readPlace") {
            let parsed = CloudLogic.restore(Place(key: savedRead), fixtureOn: Fixture.isOn)
            if case .tool = parsed { readPlace = .latest } else { readPlace = parsed }
        } else if case .tool = legacyPlace {
            readPlace = .latest
        } else {
            readPlace = legacyPlace
        }

        if let savedTool = defaults.string(forKey: "ui.workbenchTool") {
            if savedTool == "jottings" {
                workbenchTool = .readingNotes
                readingNotesTab = .jottings
            } else {
                workbenchTool = Tool(rawValue: savedTool) ?? .transcribe
            }
        } else if case .tool(let t) = legacyPlace {
            workbenchTool = t
            if legacyPlaceKey == "tool:jottings" { readingNotesTab = .jottings }
        } else {
            workbenchTool = .transcribe
        }

        shelfOrder = SidebarLogic.decodeShelfOrder(defaults.string(forKey: "sidebar.shelfOrder"))
        // 新版「固定」区从空开始，不读取旧版 order.series / order.track / order.summit
        fixedOrder = SidebarLogic.decodeStringList(defaults.string(forKey: "sidebar.fixedOrder"))
        sourceStats = SidebarLogic.decodeSourceStats(defaults.string(forKey: "sidebar.sourceStats"))
        picked = defaults.string(forKey: "picked")

        if let library: Library = readCache("shows") { shows = library.shows }
        if let list: SourceList = readCache("sources") { sources = list.sources }
        if case .directory(let kind) = readPlace { openedDirectories = [kind] }
        showCachedList()
        reader.openLink = { [weak self] path in
            guard let self else { return false }
            // 「回到〈组名〉」：阅读栏里换成折叠页，列表上选中那一行
            if let id = FoldLogic.foldID(inLink: path) { self.openFold(id); return true }
            return ["/read/notes", "/read/jottings"].contains(path) && self.follow(path)
        }
        server.onChange = { [weak self] in
            Task { @MainActor in self?.serverChanged() }
        }
        vault.onPut = { [weak self] path in self?.leftList(path) }
    }

    /// 一篇从列表里拿走了（放进了保险箱）：选中挪到下一篇，是最后一篇就回到上一篇，再重取列表
    func leftList(_ id: String) {
        let visible = items
        if let at = visible.firstIndex(where: { $0.id == id }) {
            let rest = visible.filter { $0.id != id }
            picked = rest.isEmpty ? nil : rest[min(at, rest.count - 1)].id
        }
        if picked == nil { openHome() }
        loadList()
    }

    var pickedItem: Item? { items.first { $0.id == picked } }
    var placeTitle: String {
        switch place {
        case .latest: return "最新"
        case .starred: return "星标"
        case .later: return "稍后再读"
        case .clips: return "剪藏"
        case .papers: return "论文"
        case .reports: return "洞察分析"
        case .vault: return "保险箱"
        case .cloud(let tab): return "云端 · " + CloudLogic.tabTitle(cloud.shownTab(tab))
        case .directory(let kind): return kind.title
        case .show(let rel): return (rel as NSString).lastPathComponent
        case .tool(let tool): return tool.title
        }
    }
    var currentPane: WebPane {
        if mode == .workbench {
            if workbenchTool == .readingNotes, readingNotesTab == .jottings {
                return ensureJottingsPane()
            }
            if !workbenchTool.isNative {
                return pane(workbenchTool)
            }
        }
        return reader
    }

    /// 只读当前已加载的面板，绝不新建面板、不触发加载、不修改 @Published（供视图 body 与标题栏使用）
    var currentPaneIfLoaded: WebPane {
        if mode == .workbench {
            if workbenchTool == .readingNotes, readingNotesTab == .jottings {
                return existingJottingsPane() ?? reader
            }
            if !workbenchTool.isNative {
                return existingPane(workbenchTool) ?? reader
            }
        }
        return reader
    }

    var hasActiveWebPane: Bool {
        guard state == .running else { return false }
        if mode == .read { return !readPlace.isWideStage }
        if workbenchTool.isNative { return false }
        if workbenchTool == .readingNotes, readingNotesTab == .jottings {
            return existingJottingsPane() != nil
        }
        return existingPane(workbenchTool) != nil
    }

    func start() {
        server.start()
    }

    func pane(_ tool: Tool) -> WebPane {
        if let pane = toolPanes[tool] { return pane }
        let pane = WebPane()
        if !tool.path.isEmpty, let url = URL(string: tool.path, relativeTo: SparkServer.baseURL) {
            pane.load(url)
        }
        // 读书笔记、随手记里点到剪藏、别的工具页：换到对应的位置打开（见 follow）
        if tool == .readingNotes { pane.openLink = { [weak self] in self?.follow($0) ?? false } }
        toolPanes[tool] = pane
        if !openedTools.contains(tool) { openedTools.append(tool) }
        return pane
    }

    func ensureJottingsPane() -> WebPane {
        if let existing = jottingsPane { return existing }
        let pane = WebPane()
        if let url = URL(string: ReadingNotesTab.jottings.path, relativeTo: SparkServer.baseURL) {
            pane.load(url)
        }
        pane.openLink = { [weak self] in self?.follow($0) ?? false }
        jottingsPane = pane
        jottingsOpened = true
        return pane
    }

    func existingPane(_ tool: Tool) -> WebPane? {
        toolPanes[tool]
    }

    func existingJottingsPane() -> WebPane? {
        jottingsPane
    }

    func ensureWorkbenchLoaded() {
        guard state == .running, !workbenchTool.isNative else { return }
        if workbenchTool == .readingNotes && readingNotesTab == .jottings {
            _ = ensureJottingsPane()
        } else {
            _ = pane(workbenchTool)
        }
    }

    private func reloadActiveNotesPane() {
        guard state == .running else { return }
        if readingNotesTab == .jottings {
            ensureJottingsPane().webView.reload()
        } else {
            pane(.readingNotes).webView.reload()
        }
    }

    // MARK: - 侧栏书架 / 固定 / 常看

    func moveShelf(from source: IndexSet, to destination: Int) {
        shelfOrder.move(fromOffsets: source, toOffset: destination)
    }

    func moveFixed(from source: IndexSet, to destination: Int) {
        var visible = fixedShows.map(\.rel)
        visible.move(fromOffsets: source, toOffset: destination)
        let hidden = fixedOrder.filter { !visible.contains($0) }
        fixedOrder = visible + hidden
    }

    func isFixed(_ rel: String) -> Bool {
        fixedOrder.contains(rel)
    }

    func pinSource(_ rel: String) {
        guard !rel.isEmpty, !fixedOrder.contains(rel) else { return }
        fixedOrder.append(rel)
    }

    func unpinSource(_ rel: String) {
        fixedOrder.removeAll { $0 == rel }
    }

    func recordSourceOpen(_ rel: String, now: Double = Date().timeIntervalSince1970) {
        sourceStats = SidebarLogic.recordOpen(rel: rel, stats: sourceStats, now: now)
    }

    var fixedShows: [ShowInfo] {
        let byRel = Dictionary(uniqueKeysWithValues: shows.map { ($0.rel, $0) })
        return fixedOrder.compactMap { byRel[$0] }
    }

    var frequentShows: [ShowInfo] {
        let byRel = Dictionary(uniqueKeysWithValues: shows.map { ($0.rel, $0) })
        let rels = SidebarLogic.frequentSources(
            stats: sourceStats,
            fixedRels: Set(fixedOrder),
            availableRels: Set(byRel.keys),
            now: Date().timeIntervalSince1970
        )
        return rels.compactMap { byRel[$0] }
    }

    func shows(for kind: SourceKind) -> [ShowInfo] {
        shows.filter { kind.matches(kind: $0.kind) }
    }

    /// 读书笔记页点标题 → 剪藏列表里打开那篇；剪藏读后感卡下面的「读书笔记」→ 换到读书笔记
    func follow(_ path: String) -> Bool {
        // 传进来的可能带查询串、# 片段（WebPane 一起交过来）：认剪藏、取文件名之前先去掉，免得当成文件名的一部分
        let bare = String(path.prefix { $0 != "?" && $0 != "#" })
        if bare.hasPrefix("/read/f/"), Place.isArticleID(String(bare.dropFirst("/read/f/".count))) {
            // 查询串（?fold=<id>）要带到阅读页，不然页面顶上没有「回到〈组名〉」
            openClip("Spark/" + bare.dropFirst("/read/f/".count), query: FoldLogic.query(ofLink: path))
            return true
        }
        if let id = FoldLogic.foldID(inLink: path) {
            openFold(id)
            return true
        }
        if path == "/read/notes" {
            mode = .workbench
            workbenchTool = .readingNotes
            readingNotesTab = .readingNotes
            reloadActiveNotesPane()
            return true
        }
        if path == "/read/jottings" {
            mode = .workbench
            workbenchTool = .readingNotes
            readingNotesTab = .jottings
            reloadActiveNotesPane()
            return true
        }
        return false
    }

    func refresh() {
        guard state == .running else { return }
        Task {
            if let library: Library = await fetch("read/api/library") {
                shows = library.shows
                writeCache("shows", library)
            }
        }
        refreshSources()
        refreshAgentName()
        refreshLaterCount()
        refreshTranscribeCount()
        if mode == .workbench { ensureWorkbenchLoaded() }
        loadList()
    }

    func refreshSources() {
        Task {
            if let list: SourceList = await fetch("api/v1/sources") {
                sources = list.sources
                writeCache("sources", list)
            }
        }
    }

    /// 本机服务上的来源封面（第 3a 批）。App 不直接连外网
    static func coverURL(_ rel: String, iconV: Int64? = nil) -> URL? {
        URL(string: CoverKey.path(rel: rel, iconV: iconV), relativeTo: SparkServer.baseURL)
    }

    func source(_ rel: String) -> SourceInfo? { sources.first { $0.rel == rel } }

    func directoryQuery(_ kind: SourceKind) -> DirectoryQuery { directoryQueries[kind] ?? DirectoryQuery() }

    func setDirectoryQuery(_ kind: SourceKind, _ query: DirectoryQuery) { directoryQueries[kind] = query }

    /// 目录页点卡片：进入这个来源，列表顶上能「← 返回」
    func openFromDirectory(_ rel: String, kind: SourceKind) {
        mode = .read
        pendingDirectoryReturn = kind
        readPlace = .show(rel)
    }

    func backToDirectory() {
        guard let kind = directoryReturn else { return }
        readPlace = .directory(kind)
    }

    // MARK: 折叠行

    /// 点列表里的折叠行：阅读栏打开 /read/fold/<rule_id>，列表上选中这一行
    func openFold(_ id: String) {
        mode = .read
        if readPlace.isWideStage {
            readPlace = .latest
            needsFirstPage = false   // 换位置会自动打开第一篇，这里要显示折叠页
        }
        pickedFold = id
        picked = nil
        reader.load(URL(string: FoldLogic.foldPath(id), relativeTo: SparkServer.baseURL)!)
    }

    // MARK: 智能体

    var agentPane: WebPane {
        if let pane = agentPaneStore { return pane }
        let pane = WebPane()
        pane.addScriptHandler(name: "sparkAgent") { [weak self] body in
            Task { @MainActor in self?.agentMessage(body) }
        }
        pane.addEscapeClose { [weak self] in Task { @MainActor in self?.agentVisible = false } }
        if let url = URL(string: "read/spark", relativeTo: SparkServer.baseURL) { pane.load(url) }
        agentPaneStore = pane
        return pane
    }

    func toggleAgent() {
        if agentVisible { agentVisible = false } else { openAgent() }
    }

    /// 打开浮层：每次都叫页面 SparkAgent.refresh()，页面里的内容跟最新状态对上
    func openAgent() {
        let pane = agentPane
        agentVisible = true
        pane.webView.evaluateJavaScript("window.SparkAgent && SparkAgent.refresh && SparkAgent.refresh()")
    }

    /// 浮层出现后：网页成为第一响应者，光标放进输入框（改名进行中时不动）
    func focusAgent() {
        let pane = agentPane
        DispatchQueue.main.async { [weak self] in
            self?.agentWindow = pane.webView.window
            pane.webView.window?.makeFirstResponder(pane.webView)
            pane.webView.evaluateJavaScript("window.SparkAgent && SparkAgent.focus && SparkAgent.focus()")
        }
    }

    /// 工具栏里标题是智能体名字的那一项（SwiftUI 的 Label 标题就是 NSToolbarItem.label）成为第一响应者。
    /// 系统设置里「键盘导航」打开时，按钮上会出现焦点环；没打开时按钮不接焦点，这一步不起作用，⌘J 照常能用
    private func returnFocusToAgentButton() {
        let name = agentName
        DispatchQueue.main.async { [weak self] in
            guard let window = self?.agentWindow ?? NSApp.keyWindow,
                  let view = window.toolbar?.items.first(where: { $0.label == name })?.view else { return }
            window.makeFirstResponder(view)
        }
    }

    func refreshAgentName() {
        Task {
            if let agent: AgentInfo = await fetch("read/api/agent") { agentName = AgentLogic.displayName(agent.name) }
        }
    }

    /// 页面（sparkAgent 消息）发来的消息：名字、规则、标签、打开、关闭、打开系统设置
    private func agentMessage(_ body: Any) {
        switch AgentLogic.parse(body) {
        case .name(let name): agentName = name
        case .rules: loadList()          // 折叠规则变了：重取列表，折叠行跟着变
        case .sources:                   // 图标、显示名、备注、文件头、文字变了：来源（目录页、侧栏、命令面板）和列表重取
            refreshSources()
            loadList()
        case .tags: break                // 标签显示：Mac 端没有单独的标签栏，忽略
        case .open(let path):
            agentVisible = false
            openInReader(path)
        case .close: agentVisible = false
        case .settings:
            agentVisible = false
            openSettings("h-ai")
        case nil: break
        }
    }

    /// 在阅读栏打开一个 /read/… 地址（智能体页面里点的链接）
    func openInReader(_ path: String) {
        if follow(path) { return }
        mode = .read
        if readPlace.isWideStage {
            readPlace = .latest
            needsFirstPage = false
        }
        pickedFold = nil
        if let url = URL(string: String(path.dropFirst()), relativeTo: SparkServer.baseURL) { reader.load(url) }
    }

    // MARK: ⌘K

    func togglePalette() {
        paletteVisible.toggle()
    }

    /// ⌘K 里选中一项
    func go(to target: PaletteTarget, searchQuery: String = "", hit: Item? = nil) {
        paletteVisible = false
        switch target {
        case .source(let rel):
            place = .show(rel)
        case .place(let key):
            place = Place(key: key)
        case .tool(let raw):
            if let tool = Tool(rawValue: raw) { place = .tool(tool) }
        case .article:
            guard let hit else { return }
            // 文章：在列表里显示这次的搜索结果，选中这一篇（同列表上方的「搜索全部笔记」）
            mode = .read
            if readPlace.isWideStage { readPlace = .latest }
            search = searchQuery
            if !items.contains(where: { $0.id == hit.id }) { items.insert(hit, at: 0) }
            homeURL = ""
            picked = hit.id
        }
    }

    /// ⌘K 里搜文章：用阅读页现有的全文搜索
    func searchArticles(_ query: String) async -> [Item] {
        let q = query.trimmingCharacters(in: .whitespaces)
        guard !q.isEmpty else { return [] }
        let path = QueryText.path("read/api/search", [("q", q)])
        let found: ItemList? = await fetch(path)
        return found?.items ?? []
    }

    func refreshLaterCount() {
        Task {
            if let later: LaterCount = await fetch("read/api/later") { laterCount = later.count }
        }
    }

    func refreshTranscribeCount() {
        Task {
            if let queue: TranscribeQueueCount = await fetch("api/v1/transcribe-queue") {
                transcribeQueueCount = queue.count
            }
        }
    }

    func runSearch() {
        searchTask?.cancel()
        let q = search.trimmingCharacters(in: .whitespaces)
        if q.isEmpty {
            loadList()
            return
        }
        searchTask = Task {
            try? await Task.sleep(for: .milliseconds(220))
            guard !Task.isCancelled else { return }
            let path = QueryText.path("read/api/search", [("q", q)])
            if let found: ItemList = await fetch(path), !Task.isCancelled {
                items = found.items
                homeURL = ""
            }
        }
    }

    func openClip(_ path: String, query: String = "") {
        // 信息订阅里的文章：打开那个订阅的列表（信息/<订阅>），其余是剪藏、论文
        let target: Place
        switch MacPathRules.place(forArticle: path) {
        case .papers: target = .papers
        case .feed(let rel): target = .show(rel)
        case .clips: target = .clips
        }
        place = target
        search = ""
        listTask?.cancel()
        listTask = Task {
            guard let list: ItemList = await fetch("read/api/items?place=" + target.query), !Task.isCancelled else { return }
            items = list.items
            homeURL = list.home ?? ""
            needsFirstPage = false
            loadingItems = false
            readerSuffix = query
            defer { readerSuffix = "" }
            pickedFold = nil
            picked = String(path.dropFirst("Spark/".count))
            openPicked()
        }
    }

    /// 能改名称的：文章（剪藏、论文、信息订阅里的）和复盘（同手机 DocEdit.editable），按阅读页的路径认
    var canRetitle: Bool {
        guard let id = pickedItem?.id, currentPane === reader else { return false }
        return MacPathRules.editable(id)
    }

    /// 能写备注的：文章、单集、演讲（不含复盘、保险箱）。单集和演讲没有「更多」菜单，靠工具栏独立按钮
    var canRemark: Bool {
        guard let id = pickedItem?.id, currentPane === reader, !readPlace.isWideStage else { return false }
        return RemarkLogic.canRemark(path: id)
    }

    private func remarkRequest(_ path: String, query: [(String, String)]) -> URLRequest? {
        URL(string: QueryText.path(path, query), relativeTo: SparkServer.baseURL).map { URLRequest(url: $0) }
    }

    private func readRemark(_ path: String, query: [(String, String)]) async -> RemarkLogic.Loaded {
        guard let req = remarkRequest(path, query: query),
              let (data, response) = try? await SparkServer.session.data(for: req) else { return .failed(RemarkLogic.offlineMessage) }
        return RemarkLogic.loaded(status: (response as? HTTPURLResponse)?.statusCode ?? 0, data: data)
    }

    private func writeRemark(_ path: String, body: [String: String], note: String) async -> RemarkLogic.Outcome {
        var req = URLRequest(url: URL(string: path, relativeTo: SparkServer.baseURL)!)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        guard let (data, response) = try? await SparkServer.session.data(for: req) else { return .failed(RemarkLogic.offlineMessage) }
        return RemarkLogic.outcome(status: (response as? HTTPURLResponse)?.statusCode ?? 0, data: data, sent: note)
    }

    /// 读一篇的备注（path 是相对 Spark/ 的路径；单集的整理稿、文字记录读到同一条）
    func remark(path: String) async -> RemarkLogic.Loaded {
        await readRemark("read/api/remark", query: [("path", path)])
    }

    /// 写一篇的备注；note 为空是清除。base 是面板打开时读到的值（服务靠它判断别处有没有改过）
    func setRemark(path: String, note: String, base: String) async -> RemarkLogic.Outcome {
        let out = await writeRemark("read/api/remark", body: ["path": path, "note": note, "base_note": base], note: note)
        if case .saved = out { remarkSaved() }
        return out
    }

    func sourceRemark(rel: String) async -> RemarkLogic.Loaded {
        await readRemark("read/api/remark/source", query: [("rel", rel)])
    }

    func setSourceRemark(rel: String, note: String, base: String) async -> RemarkLogic.Outcome {
        let out = await writeRemark("read/api/remark/source", body: ["rel": rel, "note": note, "base_note": base], note: note)
        if case .saved = out { remarkSaved() }
        return out
    }

    /// 写好后：阅读页重新载入（折起的信息块里备注跟着变），列表和目录页的小标记刷新
    private func remarkSaved() {
        if currentPane === reader { reader.webView.reload() }
        loadList()
        refreshSources()
    }

    /// 改名称：只改文件头的 title 和第一行标题，文件名不动。返回出错的说明，成功返回 nil
    func retitle(_ title: String) async -> String? {
        guard let item = pickedItem else { return "没有选中文章" }
        // 页面打开时的修改时间：在别处（Obsidian）改过的话服务会拒绝，免得覆盖
        let mtime = (try? await reader.webView.evaluateJavaScript("document.querySelector('article.doc')?.dataset.mtime || ''")) as? String ?? ""
        var req = URLRequest(url: URL(string: "read/api/retitle", relativeTo: SparkServer.baseURL)!)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["path": item.id, "title": title, "mtime": mtime])
        guard let (data, response) = try? await SparkServer.session.data(for: req) else { return "连不上 Spark 服务" }
        if (response as? HTTPURLResponse)?.statusCode != 200 {
            let body = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
            return body?["error"] as? String ?? "改名称没成功"
        }
        reader.webView.reload()
        loadList()
        return nil
    }

    /// 删一篇剪藏或复盘：服务把笔记库里那份移进废纸篓（跟手机删了交给电脑一样）。返回出错的说明，成功返回 nil
    func delete(_ item: Item) async -> String? {
        var req = URLRequest(url: URL(string: "read/api/delete", relativeTo: SparkServer.baseURL)!)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["path": item.id])
        guard let (data, response) = try? await SparkServer.session.data(for: req) else { return "连不上 Spark 服务" }
        if (response as? HTTPURLResponse)?.statusCode != 200 {
            let body = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
            return body?["error"] as? String ?? "没删成"
        }
        // 列表里挪到下一篇；删的是最后一篇就回到上一篇
        let visible = items
        if let at = visible.firstIndex(where: { $0.id == item.id }) {
            let rest = visible.filter { $0.id != item.id }
            picked = rest.isEmpty ? nil : rest[min(at, rest.count - 1)].id
        }
        if picked == nil { openHome() }
        loadList()
        return nil
    }

    /// 加星标、置顶、稍后再读（或取消、移出）：写进文件头，手机上同步看到。返回出错的说明，成功返回 nil
    func flag(_ item: Item, _ key: String, _ on: Bool) async -> String? {
        var req = URLRequest(url: URL(string: "read/api/flag", relativeTo: SparkServer.baseURL)!)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["path": item.id, "key": key, "on": on])
        guard let (data, response) = try? await SparkServer.session.data(for: req) else { return "连不上 Spark 服务" }
        if (response as? HTTPURLResponse)?.statusCode != 200 {
            let body = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
            return body?["error"] as? String ?? "没改成"
        }
        if let i = items.firstIndex(where: { $0.id == item.id }) {
            switch key {
            case "starred": items[i].starred = on
            case "later": items[i].later = on
            default: items[i].pinned = on
            }
        }
        // 在「星标」里取消了、在「稍后再读」里移出了：从列表里拿掉
        if place == .starred, key == "starred", !on { items.removeAll { $0.id == item.id } }
        if place == .later, key == "later", !on { items.removeAll { $0.id == item.id } }
        if key == "later" { refreshLaterCount() }
        // 正开着这篇的话，页面上的修改时间变了，重新载入免得接着划线时被当成「在别处改过」
        if picked == item.id, currentPane === reader { reader.webView.reload() }
        return nil
    }

    /// 正在存进剪藏的原文链接；存完的结果（标题、说明、存下的路径）给界面弹提示
    @Published var clipSaving: Set<String> = []
    @Published var clipNotice: ClipNotice?
    struct ClipNotice: Identifiable {
        let id = UUID()
        let title: String
        let message: String
        var path = ""
    }

    /// 重新抓取没成：弹窗说原因；错误是「只抓到节选、变短、要订阅」这一类时给「登录这个网站…」（ArticleLogin.offersLogin）
    struct RefetchPrompt: Identifiable {
        let id = UUID()
        let item: Item
        let message: String
        let canLogin: Bool
    }
    /// 登录窗口要打开哪个网站（原文链接）、登录好了重新抓取哪一篇
    struct LoginSite: Identifiable {
        let id = UUID()
        let url: URL
        let item: Item
    }
    @Published var refetchPrompt: RefetchPrompt?
    @Published var loginSite: LoginSite?

    /// 重新抓取正文：Mac 上抓原文页（带上登录窗口里这个网站的 Cookie），交给电脑（/read/api/clips/refetch，force）换掉正文。
    /// 进度用补摘要那一套（filling、fillStatus）；没成时弹窗说服务给的原因，不显示状态码
    func refetchBody(_ item: Item) {
        guard !filling, item.legacy != true, let origin = item.origin, let url = URL(string: origin) else { return }
        filling = true
        fillStatus = "正在抓取页面"
        Task {
            defer { filling = false }
            let failure = await runRefetch(item, url: url)
            if let failure {
                fillStatus = nil
                refetchPrompt = RefetchPrompt(item: item, message: failure, canLogin: ArticleLogin.offersLogin(afterError: failure))
            }
            // 没成也刷新：断线时服务端可能已经换了正文
            if let id = picked, id == item.id { reader.webView.reload() }
            loadList()
        }
    }

    /// 返回 nil 是成了，不然是要给用户看的原因。Cookie 只放进这一次抓取的请求头，不记日志、不存盘
    private func runRefetch(_ item: Item, url: URL) async -> String? {
        // 按实际请求的地址（http 的换成 https，Clipper.fetch 里同一个规则）挑 Cookie：Secure 的才不会被滤掉
        let headers = ArticleLogin.headers(for: ClipLink.secure(url), cookies: await ArticleLogin.stored())
        let article: Clipper.Article
        do { article = try await Clipper.fetch(url, headers: headers) }
        catch is Clipper.PDFLink { return "这个链接是一份 PDF，不是网页文章" }
        catch { return error.localizedDescription }
        fillStatus = "正在更新正文"
        var req = URLRequest(url: URL(string: "read/api/clips/refetch", relativeTo: SparkServer.baseURL)!)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["path": item.id, "article": ArticleLogin.payload(article), "force": true] as [String: Any])
        guard var job = await post(req) else { return "连不上 Spark 服务" }
        if let error = job["error"] as? String, job["id"] == nil { return error }
        var misses = 0   // 连续查不到进度的次数：断一次不算，服务端的任务还在跑
        while job["done"] as? Bool != true, let id = job["id"] as? String {
            fillStatus = job["phase"] as? String
            try? await Task.sleep(for: .seconds(1))
            guard let next = await post(URLRequest(url: URL(string: "read/api/clips/" + id, relativeTo: SparkServer.baseURL)!)) else {
                misses += 1
                if misses >= 5 { return "和 Spark 服务断开了。正文可能已经更新，稍后打开这篇看看。" }
                continue
            }
            misses = 0
            job = next
        }
        if let error = job["error"] as? String, !error.isEmpty { return error }
        let warning = job["warning"] as? String ?? ""
        fillStatus = warning.isEmpty ? "正文已更新" : "正文已更新。" + warning
        if !warning.isEmpty { clipNotice = ClipNotice(title: "正文已更新", message: warning) }   // 没有警告不弹：阅读页刷新就是反馈
        return nil
    }

    /// 信息订阅里的一篇存进剪藏：按原文链接重新抓全文和图片，跟「添加剪藏」走同一套（同手机右滑「存进剪藏」）
    func saveToClips(_ item: Item) {
        guard let origin = item.origin, item.saved != true, !clipSaving.contains(origin) else { return }
        clipSaving.insert(origin)
        Task {
            defer { clipSaving.remove(origin) }
            let c = ClipComposer()
            c.url = origin
            await c.fetch()
            if c.article != nil { await c.save() }
            guard c.error.isEmpty, !c.savedPath.isEmpty else {
                clipNotice = ClipNotice(title: "没存进剪藏", message: c.error.isEmpty ? "没抓到这篇的正文" : c.error)
                return
            }
            for i in items.indices where items[i].origin == origin { items[i].saved = true }
            let note = c.warning.isEmpty ? "" : "\n" + c.warning
            clipNotice = ClipNotice(title: "存进剪藏了", message: "《\(c.title)》在「剪藏」里，摘要和翻译在后台写。" + note,
                                    path: c.savedPath)
        }
    }

    struct VideoConfirm: Identifiable {
        let id = UUID()
        let item: Item
        let size: Int
        let seconds: Int
        /// 「约 150 MB」「约 1.2 GB」
        var sizeText: String { VideoDownload.sizeText(size) }
    }
    @Published var videoConfirm: VideoConfirm?

    /// 下载文章里存了链接的视频（/read/api/clips/video，core/clip_video.py）。超过 100 MB 服务先回 needs_confirm：弹窗问，
    /// 点「下载」再带 confirm 来一次。进度用补摘要那一套（filling、fillStatus）
    func downloadVideo(_ item: Item, confirmed: Bool = false) {
        guard item.video == "link" || item.video == "pending" else { return }
        downloadVideo(path: item.id, confirmed: confirmed) { [weak self] size, seconds in
            self?.videoConfirm = VideoConfirm(item: item, size: size, seconds: seconds)
        }
    }

    /// 同一套下载，按文章路径：「待确认视频」列表用（已经确认过，confirmed 传 true）
    func downloadVideo(path: String, confirmed: Bool = false, onNeedsConfirm: ((Int, Int) -> Void)? = nil) {
        guard !filling else { return }
        filling = true
        fillStatus = "正在查视频大小"
        Task {
            defer { filling = false }
            var req = URLRequest(url: URL(string: "read/api/clips/video", relativeTo: SparkServer.baseURL)!)
            req.httpMethod = "POST"
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            var body: [String: Any] = ["path": path]
            if confirmed { body["confirm"] = true }
            req.httpBody = try? JSONSerialization.data(withJSONObject: body)
            guard var job = await post(req) else { fillStatus = "连不上 Spark 服务"; return }
            if job["needs_confirm"] as? Bool == true {
                fillStatus = nil
                onNeedsConfirm?(job["size"] as? Int ?? 0, job["seconds"] as? Int ?? 0)
                return
            }
            if let error = job["error"] as? String, job["id"] == nil { fillStatus = error; return }
            while job["done"] as? Bool != true, let id = job["id"] as? String {
                fillStatus = job["phase"] as? String
                try? await Task.sleep(for: .seconds(1))
                guard let next = await post(URLRequest(url: URL(string: "read/api/clips/" + id, relativeTo: SparkServer.baseURL)!)) else { break }
                job = next
            }
            fillStatus = (job["error"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? "视频已下载"
            if let id = picked, id == path { reader.webView.reload() }
            loadList()
            NotificationCenter.default.post(name: .pendingVideosChanged, object: nil)
        }
    }

    /// 已存的剪藏补摘要和翻译（core/clip_capture.py 的 start_fill）。paths 是阅读页的路径（剪藏/…）
    func fill(_ paths: [String], mode: String = "fill") {
        guard !filling, !paths.isEmpty else { return }
        filling = true
        fillStatus = "准备中"
        Task {
            defer { filling = false }
            var req = URLRequest(url: URL(string: "read/api/clips/fill", relativeTo: SparkServer.baseURL)!)
            req.httpMethod = "POST"
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.httpBody = try? JSONSerialization.data(withJSONObject: ["paths": paths, "mode": mode])
            guard var job = await post(req) else { fillStatus = "连不上 Spark 服务"; return }
            if let error = job["error"] as? String, job["id"] == nil { fillStatus = error; return }
            while job["done"] as? Bool != true, let id = job["id"] as? String {
                fillStatus = job["phase"] as? String
                try? await Task.sleep(for: .seconds(1))
                guard let next = await post(URLRequest(url: URL(string: "read/api/clips/" + id, relativeTo: SparkServer.baseURL)!)) else { break }
                job = next
            }
            let warning = job["warning"] as? String ?? ""
            fillStatus = (job["error"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? (warning.isEmpty ? "补好了" : "补好了。" + warning)
            if let id = picked, paths.contains(id) { reader.webView.reload() }
            loadList()
        }
    }

    private var lastPhoneAt: Double = 0
    @Published var phoneCheckError: String?

    /// 马上看一眼手机：读发件箱、存下手机上生成好的内容（一两秒，不拷笔记库）
    func checkPhone() {
        guard let id = activity.phone?.device_id, !id.isEmpty else { return }
        Task {
            var req = URLRequest(url: URL(string: "api/cable", relativeTo: SparkServer.baseURL)!)
            req.httpMethod = "POST"
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.httpBody = try? JSONSerialization.data(withJSONObject: ["device": id, "quick": true])
            guard let d = await post(req) else { phoneCheckError = "连不上 Spark 服务"; return }
            if let e = d["error"] as? String, !e.isEmpty { phoneCheckError = e }
        }
    }

    /// 暂停 GitHub 同步（停掉正在推的 git，推上去的批次留着）
    func stopSync() {
        Task {
            var req = URLRequest(url: URL(string: "api/sync/stop", relativeTo: SparkServer.baseURL)!)
            req.httpMethod = "POST"
            _ = await post(req)
        }
    }

    /// 打开设置里的某一节（sync：GitHub 同步，cable：数据线同步）
    func openSettings(_ anchor: String) {
        place = .tool(.settings)
        pane(.settings).load(URL(string: "settings#" + anchor, relativeTo: SparkServer.baseURL)!)
    }

    /// 本机笔记库里的一个文件，原样（Spark/ 下的相对路径，如 剪藏/x.md、剪藏/attachments/<名>.png）。
    /// .md 走 /read/f/<路径>?raw=1（只读）；取不到给 nil。「推荐到广场」用
    func localFile(_ rel: String) async -> Data? {
        guard let enc = rel.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed),
              let url = URL(string: "read/f/" + enc + (rel.hasSuffix(".md") ? "?raw=1" : ""), relativeTo: SparkServer.baseURL),
              let (data, resp) = try? await SparkServer.session.data(from: url),
              (resp as? HTTPURLResponse)?.statusCode == 200 else { return nil }
        return data
    }

    private func post(_ req: URLRequest) async -> [String: Any]? {
        guard let (data, _) = try? await SparkServer.session.data(for: req) else { return nil }
        return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
    }

    func openHome() {
        guard !homeURL.isEmpty else { return }
        picked = nil
        reader.load(URL(string: String(homeURL.dropFirst()), relativeTo: SparkServer.baseURL)!)
    }

    /// ⌘R：「云端」刷新当前这一栏，别处重新载入当前网页
    func reloadCurrent() {
        if mode == .read, case .cloud(let tab) = readPlace { cloud.refresh(tab: tab) } else { currentPane.webView.reload() }
    }

    func go(_ step: Int) {
        if mode == .read, case .cloud(let tab) = readPlace { cloud.step(step, tab: tab); return }
        let visible = items
        guard let at = visible.firstIndex(where: { $0.id == picked }) else { return }
        let next = at + step
        if visible.indices.contains(next) { picked = visible[next].id }
    }

    /// ⌘= / ⌘- / ⌘0：阅读页改的是阅读设置里的字号（和「Aa」、网页阅读页同一份），不是网页缩放；
    /// 工具页没有阅读设置，照旧缩放网页
    func stepZoom(_ delta: CGFloat) {
        if mode == .read, !readPlace.isWideStage {
            let step = delta == 0 ? 0 : (delta > 0 ? 1 : -1)
            reader.webView.evaluateJavaScript(ReaderFontSize.script(step: step))
            return
        }
        let view = currentPane.webView
        view.pageZoom = delta == 0 ? 1 : min(max(view.pageZoom + delta, 0.5), 2.5)
    }

    /// 检视栏「相关」：/api/v1/related?path=Spark/…
    func related(_ path: String) async -> [RelatedEntry] {
        guard let url = URL(string: QueryText.path("api/v1/related", [("path", path)]), relativeTo: SparkServer.baseURL),
              let (data, _) = try? await SparkServer.session.data(from: url),
              let list = try? JSONDecoder().decode(RelatedList.self, from: data) else { return [] }
        return list.items
    }

    /// 点检视栏里的相关文章：文章（剪藏、论文、信息订阅里的）换到它所在的列表；别的直接在阅读区打开
    func openRelated(_ path: String) {
        let rel = String(path.dropFirst("Spark/".count))
        if Place.isArticleID(rel) {
            openClip(path)
        } else if let sub = InspectorLogic.readerPath(forDocPath: path), let url = URL(string: sub, relativeTo: SparkServer.baseURL) {
            reader.load(url)
        }
    }

    private func loadList() {
        guard state == .running else { return }
        if readPlace.isWideStage { return }
        listTask?.cancel()
        loadingItems = items.isEmpty
        let query = readPlace.query.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? ""
        let cacheName = "items-" + query
        listTask = Task {
            let list: ItemList? = await fetch("read/api/items?place=" + query)
            guard !Task.isCancelled, let list else { return }
            if search.isEmpty {
                items = list.items
                homeURL = list.home ?? ""
                writeCache(cacheName, list)
            }
            loadingItems = false
            guard needsFirstPage else { return }
            needsFirstPage = false
            if pickedItem != nil {
                openPicked()
            } else if !homeURL.isEmpty {
                openHome()
            } else {
                picked = items.first?.id
            }
        }
    }

    private func readPlaceChanged() {
        search = ""
        if readPlace.isWideStage { return }
        items = []
        homeURL = ""
        picked = nil
        needsFirstPage = true
        showCachedList()
        loadList()
    }

    private func pickChanged() {
        if picked != nil { pickedFold = nil }
        if fileIndex != 0 { fileIndex = 0 } else { openPicked() }
    }

    private func openPicked() {
        guard let item = pickedItem, item.files.indices.contains(fileIndex) else { return }
        reader.load(URL(string: String(item.files[fileIndex].url.dropFirst()) + readerSuffix, relativeTo: SparkServer.baseURL)!)
        if let at = items.firstIndex(where: { $0.id == picked }) { items[at].read = true }
    }

    private func serverChanged() {
        let old = state
        state = server.state
        activity = server.activity
        if state == .running, old != .running { refresh() }

        // 看手机时带回了新内容（手机上存的剪藏、复盘）：书架刷新一下
        if let p = activity.phone, p.at != lastPhoneAt {
            if lastPhoneAt != 0, p.saved > 0 { refresh() }
            lastPhoneAt = p.at
        }
        let busy = activity.jobs > 0 || activity.syncing
        // 和原来启动脚本里的 caffeinate -i 一样：只防闲置休眠，合上盖子照常睡
        if busy, keepAwake == nil {
            keepAwake = ProcessInfo.processInfo.beginActivity(options: .idleSystemSleepDisabled, reason: "Spark 任务进行中")
        } else if !busy, let token = keepAwake {
            ProcessInfo.processInfo.endActivity(token)
            keepAwake = nil
        }
        // 任务跑完，书架上可能多了新内容
        if wasBusy, !busy { refresh() }
        wasBusy = busy
    }

    private func fetch<T: Decodable>(_ path: String) async -> T? {
        guard let url = URL(string: path, relativeTo: SparkServer.baseURL),
              let (data, _) = try? await SparkServer.session.data(from: url) else { return nil }
        return try? JSONDecoder().decode(T.self, from: data)
    }

    // 上次的书架存一份：打开时不用等服务，服务起来再换成新的

    private func showCachedList() {
        if readPlace.isWideStage { return }
        let query = readPlace.query.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? ""
        if let list: ItemList = readCache("items-" + query) {
            items = list.items
            homeURL = list.home ?? ""
        }
    }

    private func cacheFile(_ name: String) -> URL {
        let dir: URL
        if let sparkHome = ProcessInfo.processInfo.environment["SPARK_HOME"], !sparkHome.isEmpty {
            dir = URL(fileURLWithPath: sparkHome).appendingPathComponent("macos-cache")
        } else {
            dir = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0].appendingPathComponent("Spark")
        }
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir.appendingPathComponent(String(name.prefix(200)) + ".json")
    }

    private func readCache<T: Decodable>(_ name: String) -> T? {
        guard let data = try? Data(contentsOf: cacheFile(name)) else { return nil }
        return try? JSONDecoder().decode(T.self, from: data)
    }

    private func writeCache<T: Encodable>(_ name: String, _ value: T) {
        if let data = try? JSONEncoder().encode(value) { try? data.write(to: cacheFile(name), options: .atomic) }
    }
}

private struct Library: Codable { let shows: [ShowInfo] }
private struct AgentInfo: Codable { let name: String? }
private struct LaterCount: Codable { let count: Int }
private struct TranscribeQueueCount: Codable { let count: Int }
private struct ItemList: Codable {
    let items: [Item]
    let home: String?
}
