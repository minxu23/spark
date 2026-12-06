import SwiftUI

/// 入口：先定样例库模式（Fixture，开发时在模拟器里用假文档），再启动 App。
/// 样例库模式要在 SparkApp 建任何状态（Vault、阅读偏好……读 UserDefaults 和文件）之前换好存储位置；平时 prepare 什么都不做。
/// 模拟器 DEBUG 上没说用哪种数据（Fixture.isBlocked）：在这里分流到只有说明页的 SimulatorGuardApp，SparkApp 一个状态都不建
@main
enum SparkMain {
    static func main() {
        #if DEBUG && targetEnvironment(simulator)
        if Fixture.isBlocked { SimulatorGuardApp.main(); return }
        #endif
        Fixture.prepare()
        if Fixture.isOn { CrashLog.folderOverride = Fixture.support(URL.applicationSupportDirectory).appending(path: "Diagnostics", directoryHint: .isDirectory) }
        SparkApp.main()
    }
}

struct SparkApp: App {
    @State private var prefs = ReadPrefs()
    @State private var vault = Vault()
    @State private var readState = ReadState()
    @State private var session = Session()
    @State private var jobs = LocalJobs()
    @State private var running = RunningTasks()

    init() {
        CrashLog.install()   // 崩溃时留一份记录（App 自己容器里，不上传）
        Fonts.shared.registerAll()
        // 下好过的系统字体（宋体、楷体……）每次启动要再请求一次才能用
        Fonts.shared.restoreSystemFonts(BodyFont.builtins.filter(\.downloadable).compactMap(\.fontName))
        NavTitleFont.apply()
    }

    var body: some Scene {
        WindowGroup {
            // Themed 要读阅读偏好，所以放在 .environment 里面一层
            RootView()
                .modifier(Themed())
                .environment(prefs)
                .environment(vault)
                .environment(readState)
                .environment(session)
                .environment(jobs)
                .environment(running)
                .fixtureChrome()
        }
    }
}

/// 连接状态：钥匙串里有没有仓库和令牌
@Observable
final class Session {
    var connection: Connection? = Connection.load()
    /// 不连 GitHub，只用数据线跟电脑同步（电脑设置页「数据线同步到手机」）
    var cableOnly = SharedStore.cableOnly {
        didSet { SharedStore.cableOnly = cableOnly }
    }
    var ready: Bool { connection != nil || cableOnly }

    init() {
        // 加分享扩展之前存的令牌在 App 自己的钥匙串组里：重存一次，挪进和扩展共用的组
        if let c = connection { try? c.save() }
    }
    var autoSync: Bool {
        get { UserDefaults.standard.object(forKey: "sync.auto") as? Bool ?? true }
        set { UserDefaults.standard.set(newValue, forKey: "sync.auto") }
    }
}

struct RootView: View {
    @Environment(Session.self) private var session
    @Environment(Vault.self) private var vault
    @Environment(ReadState.self) private var readState
    @Environment(ReadPrefs.self) private var prefs
    @Environment(LocalJobs.self) private var jobs
    @Environment(\.palette) private var p
    @Environment(\.scenePhase) private var phase

    var body: some View {
        Group {
            if !session.ready {
                ConnectView()
            } else {
                MainTabs()
            }
        }
        .background(p.paper.ignoresSafeArea())
        .task(id: "\(session.connection?.slug ?? "")|\(session.cableOnly)") {
            vault.connect(session.connection)
            ServerStatus.shared.importIfPresent()
            ServerTaskCenter.shared.install()
            if session.ready { Task { await ServerTaskCenter.shared.drain(vault: vault) } }   // 服务端离线队列里的任务（E3）
            if session.ready, session.autoSync || session.connection == nil { await syncAndSeed() }
            // 上次没跑完的复盘、报告（App 被关了、被系统打断）接着跑
            if session.ready { jobs.resume(vault: vault) }
            if session.ready { await ClipProcessor.shared.run(vault: vault) }
        }
        // 用流量时攒下没下的整理稿和文字记录：一连上 Wi-Fi 就补
        .onChange(of: NetMonitor.shared.onCellular) { _, cellular in
            if !cellular, vault.deferred > 0, session.connection != nil, !vault.syncing {
                Task { await vault.sync() }
            }
        }
        // 第一次有内容（GitHub 第一次同步，或第一次从数据线拷进来）时全部算「读过」，之后新来的才标小圆点
        .onChange(of: vault.lastSync) { _, _ in
            if readState.read.isEmpty, !vault.library.allEpisodes.isEmpty {
                readState.markAll(vault.library.allEpisodes.map(\.id))
            }
        }
        // 开着的时候每 15 秒看一眼数据线拷进来的清单（变了才收）：电脑每 10 分钟自动同步一次，App 一直在前台也要跟上
        .task(id: phase == .active && session.ready) {
            guard phase == .active, session.ready else { return }
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(15))
                if Task.isCancelled { break }
                if vault.importCableIfChanged() { await syncDevices() }
                ServerStatus.shared.importIfPresent()   // 数据线带来的电脑服务端连接信息：收进钥匙串、删掉明文文件
            }
        }
        .onChange(of: phase) { _, now in
            // 保险箱：进后台超过 1 分钟回来就锁（docs/方案-保险箱.md §4）
            VaultBoxSession.shared.scenePhaseChanged(now)
            // 数据线拷来的东西只是本地文件，回到前台就看一眼，不花流量
            if now == .active, session.ready {
                // 清单和任务结果文件的修改时间都没变就什么都不做（每次回到前台全收一遍太重）；
                // 对账、重拷被拒的 PDF 的输入只有这两个文件，变了就照样走 importCable
                if vault.importCableIfChanged() { Task { await syncDevices() } }
                ServerStatus.shared.importIfPresent()
                Task { await ServerTaskCenter.shared.drain(vault: vault) }   // 回到前台：交服务端离线队列里的任务（E3）
                jobs.resume(vault: vault)
                // 分享扩展存进收件箱的剪藏：收进笔记库、写摘要
                Task { await ClipProcessor.shared.run(vault: vault) }
            }
            // 配对了电脑服务端（E2）也自动同步：不连 GitHub 的手机在家时回到前台就交改动、拉文件
            if now == .active, session.connection != nil || vault.serverPaired, session.autoSync, !vault.syncing,
               (vault.lastSync.map { Date.now.timeIntervalSince($0) > 300 } ?? true) {
                Task { await syncAndSeed() }
            }
            // 刚改过阅读设置就切走：趁这会儿发出去，另一台设备打开时就能用上
            if now == .background, session.connection != nil {
                Task { await DeviceSync.uploadPrefs(vault: vault, prefs: prefs) }
            }
        }
    }

    private func syncAndSeed() async {
        await vault.sync()
        await syncDevices()
    }

    /// 阅读设置、已读状态跟别的设备对一下（DeviceSync）
    private func syncDevices() async {
        // 第一次有内容时整批算「读过」要在合并别的设备的记录之前做，不然 read 已经不空了
        if readState.read.isEmpty, !vault.library.allEpisodes.isEmpty {
            readState.markAll(vault.library.allEpisodes.map(\.id))
        }
        readState.applyRenames(Vault.clipRenames())   // 电脑上改过名的剪藏：读过的跟着换成新名字
        let moves = Vault.storedMoves()
        readState.applyMoves(moves)                   // 笔记库分层搬过家：读过的节目、会议、订阅跟着换成新路径
        if !moves.isEmpty { ReadingPositionStore.shared.retarget(moves.resolve) } // 每篇读到哪儿也一样
        DeviceSync.writePrefs(prefs)
        await DeviceSync.run(vault: vault, prefs: prefs, readState: readState)
    }
}

/// 底下的页签（云端只在设了服务器地址时才有）。别的页面要换页签就改 @AppStorage(MainTab.key)。
/// 存着的数字不能改：cloud 是后加的，排在书架后面，但数值是 4
enum MainTab {
    static let key = "main.tab"
    static let latest = 0, library = 1, review = 2, settings = 3, cloud = 4
}

struct MainTabs: View {
    @Environment(Vault.self) private var vault
    @Environment(LocalJobs.self) private var jobs
    @Environment(RunningTasks.self) private var running
    @Environment(\.palette) private var p
    /// 当前页签：设置页的几个数点了会换到书架、复盘
    @AppStorage(MainTab.key) private var storedTab = MainTab.latest
    @State private var cloud = CloudSession.shared
    /// 云端页签：设了服务器地址才有
    private var cloudOn: Bool { cloud.endpoint != nil }
    /// 存的是云端但现在没有这个页签（没设地址）：显示最新，不留空白
    private var tab: Binding<Int> {
        Binding(get: { storedTab == MainTab.cloud && !cloudOn ? MainTab.latest : storedTab }, set: { storedTab = $0 })
    }

    var body: some View {
        TabView(selection: tab) {
            NavigationStack { LatestView() }
                .tabItem { Label("最新", systemImage: "doc.text") }.tag(MainTab.latest)
            NavigationStack { LibraryView() }
                .tabItem { Label("书架", systemImage: "books.vertical") }.tag(MainTab.library)
            if cloudOn {
                NavigationStack { CloudView() }
                    .tabItem { Label("云端", systemImage: "cloud") }.tag(MainTab.cloud)
            }
            ReviewStack()
                .tabItem { Label("复盘", systemImage: "clock.arrow.circlepath") }.tag(MainTab.review)
            NavigationStack { MeView() }
                .tabItem { Label("设置", systemImage: "gearshape") }.tag(MainTab.settings)
        }
        .toolbarBackground(p.paper2, for: .tabBar)
        .toolbarBackground(.visible, for: .tabBar)
        .task { await running.watch(vault: vault, jobs: jobs) }
    }
}

extension ReadState {
    func markAll(_ ids: [String]) {
        ids.forEach(mark)
    }
}

/// 列表页通用的底色和导航栏
struct PageStyle: ViewModifier {
    /// 配色变了要不要整页重建。对话页（讨论、追问）传 false：重建会把页面里的状态清掉，问到一半的对话就没了；
    /// 它们里面没有系统画的分隔线，不重建也不会留黑线
    var rebuild = true
    @Environment(\.palette) private var p
    func body(content: Content) -> some View {
        content
            // 系统画的分隔线在切换深浅色时不跟着变色（浅色下会留一条黑线），配色变了就整页重建
            .id(rebuild ? AnyHashable(p) : AnyHashable(0))
            .scrollContentBackground(.hidden)
            .background(p.paper.ignoresSafeArea())
    }
}

extension View {
    func pageStyle(rebuild: Bool = true) -> some View { modifier(PageStyle(rebuild: rebuild)) }
}

/// 列表里点进下一页的一行，不带系统的「›」：读东西的列表里那个箭头只是噪音，还把右边的日期、时长往里挤
struct PlainLink<Value: Hashable, Label: View>: View {
    let value: Value
    @ViewBuilder let label: () -> Label

    init(value: Value, @ViewBuilder label: @escaping () -> Label) {
        self.value = value
        self.label = label
    }

    var body: some View {
        ZStack(alignment: .leading) {
            NavigationLink(value: value) { EmptyView() }.opacity(0)
            label()
        }
        .contentShape(Rectangle())
    }
}

/// 导航栏标题（「最新」「书架」这些大标题）用思源黑体，跟页面里的标题一套
enum NavTitleFont {
    static func apply() {
        guard let large = UIFont(name: Fonts.heading, size: 32), let inline = UIFont(name: Fonts.heading, size: 17) else { return }
        let a = UINavigationBarAppearance()
        a.configureWithTransparentBackground()
        a.largeTitleTextAttributes = [.font: large]
        a.titleTextAttributes = [.font: inline]
        UINavigationBar.appearance().standardAppearance = a
        UINavigationBar.appearance().scrollEdgeAppearance = a
        UINavigationBar.appearance().compactAppearance = a
    }
}
