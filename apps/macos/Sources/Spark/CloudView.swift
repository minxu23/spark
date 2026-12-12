import SwiftUI
import UniformTypeIdentifiers

/// 侧栏「云端」一节里某一栏的内容：没填地址、没登录、登录过期都是登录卡片（CloudGate，登录后还在这一栏）；
/// 登录后星标、稍后再读是「还在做」；种类栏和广场左边列表右边阅读页（服务器没有广场时也是「还在做」）；「我的」是私有区清单。
/// 公共文章只读，可以在上面划线、批注、写读后感（笔记界面在 CloudNotesView.swift）；没有星标、放进保险箱；公共条目能推荐到广场。内容不进「最新」、搜索、笔记库
struct CloudView: View {
    @ObservedObject var model: CloudModel
    let tab: String
    @State private var session = CloudSession.shared
    @State private var store = CloudStore.shared

    var body: some View {
        Group {
            switch CloudLogic.stage(hasEndpoint: session.endpoint != nil, loggedIn: session.loggedIn) {
            case .gate:
                CloudGate()
            case .content where session.closing != nil:
                if let c = session.closing { CloudClosingPage(model: model, closing: c) }
            case .content where model.accountCheckedGeneration != session.generation:
                ProgressView().controlSize(.small)
                    .task(id: session.generation) {
                        let gen = session.generation
                        // 失败（老服务器没有这个接口、断网）不管：照常显示内容，各处自己报错
                        _ = try? await CloudAccountAPI.info()
                        if gen == session.generation { model.accountCheckedGeneration = gen }
                    }
            case .content:
                VStack(spacing: 0) {
                    if session.tokenOnlyInMemory {
                        Text(CloudSession.tokenOnlyInMemoryNotice).font(.callout).foregroundStyle(SparkTheme.statusWarn)
                            .fixedSize(horizontal: false, vertical: true)
                            .frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal, 14).padding(.vertical, 8)
                        Divider()
                    }
                    CloudBrowser(model: model, body: CloudLogic.tabBody(tab, catalog: store.catalog, squareSupported: store.squareSupported))
                }
                    // 目录在哪一栏都要有：侧栏「其他」和存着的栏回落都靠它
                    .task(id: session.generation) { if !store.catalogLoaded { await store.reloadCatalog() } }
                    // 昵称、广场也问一次：推荐按钮要知道服务器有没有这两个功能
                    .task(id: "\(session.generation)|account") {
                        await session.refreshAccount()
                        if store.squareSupported == nil { await store.reloadSquare() }
                        await model.social.load(session: session.generation)
                    }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(SparkTheme.bgWindow)
        .onChange(of: session.generation) {
            model.reset()
            model.accountFlow.sessionChanged()
        }
        .onChange(of: CloudKinds.shown(tab, catalog: store.catalog)) { _, now in model.tabChanged(now) }
        .onAppear {
            model.resetIfStale()   // 停在别的页面时换了服务器、重新登录：回来先丢掉旧文章
            model.tabChanged(CloudKinds.shown(tab, catalog: store.catalog))
        }
    }
}

/// 侧栏「云端」节标题的「···」菜单挂的表单和确认框
struct CloudDialogs: ViewModifier {
    @ObservedObject var cloud: CloudModel

    func body(content: Content) -> some View {
        content
            .modifier(CloudAccountDialogs(flow: cloud.accountFlow))
            .sheet(isPresented: $cloud.showFollows) { CloudFollowSheet() }
            .sheet(isPresented: $cloud.showNickname, onDismiss: { cloud.notes.nicknameSheetClosed() }) { CloudNicknameSheet() }
            .modifier(CloudSocialAlert(social: cloud.social))
            .confirmationDialog("换服务器会退出登录，并清掉云端内容的缓存，要重新登录。", isPresented: $cloud.confirmChange, titleVisibility: .visible) {
                Button("退出并换服务器", role: .destructive) { cloud.logout() }
            }
    }
}

/// 「订阅目录」：开关拨失败会拨回并提示；下架的订阅只能关
struct CloudFollowSheet: View {
    @Environment(\.dismiss) private var dismiss
    @State private var store = CloudStore.shared

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text("订阅目录").font(.headline)
                Spacer()
                Button("完成") { dismiss() }.keyboardShortcut(.defaultAction)
            }
            .padding(14)
            Divider()
            if let e = store.catalogError { note(e) }
            if let n = store.followNote { note(n) }
            if store.catalog.isEmpty && store.catalogLoaded {
                Text("服务器上还没有订阅").foregroundStyle(SparkTheme.inkSecondary).padding(24).frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if store.catalog.isEmpty {
                ProgressView().frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                List {
                    ForEach(store.catalog) { s in
                        HStack(spacing: 10) {
                            VStack(alignment: .leading, spacing: 2) {
                                Text(s.name).foregroundStyle(SparkTheme.inkPrimary)
                                if s.removed { Text("已下架").font(.caption).foregroundStyle(SparkTheme.inkMuted) }
                                else if !s.description.isEmpty {
                                    Text(s.description).font(.caption).foregroundStyle(SparkTheme.inkMuted).lineLimit(2)
                                }
                            }
                            Spacer(minLength: 0)
                            if s.removed {
                                if s.following { Button("取消关注") { Task { await store.setFollow(s.id, on: false) } }.buttonStyle(.borderless) }
                            } else {
                                Toggle("关注 \(s.name)", isOn: Binding(get: { s.following }, set: { on in Task { await store.setFollow(s.id, on: on) } }))
                                    .labelsHidden().toggleStyle(.switch).controlSize(.small)
                            }
                        }
                        .padding(.vertical, 3)
                    }
                }
                .listStyle(.inset)
            }
        }
        .frame(width: 460, height: 460)
        .task { if !store.catalogLoaded { await store.reloadCatalog() } }
    }

    private func note(_ text: String) -> some View {
        Text(text).font(.caption).foregroundStyle(Color.red)
            .frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal, 14).padding(.vertical, 4)
    }
}

// MARK: 登录

struct CloudGate: View {
    @State private var session = CloudSession.shared
    @State private var host = ""
    @State private var form = CloudLogic.AuthForm()
    @FocusState private var focused: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 10) {
                Image(systemName: "cloud").font(.system(size: 20, weight: .medium)).foregroundStyle(SparkTheme.accent)
                Text("Spark Cloud").font(.title3.weight(.semibold))
            }
            Text("连上服务器后，可以关注公共订阅、阅读服务器整理好的文章。")
                .foregroundStyle(SparkTheme.inkSecondary).fixedSize(horizontal: false, vertical: true)
            TextField("服务器地址，例如 cloud.example.com", text: $host)
                .textFieldStyle(.roundedBorder).autocorrectionDisabled()
                .disabled(form.busy)
            Picker("方式", selection: Binding(get: { form.mode }, set: { form.switchMode($0) })) {
                Text("登录").tag(CloudLogic.AuthForm.Mode.login)
                Text("用邀请码注册").tag(CloudLogic.AuthForm.Mode.register)
            }
            .pickerStyle(.segmented).labelsHidden().disabled(form.busy)
            if form.mode == .register {
                TextField("邀请码", text: $form.invite).textFieldStyle(.roundedBorder).autocorrectionDisabled()
            }
            TextField("邮箱", text: $form.email).textFieldStyle(.roundedBorder).autocorrectionDisabled().focused($focused)
            // 跟保险箱同一个密码框：只收英文键盘字符（12-06 用户：输密码就用英文输入，不收其他字符）
            PasswordBox(placeholder: form.mode == .register ? "密码（至少 10 个字符）" : "密码", text: $form.password, onSubmit: submit)
            if session.keychainLocked {
                VStack(alignment: .leading, spacing: 6) {
                    Text(CloudLogic.keychainLockedHelp).font(.callout).foregroundStyle(SparkTheme.statusWarn)
                        .fixedSize(horizontal: false, vertical: true)
                    Button("再试一次") { session.retryKeychain() }
                }
            }
            if let n = session.notice {
                Text(n).font(.callout).foregroundStyle(SparkTheme.statusWarn).fixedSize(horizontal: false, vertical: true)
            }
            if let e = form.error {
                Text(e).font(.callout).foregroundStyle(.red).fixedSize(horizontal: false, vertical: true)
            }
            HStack {
                if form.busy { ProgressView().controlSize(.small) }
                Spacer()
                Button(form.mode == .login ? "登录" : "注册并登录", action: submit)
                    .keyboardShortcut(.defaultAction)
                    .disabled(!form.canSubmit || host.trimmingCharacters(in: .whitespaces).isEmpty)
            }
            Text("忘了密码请联系管理员").font(.caption).foregroundStyle(SparkTheme.inkMuted)
        }
        .padding(24)
        .frame(width: 400)
        .background(SparkTheme.bgElevated, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).stroke(SparkTheme.borderHairline, lineWidth: 1))
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .onAppear {
            session.retryKeychain()
            if host.isEmpty { host = session.endpoint?.id ?? "" }
        }
        .onDisappear { form.password = "" }
    }

    private func submit() {
        guard form.begin() else { return }
        let mode = form.mode
        let (addr, invite, mail, pw) = (host, form.invite.trimmingCharacters(in: .whitespaces),
                                        form.email.trimmingCharacters(in: .whitespaces), form.password)
        Task {
            var failure: String?
            if let p = session.setAddress(addr) {
                failure = p.message
            } else {
                host = session.endpoint?.id ?? host
                do {
                    if mode == .login { try await session.login(email: mail, password: pw) }
                    else { try await session.register(invite: invite, email: mail, password: pw) }
                } catch is CancellationError {
                } catch { failure = cloudMessage(error) }
            }
            // 成功、失败都清空密码：框里留着旧字（只显示圆点看不出来），再输会接在后面
            form.finish(error: failure)
            if failure != nil { focused = true }
        }
    }
}

// MARK: 登录后

private struct CloudBrowser: View {
    @ObservedObject var model: CloudModel
    let tabBody: CloudLogic.TabBody
    @State private var session = CloudSession.shared
    @State private var store = CloudStore.shared
    /// 这一栏挑不到内容时自动往下取了几页（每次进栏、点「再往前找」从 0 算）。最多 CloudLogic.autoPageLimit 页，免得把整个最新一页页取完
    @State private var autoPages = 0

    init(model: CloudModel, body tabBody: CloudLogic.TabBody) {
        self.model = model
        self.tabBody = tabBody
    }

    var body: some View {
        Group {
            switch tabBody {
            case .soon(let text):
                Text(text).foregroundStyle(SparkTheme.inkSecondary).frame(maxWidth: .infinity, maxHeight: .infinity)
            case .kind(let kind):
                HSplitView {
                    VStack(spacing: 0) {
                        header(title: CloudLogic.tabTitle(CloudKinds.tab(kind)), showOffline: true)
                        Divider()
                        kindList(kind)
                    }
                    .frame(minWidth: 280, idealWidth: 340, maxWidth: 420)
                    .background(SparkTheme.bgList)
                    reader.frame(minWidth: 400)
                }
            case .square:
                HSplitView {
                    VStack(spacing: 0) {
                        header(title: "广场", showOffline: false)
                        Divider()
                        squareList
                    }
                    .frame(minWidth: 280, idealWidth: 340, maxWidth: 420)
                    .background(SparkTheme.bgList)
                    reader.frame(minWidth: 400)
                }
            case .mine:
                HSplitView {
                    VStack(spacing: 0) {
                        header(title: "我的", showOffline: false)
                        Divider()
                        CloudMineList(model: model)
                    }
                    .frame(minWidth: 280, idealWidth: 340, maxWidth: 420)
                    .background(SparkTheme.bgList)
                    reader.frame(minWidth: 400)
                }
            }
        }
        // 关注变了（latestLoaded 置 false）也重取；id 带上「是不是种类栏」：从「我的」切到论文时重跑
        .task(id: "\(session.generation)|\(store.latestLoaded)|\(isKindTab)") {
            guard isKindTab else { return }
            if !store.latestLoaded { await store.reloadLatest() }
            if !store.catalogLoaded { await store.reloadCatalog() }
        }
        .task(id: "\(session.generation)|\(store.squareLoaded)|\(isSquareTab)") {
            if isSquareTab && !store.squareLoaded { await store.reloadSquare() }
        }
        .onChange(of: model.picked) {
            guard let p = model.picked else { return }
            switch tabBody {
            case .kind: if let item = store.latest.first(where: { $0.path == p }) { model.open(item) }
            case .square: if let item = store.square.first(where: { $0.path == p }) { model.open(item.asLatest) }
            default: break
            }
        }
    }

    private var isKindTab: Bool {
        if case .kind = tabBody { return true }
        return false
    }

    private var isSquareTab: Bool { tabBody == .square }

    private func header(title: String, showOffline: Bool) -> some View {
        HStack(spacing: 8) {
            Text(title).font(.callout.weight(.semibold))
            Spacer()
            if showOffline && store.offline {
                Text("离线").font(.caption).padding(.horizontal, 6).padding(.vertical, 1)
                    .background(SparkTheme.statusWarn.opacity(0.2), in: Capsule()).foregroundStyle(SparkTheme.statusWarn)
            }
            Button { if let t = tabValue { model.refresh(tab: t) } } label: { Image(systemName: "arrow.clockwise") }
                .buttonStyle(.borderless).help("刷新（⌘R）")
                .disabled(isSquareTab ? store.squareLoading : store.latestLoading)
        }
        .padding(.horizontal, 12).padding(.vertical, 8)
    }

    private var tabValue: String? {
        switch tabBody {
        case .soon: return nil
        case .mine: return CloudKinds.mine
        case .square: return CloudKinds.square
        case .kind(let k): return CloudKinds.tab(k)
        }
    }

    // MARK: 种类栏（论文、会议、播客……）：从最新里按订阅的种类挑

    private func kindList(_ kind: String) -> some View {
        let shown = CloudKinds.items(store.latest, kind: kind, catalog: store.catalog)
        return kindListBody(kind, shown).onChange(of: kind) { autoPages = 0 }
    }

    private func kindListBody(_ kind: String, _ shown: [CloudLatestItem]) -> some View {
        VStack(spacing: 0) {
            if store.offline { note("没连上网，显示上次看过的内容") }
            if let e = store.catalogError { note(e, danger: true) }
            if let e = store.latestError { note(e, danger: true) }
            if shown.isEmpty && store.latestLoaded && store.nextBefore == nil {
                let noFollows = store.catalogLoaded && !store.catalog.contains { $0.following }
                Text(CloudLogic.emptyLatest(noFollows: noFollows)).foregroundStyle(SparkTheme.inkSecondary)
                    .multilineTextAlignment(.center).padding(24).frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if shown.isEmpty {
                switch CloudLogic.kindFill(catalogLoaded: store.catalogLoaded, catalogFailed: store.catalogError != nil,
                                           failed: store.latestError != nil, autoPages: autoPages) {
                case .catalogRetry:
                    Button("重试") { Task { await store.reloadCatalog() } }.frame(maxWidth: .infinity, maxHeight: .infinity)
                case .wait:
                    // 目录还没到：不知道哪些订阅属于这一类，先不往下取
                    ProgressView().frame(maxWidth: .infinity, maxHeight: .infinity)
                case .retry:
                    Button("重试") { Task { await store.loadMore() } }.frame(maxWidth: .infinity, maxHeight: .infinity)
                case .stop:
                    VStack(spacing: 10) {
                        Text("这一类暂时没有内容").foregroundStyle(SparkTheme.inkSecondary)
                        Button("再往前找") { autoPages = 0 }
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                case .fetch:
                    // 这一类还不够：接着往下取一页。id 带上翻页位置和错误，取回来没变化也不会卡住
                    ProgressView().frame(maxWidth: .infinity, maxHeight: .infinity)
                        .task(id: "\(store.latest.count)|\(store.nextBefore ?? "")|\(autoPages)") {
                            guard store.latestLoaded, !store.latestLoading else { return }
                            autoPages += 1
                            await store.loadMore()
                        }
                }
            } else {
                List(selection: $model.picked) {
                    ForEach(shown) { item in
                        VStack(alignment: .leading, spacing: 3) {
                            Text(item.title).lineLimit(2).foregroundStyle(SparkTheme.inkPrimary)
                            Text([item.subName, CloudParse.dayLabel(item.date)].filter { !$0.isEmpty }.joined(separator: "  "))
                                .font(.caption).foregroundStyle(SparkTheme.inkMuted).lineLimit(1)
                        }
                        .padding(.vertical, 3)
                        .tag(item.path)
                        .onAppear { if item.id == shown.last?.id { Task { await store.loadMore() } } }
                    }
                    if store.latestLoading { ProgressView().controlSize(.small).frame(maxWidth: .infinity) }
                }
                .listStyle(.inset)
            }
        }
    }

    private func note(_ text: String, danger: Bool = false) -> some View {
        Text(text).font(.caption).foregroundStyle(danger ? Color.red : SparkTheme.inkSecondary)
            .frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal, 12).padding(.vertical, 4)
    }

    // MARK: 广场：大家推荐的，按最近一次推荐排

    private var squareList: some View {
        VStack(spacing: 0) {
            if let e = store.squareError { note(e, danger: true) }
            if store.square.isEmpty && store.squareLoaded {
                Text("还没有人推荐。读到好文章，点阅读页上方的「推荐」。").foregroundStyle(SparkTheme.inkSecondary)
                    .multilineTextAlignment(.center).padding(24).frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if store.square.isEmpty {
                if store.squareError != nil {
                    Button("重试") { Task { await store.reloadSquare() } }.frame(maxWidth: .infinity, maxHeight: .infinity)
                } else {
                    ProgressView().frame(maxWidth: .infinity, maxHeight: .infinity)
                }
            } else {
                List(selection: $model.picked) {
                    ForEach(store.square) { item in
                        VStack(alignment: .leading, spacing: 3) {
                            Text(item.title).lineLimit(2).foregroundStyle(SparkTheme.inkPrimary)
                            if !item.metaLine.isEmpty {
                                Text(item.metaLine).font(.caption).foregroundStyle(SparkTheme.inkMuted).lineLimit(1)
                            }
                            Text(item.recLine).font(.caption).foregroundStyle(SparkTheme.inkSecondary).lineLimit(2)
                        }
                        .padding(.vertical, 3)
                        .tag(item.path)
                        .onAppear { if item.id == store.square.last?.id { Task { await store.loadMoreSquare() } } }
                    }
                    if store.squareLoading || store.squareMoreLoading { ProgressView().controlSize(.small).frame(maxWidth: .infinity) }
                }
                .listStyle(.inset)
            }
        }
    }

    // MARK: 阅读页

    private var reader: some View {
        VStack(spacing: 0) {
            if let meta = model.meta {
                HStack(alignment: .firstTextBaseline, spacing: 10) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(meta.title).font(.callout.weight(.medium)).lineLimit(2)
                        Text([meta.subName, CloudParse.dayLabel(meta.date)].filter { !$0.isEmpty }.joined(separator: "  "))
                            .font(.caption).foregroundStyle(SparkTheme.inkMuted)
                    }
                    Spacer()
                    if case .ready(true) = model.state { Text("离线").font(.caption).foregroundStyle(SparkTheme.statusWarn) }
                    if meta.pub { CloudNotesBar(notes: model.notes) }
                    if meta.pub && store.canRecommend {
                        CloudRecommendButton(path: meta.path)
                    }
                    if let url = model.sourceURL {
                        Button { NSWorkspace.shared.open(url) } label: { Label("在浏览器打开原文", systemImage: "safari") }
                            .buttonStyle(.borderless)
                    }
                }
                .padding(.horizontal, 14).padding(.vertical, 8)
                if meta.episodeFiles.count > 1 {
                    Picker("播客稿件", selection: Binding(get: { meta.readingPath }, set: { model.openEpisodeFile($0) })) {
                        ForEach(meta.episodeFiles) { file in
                            Text(file.role.label).tag(file.path)
                        }
                    }
                    .labelsHidden()
                    .pickerStyle(.segmented)
                    .frame(maxWidth: 360)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 14).padding(.bottom, 8)
                }
                Divider()
            }
            ZStack {
                CloudWebHost(pane: model.reader).opacity(isReady ? 1 : 0).allowsHitTesting(isReady)   // 看不见的上一篇不接点击
                switch model.state {
                case .idle:
                    Text("选一篇来读").foregroundStyle(SparkTheme.inkMuted)
                case .loading:
                    ProgressView()
                case .failed(let e):
                    VStack(spacing: 10) {
                        Text(e).foregroundStyle(.red).multilineTextAlignment(.center)
                        Button("重试") { model.retry() }
                    }
                    .padding(24)
                case .unsupported(let name):
                    VStack(spacing: 6) {
                        Text(CloudLogic.unsupportedFileText).foregroundStyle(SparkTheme.inkSecondary)
                        Text(name).font(.caption).foregroundStyle(SparkTheme.inkMuted).textSelection(.enabled)
                    }
                    .padding(24)
                case .ready:
                    EmptyView()
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            if model.meta?.pub == true { CloudNotesDock(notes: model.notes) }
        }
    }

    private var isReady: Bool { if case .ready = model.state { return true } else { return false } }
}


// MARK: 我的（私有区）

/// 私有区的文件夹和文件，只读：只有 GET，不写不删不传，不缓存。点 .md 读来渲染；别的类型只列出来
private struct CloudMineList: View {
    @ObservedObject var model: CloudModel
    @State private var session = CloudSession.shared
    @State private var mine = CloudMine.shared
    @State private var paths: [String] = []
    @State private var nodes: [CloudLogic.TreeNode] = []
    @State private var loaded = false
    @State private var error: String?
    @State private var uploadFolder: CloudUploadTarget?
    @State private var showTrash = false
    @State private var showJotting = false
    @State private var trashing: String?     // 等用户确认、要移到回收区的文件
    @State private var trashingGen = 0        // 点「移到回收区…」时的账号

    var body: some View {
        VStack(spacing: 0) {
            // 入口按 GET /private/usage 显示：upload_types 决定能传哪些类型，有 trash 才有回收区
            // 用量没到也先画按钮：上传表单和回收区自己处理没有用量的情况
            let bar = CloudMineRules.toolbar(caps: mine.caps)
            HStack(spacing: 14) {
                if bar.upload {
                    Button { uploadFolder = CloudUploadTarget(folder: nil) } label: { Label("上传…", systemImage: "square.and.arrow.up") }
                    Button { showJotting = true } label: { Label("写随手记…", systemImage: "square.and.pencil") }
                }
                if bar.trash {
                    Button { showTrash = true } label: { Label("回收区", systemImage: "trash") }
                }
                Spacer()
            }
            .buttonStyle(.borderless).padding(.horizontal, 12).padding(.vertical, 6)
            Divider()
            if let error { Text(error).font(.caption).foregroundStyle(Color.red).padding(12).frame(maxWidth: .infinity, alignment: .leading) }
            if let notice = mine.notice { Text(notice).font(.caption).foregroundStyle(Color.red).padding(.horizontal, 12).padding(.vertical, 4).frame(maxWidth: .infinity, alignment: .leading) }
            if let d = mine.deleting { Text("正在移到回收区：" + (d as NSString).lastPathComponent).font(.caption).foregroundStyle(SparkTheme.inkSecondary).padding(.horizontal, 12).padding(.vertical, 4).frame(maxWidth: .infinity, alignment: .leading) }
            if !loaded && error == nil {
                ProgressView().frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if loaded && nodes.isEmpty && error == nil {
                Text("这里还没有内容").foregroundStyle(SparkTheme.inkSecondary).frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                List(nodes, children: \.children, selection: $model.picked) { n in
                    Label(n.name, systemImage: n.children != nil ? "folder" : CloudLogic.FileKind.of(n.path).symbol)
                        .lineLimit(1).tag(n.path)
                        .contextMenu {
                            if n.children != nil, mine.caps != nil, CloudMineRules.destination(folder: n.path, name: "x.md") != nil {
                                Button("上传到这里…") { uploadFolder = CloudUploadTarget(folder: n.path) }
                            }
                            if n.children == nil, CloudMineRules.canTrash(n.path) {
                                Button("移到回收区…", role: .destructive) { mine.notice = nil; trashingGen = session.generation; trashing = n.path }
                            }
                        }
                }
                .listStyle(.inset)
            }
        }
        .task(id: "\(session.generation)|\(model.mineReload)|\(mine.treeVersion)") { await load() }
        .task(id: "\(session.generation)|\(model.mineReload)") { await mine.loadCaps() }
        .onChange(of: model.picked) {
            guard let p = model.picked, CloudLogic.TreeNode.isFile(p, in: nodes) else { return }
            model.openMine(path: p)
        }
        .sheet(item: $uploadFolder) { CloudUploadSheet(folders: CloudMineRules.folders(fromFiles: paths), start: $0.folder) }
        .sheet(isPresented: $showTrash) { CloudTrashSheet() }
        .sheet(isPresented: $showJotting) { CloudJottingSheet() }
        .confirmationDialog(trashing.map { "把「\(($0 as NSString).lastPathComponent)」移到回收区？" } ?? "",
                            isPresented: Binding(get: { trashing != nil }, set: { if !$0 { trashing = nil } }),
                            titleVisibility: .visible, presenting: trashing) { path in
            Button("移到回收区", role: .destructive) {
                Task {
                    if await mine.trashFile(path, generation: trashingGen) { model.forget(path: path) }
                }
            }
            Button("取消", role: .cancel) {}
        } message: { _ in
            Text(CloudMineRules.trashConfirmText(mine.caps))
        }
    }

    private func load() async {
        do {
            paths = try await CloudPrivate.paths()
            nodes = CloudLogic.TreeNode.build(paths)
            error = nil
            loaded = true
        } catch is CancellationError {
        } catch {
            self.error = cloudMessage(error)
        }
    }
}

/// 上传表单打开时选好的文件夹（从文件夹右键进来）；nil 用默认的
private struct CloudUploadTarget: Identifiable {
    let folder: String?
    var id: String { folder ?? "" }
}

/// 上传到「我的」：选文件夹，再选文件。只新建，同名的不覆盖
private struct CloudUploadSheet: View {
    let folders: [String]
    let start: String?
    @Environment(\.dismiss) private var dismiss
    @State private var mine = CloudMine.shared
    @State private var folder = ""
    @State private var picking = false
    @State private var openedGen = CloudSession.shared.generation   // 表单打开时的账号

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("上传到我的").font(.headline)
            Picker("传到", selection: $folder) {
                ForEach(folders, id: \.self) { Text(String($0.dropFirst(CloudMineRules.root.count + 1))).tag($0) }
            }
            if let caps = mine.caps {
                Text(CloudMineRules.typesSummary(caps))
                    .font(.callout).foregroundStyle(SparkTheme.inkSecondary).fixedSize(horizontal: false, vertical: true)
            }
            if let step = mine.uploadStep { HStack { ProgressView().controlSize(.small); Text(step).font(.callout) } }
            if !mine.uploadLog.isEmpty {
                ScrollView {
                    VStack(alignment: .leading, spacing: 4) {
                        ForEach(Array(mine.uploadLog.enumerated()), id: \.offset) { Text($0.element).font(.callout).textSelection(.enabled) }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(maxHeight: 160)
            }
            HStack {
                Spacer()
                Button("完成") { dismiss() }.keyboardShortcut(.cancelAction).disabled(mine.uploading)
                Button("选文件…") { picking = true }.keyboardShortcut(.defaultAction).disabled(mine.uploading || folder.isEmpty)
            }
        }
        .padding(20)
        .frame(width: 440)
        .fileImporter(isPresented: $picking, allowedContentTypes: CloudMineUI.types(mine.caps), allowsMultipleSelection: true) { r in
            guard case .success(let urls) = r, !urls.isEmpty else { return }
            let target = folder
            Task { await mine.upload(urls, to: target, generation: openedGen) }
        }
        .interactiveDismissDisabled(mine.uploading)
        .onAppear { if folder.isEmpty { folder = start.flatMap { folders.contains($0) ? $0 : nil } ?? CloudMineUI.defaultFolder(folders) } }
    }
}

/// 写一条随手记：标题加正文，存进「我的」的 Spark/笔记/。只新建
private struct CloudJottingSheet: View {
    @Environment(\.dismiss) private var dismiss
    @State private var mine = CloudMine.shared
    @State private var title = ""
    @State private var text = ""
    @State private var busy = false
    @State private var error: String?
    @State private var openedGen = CloudSession.shared.generation

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("写随手记").font(.headline)
            TextField("标题（可不写）", text: $title).textFieldStyle(.roundedBorder)
            TextEditor(text: $text)
                .font(.body).frame(minHeight: 180)
                .overlay(RoundedRectangle(cornerRadius: 6).stroke(SparkTheme.inkMuted.opacity(0.3)))
            if let error { Text(error).font(.callout).foregroundStyle(.red).fixedSize(horizontal: false, vertical: true) }
            HStack {
                if busy { ProgressView().controlSize(.small) }
                Spacer()
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction).disabled(busy)
                Button("保存", action: save).keyboardShortcut(.defaultAction)
                    .disabled(busy || CloudMineRules.jottingProblem(title: title, body: text) != nil)
            }
        }
        .padding(20)
        .frame(width: 460)
        .interactiveDismissDisabled(busy)
    }

    private func save() {
        guard !busy else { return }
        busy = true; error = nil
        Task {
            let e = await mine.saveJotting(title: title, body: text, generation: openedGen)
            busy = false
            if let e { error = e } else { dismiss() }
        }
    }
}

/// 回收区：恢复、彻底删除。彻底删除前要确认
private struct CloudTrashSheet: View {
    @Environment(\.dismiss) private var dismiss
    @State private var mine = CloudMine.shared
    @State private var confirm: CloudTrashItem?
    @State private var note: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text("回收区").font(.headline)
                Spacer()
                Button { Task { await mine.loadTrash() } } label: { Image(systemName: "arrow.clockwise") }.buttonStyle(.borderless).help("刷新")
            }
            if let d = mine.caps?.trashDays {
                Text("删掉的文件在这里放 \(d) 天，\(d) 天后自动清除。").font(.callout).foregroundStyle(SparkTheme.inkSecondary)
            }
            if let e = mine.trashError { Text(e).font(.callout).foregroundStyle(.red) }
            if let note { Text(note).font(.callout).foregroundStyle(.red) }
            if !mine.trashLoaded && mine.trashError == nil {
                ProgressView().frame(maxWidth: .infinity, minHeight: 120)
            } else if mine.trashLoaded && mine.trash.isEmpty {
                Text("回收区是空的").foregroundStyle(SparkTheme.inkSecondary).frame(maxWidth: .infinity, minHeight: 120)
            } else {
                List(mine.trash) { item in
                    HStack(alignment: .top) {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(item.name).lineLimit(1)
                            Text(CloudMineUI.trashLine(item)).font(.caption).foregroundStyle(SparkTheme.inkSecondary).lineLimit(2)
                        }
                        Spacer()
                        if mine.trashBusy == item.id { ProgressView().controlSize(.small) }
                        if item.restorable { Button("恢复") { run { await mine.restore(item) } } }
                        Button("彻底删除…") { confirm = item }
                    }
                    .disabled(mine.trashBusy != nil)
                }
                .listStyle(.inset)
                .frame(minHeight: 200)
                if mine.trashTruncated { Text("只列出了最近的 5000 个").font(.caption).foregroundStyle(SparkTheme.inkSecondary) }
            }
            HStack { Spacer(); Button("完成") { dismiss() }.keyboardShortcut(.defaultAction) }
        }
        .padding(20)
        .frame(width: 520, height: 420)
        .task { await mine.loadTrash() }
        .confirmationDialog("彻底删除「\(confirm?.name ?? "")」？", isPresented: Binding(get: { confirm != nil }, set: { if !$0 { confirm = nil } }),
                            presenting: confirm) { item in
            Button("彻底删除", role: .destructive) { run { await mine.purge(item) } }
            Button("取消", role: .cancel) {}
        } message: { _ in Text("彻底删除后不能恢复。") }
    }

    private func run(_ op: @escaping () async -> String?) {
        note = nil
        Task { note = await op() }
    }
}

/// 「我的」界面上的小工具（选文件的类型、默认文件夹、回收区一行字）
enum CloudMineUI {
    static func types(_ caps: CloudMineCaps?) -> [UTType] {
        (caps ?? .legacy()).extensions.compactMap { UTType(filenameExtension: $0) }
    }

    static func defaultFolder(_ folders: [String]) -> String {
        let notes = CloudMineRules.root + "/笔记"
        return folders.contains(notes) ? notes : folders.first ?? ""
    }

    static func trashLine(_ item: CloudTrashItem) -> String {
        let place = item.path.map { "原来在 " + ($0 as NSString).deletingLastPathComponent } ?? "找不到原位置，只能彻底删除"
        let left = max(0, Int(ceil(item.expiresAt.timeIntervalSinceNow / 86400)))
        return place + " · " + ByteCountFormatter.string(fromByteCount: Int64(item.size), countStyle: .file) + " · \(left) 天后自动清除"
    }
}

// MARK: 昵称、推荐

/// 设、改昵称（「···」菜单里打开）。推荐时显示这个名字
struct CloudNicknameSheet: View {
    @Environment(\.dismiss) private var dismiss
    @State private var session = CloudSession.shared
    @State private var draft = ""
    @State private var busy = false
    @State private var error: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(session.nickname.name == nil ? "设置昵称" : "修改昵称").font(.headline)
            Text("推荐到广场时，大家看到的是昵称，看不到邮箱。2 到 20 个字，设了不能清空，24 小时最多改 3 次。")
                .font(.callout).foregroundStyle(SparkTheme.inkSecondary).fixedSize(horizontal: false, vertical: true)
            TextField("昵称", text: $draft).textFieldStyle(.roundedBorder).autocorrectionDisabled().onSubmit(save)
            if let error { Text(error).font(.callout).foregroundStyle(.red).fixedSize(horizontal: false, vertical: true) }
            HStack {
                if busy { ProgressView().controlSize(.small) }
                Spacer()
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("保存", action: save).keyboardShortcut(.defaultAction)
                    .disabled(busy || CloudLimits.nicknameProblem(draft) != nil)
            }
        }
        .padding(20)
        .frame(width: 380)
        .onAppear { if draft.isEmpty { draft = session.nickname.name ?? "" } }
    }

    private func save() {
        guard !busy else { return }
        busy = true; error = nil
        Task {
            do { try await session.setNickname(draft); dismiss() } catch is CancellationError {} catch { self.error = cloudMessage(error) }
            busy = false
        }
    }
}

/// 阅读页上方的「推荐」：弹出框里列出推荐的人，写附言、推荐或撤回
struct CloudRecommendButton: View {
    let path: String
    @State private var open = false

    var body: some View {
        Button { open = true } label: { Label("推荐", systemImage: "heart") }
            .buttonStyle(.borderless)
            .help("推荐到广场")
            .popover(isPresented: $open, arrowEdge: .bottom) { CloudRecommendPanel(path: path) }
    }
}

/// 「推荐到广场」：自己的一篇剪藏去掉划线、批注、读后感，带上正文里的图，放进云端广场（CloudClipShareModel，手机同一套）
struct CloudClipShareRequest: Identifiable {
    let id = UUID()
    let title: String
    let text: String
    /// 按图片名取本篇 attachments/ 里的图
    let loadImage: (String) async -> Data?

    /// 阅读页「更多」里放不放「推荐到广场…」：剪藏（不是论文、订阅里的文章）、不是占位剪藏；登录了云端、服务器没说不支持
    @MainActor
    static func allowed(id: String, stub: Bool) -> Bool {
        id.hasPrefix("剪藏/") && id.hasSuffix(".md") && !stub && CloudSession.shared.endpoint != nil
            && CloudStore.shared.squareSupported != false && CloudSession.shared.nickname != .unsupported
    }
}

struct CloudClipSharePanel: View {
    @State private var model: CloudClipShareModel
    @Environment(\.dismiss) private var dismiss

    init(_ r: CloudClipShareRequest) { _model = State(initialValue: CloudClipShareModel(title: r.title, text: r.text, loadImage: r.loadImage)) }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("推荐到广场").font(.headline)
            Text(model.title).font(.callout).foregroundStyle(SparkTheme.inkSecondary).lineLimit(2)
            if let e = model.problem {
                Text(e).font(.callout).foregroundStyle(.red).fixedSize(horizontal: false, vertical: true)
            } else if !model.ready {
                ProgressView().frame(maxWidth: .infinity)
            } else if model.unsupported {
                Text("这台服务器还不能推荐剪藏").font(.callout).foregroundStyle(SparkTheme.inkSecondary)
            } else if model.done {
                Text("已推荐到广场").font(.callout).foregroundStyle(SparkTheme.inkSecondary)
            } else if model.needsNickname {
                Text("推荐之前先设昵称。大家看到的是昵称，看不到邮箱。").font(.callout).foregroundStyle(SparkTheme.inkSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                TextField("昵称（2 到 20 个字）", text: $model.nicknameDraft).textFieldStyle(.roundedBorder).autocorrectionDisabled()
                HStack {
                    Spacer()
                    Button("保存昵称") { Task { await model.saveNickname() } }.keyboardShortcut(.defaultAction)
                        .disabled(model.busy || CloudLimits.nicknameProblem(model.nicknameDraft) != nil)
                }
            } else {
                Text("放进广场的是去掉划线、批注、读后感以后的正文和图片，大家都能看到。推荐人显示昵称。")
                    .font(.callout).foregroundStyle(SparkTheme.inkSecondary).fixedSize(horizontal: false, vertical: true)
                TextField("附言（可不写，最多 140 字）", text: $model.note).textFieldStyle(.roundedBorder).disabled(model.noteLocked)
                if let p = model.noteProblem { Text(p).font(.caption).foregroundStyle(.red) }
                HStack {
                    if let s = model.step, model.busy { Text(s).font(.caption).foregroundStyle(SparkTheme.inkMuted) }
                    Spacer()
                    if model.busy { ProgressView().controlSize(.small) }
                    Button(model.submitTitle) { Task { await model.submit() } }.keyboardShortcut(.defaultAction)
                        .disabled(model.busy || model.noteProblem != nil)
                }
            }
            if let l = model.leftOut { Text(l).font(.callout).foregroundStyle(SparkTheme.inkSecondary) }
            if let e = model.error { Text(e).font(.callout).foregroundStyle(.red).fixedSize(horizontal: false, vertical: true) }
            HStack {
                Spacer()
                Button(model.done ? "完成" : "取消") { dismiss() }.keyboardShortcut(.cancelAction).disabled(model.busy)
            }
        }
        .padding(16)
        .frame(width: 380)
        .interactiveDismissDisabled(model.busy)
        .task { await model.load() }
    }
}

private struct CloudRecommendPanel: View {
    @State private var model: CloudRecommendModel
    @State private var session = CloudSession.shared

    init(path: String) { _model = State(initialValue: CloudRecommendModel(path: path)) }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("推荐到广场").font(.headline)
            if model.loadFailed {
                Button("重试") { Task { await model.load() } }.frame(maxWidth: .infinity)
            } else if !model.loaded {
                ProgressView().frame(maxWidth: .infinity)
            } else if model.needsNickname {
                Text("推荐之前先设昵称。大家看到的是昵称，看不到邮箱。").font(.callout).foregroundStyle(SparkTheme.inkSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                TextField("昵称（2 到 20 个字）", text: $model.nicknameDraft).textFieldStyle(.roundedBorder).autocorrectionDisabled()
                HStack {
                    Spacer()
                    Button("保存昵称") { Task { await model.saveNickname() } }.keyboardShortcut(.defaultAction)
                        .disabled(model.busy || CloudLimits.nicknameProblem(model.nicknameDraft) != nil)
                }
            } else {
                TextField("附言（可不写，最多 140 字）", text: $model.note).textFieldStyle(.roundedBorder)
                if let p = model.noteProblem { Text(p).font(.caption).foregroundStyle(.red) }
                HStack {
                    if model.mine != nil {
                        Button("撤回推荐", role: .destructive) { Task { await model.withdraw() } }.disabled(model.busy)
                    }
                    Spacer()
                    if model.busy { ProgressView().controlSize(.small) }
                    Button(model.submitTitle) { Task { await model.submit() } }.keyboardShortcut(.defaultAction)
                        .disabled(model.busy || model.noteProblem != nil)
                }
            }
            if let e = model.error { Text(e).font(.callout).foregroundStyle(.red).fixedSize(horizontal: false, vertical: true) }
            if let d = model.done { Text(d).font(.callout).foregroundStyle(SparkTheme.inkSecondary) }
            if model.loaded && !model.people.isEmpty {
                Divider()
                Text("\(model.count) 人推荐").font(.caption).foregroundStyle(SparkTheme.inkMuted)
                ScrollView {
                    VStack(alignment: .leading, spacing: 8) {
                        ForEach(Array(model.people.enumerated()), id: \.offset) { _, r in
                            VStack(alignment: .leading, spacing: 2) {
                                Text(r.mine ? r.nickname + "（我）" : r.nickname).font(.callout.weight(.medium))
                                if !r.note.isEmpty { Text(r.note).font(.callout).foregroundStyle(SparkTheme.inkSecondary).textSelection(.enabled) }
                            }
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(maxHeight: 220)
            }
        }
        .padding(16)
        .frame(width: 340)
        .task { await model.load() }
    }
}
