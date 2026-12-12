import SwiftUI
import UniformTypeIdentifiers

/// Spark Cloud 的界面（公共这一侧）：设置页的一节、登录/注册表单、底栏的云端页、读云端文章。
/// 云端文章只读：没有划线、批注、写文件的菜单项。内容不进 Vault、不进搜索、不进「最新」页。

extension CloudImage {
    /// 目标宽度（像素）：整个屏幕宽
    @MainActor static var screenWidth: Int { Int((UIScreen.main.bounds.width * UIScreen.main.scale).rounded()) }
}

private let cloudDateStyle = Date.FormatStyle(date: .abbreviated, time: .omitted).locale(Locale(identifier: "zh_CN"))

// MARK: 设置页

struct CloudSettingsCard: View {
    @Environment(\.palette) private var p
    @State private var session = CloudSession.shared
    @State private var draft = ""
    @State private var problem: String?
    @State private var sheet: CloudAuthSheet.Mode?
    @State private var confirmChange = false
    @State private var confirmLogout = false
    @State private var editNickname = false
    @State private var showExport = false
    @State private var passwordSheet: CloudPasswordSheet.Mode?

    /// 填的地址规范化以后跟已存的是不是同一个
    private var pending: Bool {
        guard case .success(let ep) = CloudAddress.normalize(draft) else { return !draft.isEmpty || session.endpoint != nil }
        return ep != session.endpoint
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Spark Cloud").font(.system(size: 13, weight: .medium)).foregroundStyle(p.ink2).padding(.leading, 4)
            VStack(alignment: .leading, spacing: 0) {
                HStack {
                    Text("服务器")
                    TextField("例如 cloud.example.com", text: $draft)
                        .multilineTextAlignment(.trailing).foregroundStyle(p.ink2)
                        .textInputAutocapitalization(.never).autocorrectionDisabled().keyboardType(.URL)
                        .submitLabel(.done).onSubmit { save() }
                        .accessibilityLabel("服务器地址")
                }
                .frame(minHeight: 48)
                if let problem {
                    Text(problem).font(.system(size: 12.5)).foregroundStyle(p.danger).padding(.bottom, 10)
                }
                if pending && !draft.isEmpty {
                    divider
                    action("保存地址") { save() }
                }
                if session.loggedIn {
                    divider
                    HStack { Text("已登录：\(session.email)").lineLimit(1); Spacer() }.frame(minHeight: 48)
                    // 注销中：昵称、N 人划过会发请求（被拒），不显示；换成注销状态和取消入口
                    let rows = CloudAccountRules.rows(loggedIn: true, closing: session.closing != nil, exporting: false)
                    if let c = session.closing {
                        divider
                        Text(c.purgeDay.isEmpty ? "账号注销中" : "账号注销中，\(CloudAccountRules.dayText(c.purgeDay)) 清除")
                            .foregroundStyle(p.danger).fixedSize(horizontal: false, vertical: true).padding(.vertical, 12)
                    }
                    // 服务器没有昵称功能、还没问到：不显示
                    if rows.others && session.nickname != .unsupported && session.nickname != .unknown {
                        divider
                        Button { editNickname = true } label: {
                            HStack {
                                Text("昵称").foregroundStyle(p.ink)
                                Spacer()
                                Text(session.nickname.name ?? "未设置").foregroundStyle(p.ink2).lineLimit(1)
                                Text(session.nickname.name == nil ? "设置" : "修改").foregroundStyle(p.accent)
                            }
                            .frame(minHeight: 48).contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                    }
                    if rows.others && session.nickname != .unsupported { CloudSocialRow() }
                    if session.tokenOnlyInMemory {
                        divider
                        Text(CloudSession.tokenOnlyInMemoryNotice).font(.system(size: 13)).foregroundStyle(p.danger).padding(.vertical, 10)
                    }
                    if let exp = session.expiresAt {
                        divider
                        HStack { Text("登录有效期到 \(exp.formatted(cloudDateStyle))").foregroundStyle(p.ink2); Spacer() }.frame(minHeight: 48)
                    }
                    divider
                    action(CloudAccountRules.exportTitle) { showExport = true }
                    if rows.close {
                        divider
                        action(CloudAccountRules.closeTitle, destructive: true) { passwordSheet = .close }
                    }
                    if rows.cancel {
                        divider
                        action(CloudAccountRules.cancelTitle) { passwordSheet = .cancel }
                    }
                    divider
                    action("退出登录", destructive: true) { confirmLogout = true }
                } else {
                    if let n = session.notice {
                        Text(n).font(.system(size: 13)).foregroundStyle(p.danger).padding(.bottom, 10)
                    }
                    divider
                    action("登录") { sheet = .login }.disabled(!ready)
                    divider
                    action("用邀请码注册") { sheet = .register }.disabled(!ready)
                }
            }
            .font(.system(size: 16))
            .padding(.horizontal, 16).padding(.vertical, 4)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(p.paper2, in: RoundedRectangle(cornerRadius: 16))
            .overlay(RoundedRectangle(cornerRadius: 16).stroke(p.rule.opacity(0.6)))
            Text("看公共内容。笔记不会自动上传，「我的」里只传你自己选的文件。忘了密码请联系管理员。")
                .font(.system(size: 12.5)).foregroundStyle(p.ink2).lineLimit(2).padding(.horizontal, 4)
        }
        .onAppear {
            session.retryKeychain()
            if draft.isEmpty { draft = session.endpoint?.id ?? "" }
        }
        .sheet(item: $sheet) { CloudAuthSheet(mode: $0) }
        .sheet(isPresented: $editNickname) { CloudNicknameSheet() }
        .sheet(isPresented: $showExport) { CloudExportSheet() }
        .sheet(item: $passwordSheet) { CloudPasswordSheet(mode: $0) }
        .task(id: session.generation) {
            await CloudAccountGate.shared.check()              // 先问是不是注销中：是就别再发会被拒的请求
            if session.closing == nil { await session.refreshAccount() }
        }
        .confirmationDialog("换了服务器地址，会退出登录并清掉云端内容的缓存，要重新登录。", isPresented: $confirmChange, titleVisibility: .visible) {
            Button("换地址", role: .destructive) { apply() }
        }
        .confirmationDialog("退出登录会清掉这台手机上云端内容的缓存。", isPresented: $confirmLogout, titleVisibility: .visible) {
            Button("退出登录", role: .destructive) { session.logout() }
        }
    }

    private var ready: Bool { session.endpoint != nil && !pending }

    private func save() {
        switch CloudAddress.normalize(draft) {
        case .failure(let e): problem = e.message
        case .success(let ep):
            problem = nil
            if ep == session.endpoint { draft = ep.id; return }
            if session.loggedIn || session.endpoint != nil { confirmChange = true } else { apply() }
        }
    }

    private func apply() {
        if let e = session.setAddress(draft) { problem = e.message; return }
        problem = nil
        draft = session.endpoint?.id ?? ""
    }

    private var divider: some View { Rectangle().fill(p.rule.opacity(0.7)).frame(height: 0.5) }

    private func action(_ title: String, destructive: Bool = false, _ run: @escaping () -> Void) -> some View {
        Button(action: run) {
            Text(title).foregroundStyle(destructive ? p.danger : p.accent)
                .frame(maxWidth: .infinity, minHeight: 48, alignment: .leading).contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }
}

/// 登录、用邀请码注册
struct CloudAuthSheet: View {
    enum Mode: String, Identifiable { case login, register; var id: String { rawValue } }
    let mode: Mode
    @Environment(\.dismiss) private var dismiss
    @Environment(\.palette) private var p
    @State private var session = CloudSession.shared
    @State private var invite = ""
    @State private var email = ""
    @State private var password = ""
    @State private var pwGuard = PasswordGuard()
    @State private var busy = false
    @State private var note: String?

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    if mode == .register {
                        TextField("邀请码", text: $invite).textInputAutocapitalization(.never).autocorrectionDisabled()
                    }
                    TextField("邮箱", text: $email).textInputAutocapitalization(.never).autocorrectionDisabled()
                        .keyboardType(.emailAddress).textContentType(.username)
                    SecureField(mode == .register ? "密码（至少 10 个字符）" : "密码", text: $password)
                        .textContentType(mode == .register ? .newPassword : .password)
                        .keyboardType(.asciiCapable)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .onChange(of: password) { old, new in
                            if let t = pwGuard.change(old: old, new: new) { password = t }
                        }
                    if pwGuard.rejected {
                        Text(PasswordInput.rejectMessage).font(.system(size: 13)).foregroundStyle(p.danger)
                    }
                } footer: {
                    Text("服务器：\(session.endpoint?.id ?? "")")
                }
                if let note { Section { Text(note).foregroundStyle(p.danger) } }
                Section {
                    Button(busy ? "请稍等…" : (mode == .login ? "登录" : "注册")) { Task { await submit() } }
                        .disabled(busy || email.isEmpty || password.isEmpty || (mode == .register && invite.isEmpty))
                }
            }
            .navigationTitle(mode == .login ? "登录" : "用邀请码注册")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .cancellationAction) { Button("取消") { dismiss() } } }
        }
    }

    private func submit() async {
        busy = true
        defer { busy = false }
        do {
            let mail = email.trimmingCharacters(in: .whitespacesAndNewlines)
            if mode == .login { try await session.login(email: mail, password: password) }
            else { try await session.register(invite: invite.trimmingCharacters(in: .whitespacesAndNewlines), email: mail, password: password) }
            password = ""
            dismiss()
        } catch is CancellationError {
        } catch {
            note = cloudMessage(error)
            password = ""   // 失败后清空密码框（邮箱留着）
        }
    }
}

// MARK: 云端页

struct CloudArticleRef: Hashable {
    let path: String
    let title: String
    let meta: String
    /// 我的（私有区）里的文件：从 /private/file 读，不取图
    var priv = false
    /// 播客单集的几份稿子（/public/latest 的 episode_files）：两份以上才给页签
    var episodeFiles: [CloudEpisodeFile] = []
}

/// 我的（私有区）的文件清单排成文件夹和文件。只有纯逻辑
struct CloudTreeNode: Identifiable, Equatable {
    let name: String
    let path: String
    var children: [CloudTreeNode]?     // nil 是文件
    var id: String { path }

    /// 路径列表（/private/tree 的 files[].path）→ 树。文件夹在前、文件在后，各按名字排
    static func build(_ paths: [String]) -> [CloudTreeNode] {
        func level(_ items: [[Substring]], prefix: String) -> [CloudTreeNode] {
            var folders: [String: [[Substring]]] = [:]
            var files: [CloudTreeNode] = []
            for parts in items {
                guard let first = parts.first else { continue }
                if parts.count == 1 { files.append(CloudTreeNode(name: String(first), path: prefix + first, children: nil)) }
                else { folders[String(first), default: []].append(Array(parts.dropFirst())) }
            }
            let dirs = folders.keys.sorted().map { CloudTreeNode(name: $0, path: prefix + $0, children: level(folders[$0]!, prefix: prefix + $0 + "/")) }
            return dirs + files.sorted { $0.name < $1.name }
        }
        return level(paths.map { $0.split(separator: "/").map { $0 } }, prefix: "")
    }

    /// GET /private/tree 的返回体 → 路径列表；格式不对返回空
    static func paths(_ body: Data) -> [String] {
        guard let o = try? JSONSerialization.jsonObject(with: body) as? [String: Any], let files = o["files"] as? [[String: Any]] else { return [] }
        return files.compactMap { $0["path"] as? String }.filter { CloudPath.valid($0) }
    }
}

/// 底栏「云端」页：Spark Cloud 的内容。没登录只有登录入口；登录后分栏
struct CloudView: View {
    @Environment(\.palette) private var p
    @State private var store = CloudStore.shared
    @State private var session = CloudSession.shared
    @State private var sheet: CloudAuthSheet.Mode?
    @State private var manageFollows = false
    @State private var mineUpload: CloudUploadTarget?   // 「我的」的两个表单挂在 List 外：行滚出屏幕会被回收
    @State private var mineTrash = false
    @State private var mineDelete: CloudMineFile?      // 要移到回收区的文件；确认框也挂在 List 外
    @AppStorage("cloud.tab") private var tabRaw = CloudKinds.defaultTab
    private var tab: String { CloudKinds.shown(tabRaw, catalog: store.catalog) }

    /// 注销中：整个云端区换成注销中页。进页先问一次 GET /account，问完才显示内容
    var body: some View {
        Group {
            if session.loggedIn && session.closing != nil {
                CloudClosingPage().navigationTitle("云端")
            } else if CloudAccountGate.shared.pending {
                ProgressView().frame(maxWidth: .infinity, maxHeight: .infinity).pageStyle().navigationTitle("云端")
            } else {
                content
            }
        }
        .task(id: session.generation) { await CloudAccountGate.shared.check() }
    }

    private var content: some View {
        List {
            if !session.loggedIn {
                loggedOut
            } else {
                SectionTabs(items: CloudKinds.tabs(store.catalog), selection: Binding(get: { tab }, set: { tabRaw = $0 }))
                    // 关注变了（latestLoaded 置 false）、推荐后（squareLoaded 置 false）、切到广场，都会重跑
                    .task(id: "\(session.generation)|\(store.latestLoaded)|\(store.squareLoaded)|\(tab == CloudKinds.square)") {
                        if !store.latestLoaded { await store.reloadLatest() }
                        if !store.catalogLoaded { await store.reloadCatalog() }
                        // 推荐按钮要知道服务器有没有昵称、广场
                        await session.refreshAccount()
                        if store.squareSupported == nil || (tab == CloudKinds.square && !store.squareLoaded) { await store.reloadSquare() }
                    }
                if tab == CloudKinds.starred { soon("星标还在做") }
                else if tab == CloudKinds.later { soon("稍后再读还在做") }
                else if tab == CloudKinds.square {
                    // 服务器回过 404：还没有广场
                    if store.squareSupported == false { soon("广场还在做") } else { squarePart }
                }
                else if tab == CloudKinds.mine { CloudMinePart(uploadFolder: $mineUpload, showTrash: $mineTrash, trashFile: $mineDelete) }
                else if let kind = CloudKinds.kind(of: tab) { kindPart(kind) }
            }
        }
        .readableColumn()
        .listStyle(.plain)
        .pageStyle()
        .navigationTitle("云端")
        .toolbar {
            if session.loggedIn {
                ToolbarItem(placement: .topBarTrailing) { Button("管理关注") { manageFollows = true } }
            }
        }
        .sheet(item: $sheet) { CloudAuthSheet(mode: $0) }
        .sheet(isPresented: $manageFollows) { CloudFollowSheet() }
        .sheet(item: $mineUpload) { CloudUploadSheet(folders: $0.folders, start: $0.folder) }
        .sheet(isPresented: $mineTrash) { CloudTrashSheet() }
        .confirmationDialog(mineDelete.map { "把「\($0.name)」移到回收区？" } ?? "", isPresented: Binding(get: { mineDelete != nil }, set: { if !$0 { mineDelete = nil } }),
                            titleVisibility: .visible, presenting: mineDelete) { f in
            Button("移到回收区", role: .destructive) { Task { await CloudMine.shared.trashFile(f.path, generation: f.generation) } }
            Button("取消", role: .cancel) {}
        } message: { _ in
            Text(CloudMineRules.trashConfirmText(CloudMine.shared.caps))
        }
        .onAppear { session.retryKeychain() }
        // 一直挂着（按状态换 if/else 会让整个 List 重建）；没登录时下拉什么也不做
        .refreshable {
            guard session.loggedIn else { return }
            await session.refreshAccount()                 // 上次没问到昵称、广场（网络错）：下拉时再问
            if tab == CloudKinds.square { await store.reloadSquare(); return }
            await store.probeSquareIfUnknown()
            await store.reloadLatest()
            await store.reloadCatalog()
        }
        .navigationDestination(for: CloudArticleRef.self) { CloudArticleView(ref: $0) }
    }

    // MARK: 没登录

    @ViewBuilder
    private var loggedOut: some View {
        if let n = session.notice { note(n, danger: true) }
        Text("登录 Spark Cloud 后看公共内容").font(.system(size: 15)).foregroundStyle(p.ink2)
            .listRowBackground(Color.clear).listRowSeparator(.hidden)
        Button("登录") { sheet = .login }.foregroundStyle(p.accent).frame(minHeight: 44)
            .listRowBackground(Color.clear).listRowSeparator(.hidden)
        Button("用邀请码注册") { sheet = .register }.foregroundStyle(p.accent).frame(minHeight: 44)
            .listRowBackground(Color.clear).listRowSeparator(.hidden)
    }

    private func soon(_ text: String) -> some View {
        Text(text).font(.system(size: 14)).foregroundStyle(p.ink2)
            .listRowBackground(Color.clear).listRowSeparator(.hidden)
    }

    // MARK: 广场：大家推荐的，按最近一次推荐排

    @ViewBuilder
    private var squarePart: some View {
        if let e = store.squareError { note(e, danger: true) }
        if store.square.isEmpty && store.squareLoaded {
            note("还没有人推荐。读到好文章，点右上角的「推荐」。")
        } else if store.square.isEmpty && store.squareError == nil {
            ProgressView().frame(maxWidth: .infinity).listRowBackground(Color.clear).listRowSeparator(.hidden)
                .task(id: session.generation) { if !store.squareLoaded { await store.reloadSquare() } }
        }
        ForEach(store.square) { item in
            PlainLink(value: CloudArticleRef(path: item.path, title: item.title, meta: item.metaLine)) {
                VStack(alignment: .leading, spacing: 3) {
                    Text(item.title).font(.heading(17)).foregroundStyle(p.ink).lineSpacing(2)
                    if !item.metaLine.isEmpty { Text(item.metaLine).font(.system(size: 13)).foregroundStyle(p.ink2) }
                    Text(item.recLine).font(.system(size: 13)).foregroundStyle(p.ink2).lineLimit(2)
                }
                .padding(.vertical, 6)
            }
            .listRowBackground(Color.clear).listRowSeparatorTint(p.rule)
            .onAppear { if item.id == store.square.last?.id { Task { await store.loadMoreSquare() } } }
        }
        if (store.squareLoading || store.squareMoreLoading) && !store.square.isEmpty { ProgressView().frame(maxWidth: .infinity).listRowBackground(Color.clear).listRowSeparator(.hidden) }
    }

    // MARK: 某一类（论文、会议、播客……）：从最新里按订阅的种类挑

    @ViewBuilder
    private func kindPart(_ kind: String) -> some View {
        let items = CloudKinds.items(store.latest, kind: kind, catalog: store.catalog)
        if store.offline { note("没连上网，显示上次看过的内容") }
        if let e = store.latestError { note(e, danger: true) }
        if items.isEmpty && store.latestLoaded && store.nextBefore == nil {
            note("这里还没有内容")
        }
        ForEach(items) { item in
            PlainLink(value: CloudArticleRef(path: item.path, title: item.title,
                                             meta: [item.subName, CloudParse.dayLabel(item.date)].filter { !$0.isEmpty }.joined(separator: " · "),
                                             episodeFiles: item.episodeFiles)) {
                VStack(alignment: .leading, spacing: 3) {
                    Text(item.title).font(.heading(17)).foregroundStyle(p.ink).lineSpacing(2)
                    Text([item.subName, CloudParse.dayLabel(item.date), item.recCount > 0 ? "\(item.recCount) 人推荐" : ""]
                        .filter { !$0.isEmpty }.joined(separator: " · "))
                        .font(.system(size: 13)).foregroundStyle(p.ink2)
                }
                .padding(.vertical, 6)
            }
            .listRowBackground(Color.clear).listRowSeparatorTint(p.rule)
            .onAppear { if item.id == items.last?.id { Task { await store.loadMore() } } }
        }
        // 这一类还不够：接着往下取，直到有或者取完
        if items.isEmpty && store.nextBefore != nil {
            ProgressView().frame(maxWidth: .infinity).listRowBackground(Color.clear).listRowSeparator(.hidden)
                .task(id: store.latest.count) { await store.loadMore() }
        }
        if store.latestLoading && !items.isEmpty { ProgressView().frame(maxWidth: .infinity).listRowBackground(Color.clear).listRowSeparator(.hidden) }
    }

    private func note(_ text: String, danger: Bool = false) -> some View {
        Text(text).font(.system(size: 13)).foregroundStyle(danger ? p.danger : p.ink2)
            .listRowBackground(Color.clear).listRowSeparator(.hidden)
    }
}

/// 「管理关注」：原来「关注」栏的内容，放在表单里
struct CloudFollowSheet: View {
    @Environment(\.palette) private var p
    @Environment(\.dismiss) private var dismiss
    @State private var store = CloudStore.shared

    var body: some View {
        NavigationStack {
            List { followPart }
                .listStyle(.plain)
                .pageStyle()
                .navigationTitle("管理关注")
                .navigationBarTitleDisplayMode(.inline)
                .toolbar { ToolbarItem(placement: .confirmationAction) { Button("完成") { dismiss() } } }
                .task { if !store.catalogLoaded { await store.reloadCatalog() } }
        }
    }

    @ViewBuilder
    private var followPart: some View {
        if let e = store.catalogError { note(e, danger: true) }
        if let n = store.followNote { note(n, danger: true) }
        if store.catalog.isEmpty && store.catalogLoaded {
            Text("服务器上还没有订阅").font(.system(size: 14)).foregroundStyle(p.ink2).listRowBackground(Color.clear).listRowSeparator(.hidden)
        }
        ForEach(store.catalog) { s in
            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 3) {
                    Text(s.name).font(.heading(17)).foregroundStyle(p.ink)
                    if s.removed { Text("已下架").font(.system(size: 13)).foregroundStyle(p.ink2) }
                    else if !s.description.isEmpty { Text(s.description).font(.system(size: 13)).foregroundStyle(p.ink2).lineLimit(2) }
                }
                Spacer(minLength: 0)
                if s.removed {
                    if s.following { Button("取消关注") { Task { await store.setFollow(s.id, on: false) } }.buttonStyle(.borderless).foregroundStyle(p.accent) }
                } else {
                    Toggle("关注 \(s.name)", isOn: Binding(get: { s.following }, set: { on in Task { await store.setFollow(s.id, on: on) } }))
                        .labelsHidden().tint(p.accent)
                }
            }
            .padding(.vertical, 6)
            .listRowBackground(Color.clear).listRowSeparatorTint(p.rule)
        }
    }

    private func note(_ text: String, danger: Bool = false) -> some View {
        Text(text).font(.system(size: 13)).foregroundStyle(danger ? p.danger : p.ink2)
            .listRowBackground(Color.clear).listRowSeparator(.hidden)
    }
}

/// 「我的」栏：私有区的文件夹和文件。清单、文件只用 GET 读；上传（只新建）和回收区走 CloudMine（v0.4）。
/// 入口按 GET /private/usage 显示：upload_types 决定能传哪些类型，有 trash 才有回收区
struct CloudMinePart: View {
    @Environment(\.palette) private var p
    @State private var session = CloudSession.shared
    @State private var mine = CloudMine.shared
    @State private var paths: [String] = []
    @State private var nodes: [CloudTreeNode] = []
    @State private var loaded = false
    @State private var error: String?
    @Binding var uploadFolder: CloudUploadTarget?
    @Binding var showTrash: Bool
    @Binding var trashFile: CloudMineFile?

    var body: some View {
        Group {
            if let caps = mine.caps {
                HStack(spacing: 20) {
                    Button { uploadFolder = CloudUploadTarget(folder: nil, folders: CloudMineRules.folders(fromFiles: paths)) } label: { Label("上传", systemImage: "square.and.arrow.up") }
                    if caps.trashDays != nil {
                        Button { showTrash = true } label: { Label("回收区", systemImage: "trash") }
                    }
                    Spacer()
                }
                .buttonStyle(.borderless).font(.system(size: 15)).foregroundStyle(p.accent).frame(minHeight: 44)
            }
            // 第一次还没取回来也要有一行（List 里没有行，.task 就挂不上，永远不取）
            if !loaded && error == nil { ProgressView().frame(maxWidth: .infinity) }
            if let error { Text(error).font(.system(size: 13)).foregroundStyle(p.danger) }
            if let notice = mine.notice { Text(notice).font(.system(size: 13)).foregroundStyle(p.danger) }
            if let d = mine.deleting { Text("正在移到回收区：" + (d as NSString).lastPathComponent).font(.system(size: 13)).foregroundStyle(p.ink2) }
            if loaded && nodes.isEmpty && error == nil {
                Text("这里还没有内容").font(.system(size: 13)).foregroundStyle(p.ink2)
            }
            CloudTreeRows(nodes: nodes, canUpload: mine.caps != nil, canTrash: true,
                          uploadHere: { uploadFolder = CloudUploadTarget(folder: $0, folders: CloudMineRules.folders(fromFiles: paths)) },
                          trashHere: { mine.notice = nil; trashFile = CloudMineFile(path: $0, generation: CloudSession.shared.generation) })
        }
        .listRowBackground(Color.clear).listRowSeparator(.hidden)
        .task(id: "\(session.generation)|\(mine.treeVersion)") { await load() }
    }

    private func load() async {
        do {
            let r = try await session.authed { try CloudRequest.make($0, method: "GET", path: "/private/tree", token: $1) }
            paths = CloudTreeNode.paths(r.body)
            nodes = CloudTreeNode.build(paths)
            mine.rememberTree(r.body)   // 每个文件的 sha：移到回收区时要带
            error = nil
            loaded = true
            await mine.loadCaps()       // 用量：决定上传、回收区入口
        } catch is CancellationError {
        } catch {
            self.error = cloudMessage(error)
        }
    }
}

/// 要移到回收区的文件
struct CloudMineFile: Identifiable {
    let path: String
    let generation: Int   // 点「移到回收区…」时的账号
    var id: String { path }
    var name: String { (path as NSString).lastPathComponent }
}

/// 上传表单打开时选好的文件夹（从文件夹上长按进来）；nil 用默认的
struct CloudUploadTarget: Identifiable {
    let folder: String?
    let folders: [String]   // 打开时的文件夹清单
    var id: String { folder ?? "" }
}

/// 一层文件夹和文件；文件夹点开再往下（DisclosureGroup），长按文件夹能「上传到这里」
struct CloudTreeRows: View {
    let nodes: [CloudTreeNode]
    var canUpload = false
    var canTrash = false
    var uploadHere: (String) -> Void = { _ in }
    var trashHere: (String) -> Void = { _ in }
    @Environment(\.palette) private var p

    var body: some View {
        ForEach(nodes) { n in
            if let kids = n.children {
                DisclosureGroup {
                    CloudTreeRows(nodes: kids, canUpload: canUpload, canTrash: canTrash, uploadHere: uploadHere, trashHere: trashHere)
                } label: {
                    Label(n.name, systemImage: "folder").font(.system(size: 16)).foregroundStyle(p.ink)
                        .contextMenu {
                            if canUpload && CloudMineRules.destination(folder: n.path, name: "x.md") != nil {
                                Button { uploadHere(n.path) } label: { Label("上传到这里…", systemImage: "square.and.arrow.up") }
                            }
                        }
                }
                .tint(p.ink2)
                .listRowBackground(Color.clear).listRowSeparatorTint(p.rule)
            } else {
                PlainLink(value: CloudArticleRef(path: n.path, title: (n.name as NSString).deletingPathExtension, meta: "我的", priv: true)) {
                    Label(n.name, systemImage: CloudMineRules.symbol(n.path)).font(.system(size: 16)).foregroundStyle(p.ink).padding(.vertical, 4)
                }
                .contextMenu {
                    if canTrash && CloudMineRules.canTrash(n.path) {
                        Button(role: .destructive) { trashHere(n.path) } label: { Label("移到回收区…", systemImage: "trash") }
                    }
                }
                .listRowBackground(Color.clear).listRowSeparatorTint(p.rule)
            }
        }
    }
}

/// 上传到「我的」：选文件夹，再选文件。只新建，同名的不覆盖
struct CloudUploadSheet: View {
    let folders: [String]
    let start: String?
    @Environment(\.dismiss) private var dismiss
    @Environment(\.palette) private var p
    @State private var mine = CloudMine.shared
    @State private var folder = ""
    @State private var picking = false
    @State private var openedGen = CloudSession.shared.generation   // 表单打开时的账号

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    Picker("传到", selection: $folder) {
                        ForEach(folders, id: \.self) { Text(String($0.dropFirst(CloudMineRules.root.count + 1))).tag($0) }
                    }
                } footer: {
                    if let caps = mine.caps {
                        Text(CloudMineRules.typesSummary(caps))
                    }
                }
                Section {
                    Button("选文件…") { picking = true }.disabled(mine.uploading || folder.isEmpty)
                    if let step = mine.uploadStep { HStack { ProgressView(); Text(step).font(.system(size: 14)).foregroundStyle(p.ink2) } }
                    ForEach(Array(mine.uploadLog.enumerated()), id: \.offset) { Text($0.element).font(.system(size: 14)).foregroundStyle(p.ink2) }
                }
            }
            .navigationTitle("上传到我的").navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("完成") { dismiss() }.disabled(mine.uploading) } }
            .fileImporter(isPresented: $picking, allowedContentTypes: CloudMineUI.types(mine.caps), allowsMultipleSelection: true) { r in
                guard case .success(let urls) = r, !urls.isEmpty else { return }
                let target = folder
                Task { await mine.upload(urls, to: target, generation: openedGen) }
            }
        }
        .interactiveDismissDisabled(mine.uploading)
        .onAppear { if folder.isEmpty { folder = start.flatMap { folders.contains($0) ? $0 : nil } ?? CloudMineUI.defaultFolder(folders) } }
    }
}

/// 回收区：恢复、彻底删除。彻底删除前要确认
struct CloudTrashSheet: View {
    @Environment(\.dismiss) private var dismiss
    @Environment(\.palette) private var p
    @State private var mine = CloudMine.shared
    @State private var confirm: CloudTrashItem?
    @State private var note: String?

    var body: some View {
        NavigationStack {
            List {
                Section {
                    if let e = mine.trashError { Text(e).foregroundStyle(p.danger) }
                    if let note { Text(note).foregroundStyle(p.danger) }
                    if !mine.trashLoaded && mine.trashError == nil { ProgressView().frame(maxWidth: .infinity) }
                    if mine.trashLoaded && mine.trash.isEmpty { Text("回收区是空的").foregroundStyle(p.ink2) }
                    ForEach(mine.trash) { item in
                        VStack(alignment: .leading, spacing: 4) {
                            Text(item.name).font(.system(size: 16)).foregroundStyle(p.ink)
                            Text(CloudMineUI.trashLine(item)).font(.system(size: 13)).foregroundStyle(p.ink2)
                            HStack(spacing: 20) {
                                if item.restorable {
                                    Button("恢复") { run { await mine.restore(item) } }
                                }
                                Button("彻底删除", role: .destructive) { confirm = item }
                                if mine.trashBusy == item.id { ProgressView() }
                            }
                            .buttonStyle(.borderless).font(.system(size: 15)).disabled(mine.trashBusy != nil)
                        }
                        .padding(.vertical, 4)
                    }
                    if mine.trashTruncated { Text("只列出了最近的 5000 个").font(.system(size: 13)).foregroundStyle(p.ink2) }
                } footer: {
                    if let d = mine.caps?.trashDays { Text("删掉的文件在这里放 \(d) 天，\(d) 天后自动清除。") }
                }
            }
            .navigationTitle("回收区").navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("完成") { dismiss() } } }
            .refreshable { await mine.loadTrash() }
            .task { await mine.loadTrash() }
            .confirmationDialog("彻底删除「\(confirm?.name ?? "")」？", isPresented: Binding(get: { confirm != nil }, set: { if !$0 { confirm = nil } }),
                                titleVisibility: .visible, presenting: confirm) { item in
                Button("彻底删除", role: .destructive) { run { await mine.purge(item) } }
                Button("取消", role: .cancel) {}
            } message: { _ in Text("彻底删除后不能恢复。") }
        }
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

// MARK: 读云端文章

/// 只读。正文来自 GET /public/file；图片按文章所在的文件夹拼成公共库路径再取（CloudPath.imagePath）；外链图不取
struct CloudArticleView: View {
    let ref: CloudArticleRef
    @Environment(\.palette) private var p
    @State private var blocks: [MDBlock] = []
    @State private var error: String?
    @State private var cached = false
    @State private var loaded = false
    @State private var session = CloudSession.shared
    @State private var store = CloudStore.shared
    @State private var gen0 = CloudSession.shared.generation
    @State private var recommending = false
    /// 播客单集正在读的那份稿子；nil 是条目的主文件（ref.path）。推荐始终推主文件
    @State private var reading: String?
    @State private var pageWidth: CGFloat = 0
    /// 公共文章的笔记（「我的」里的文件没有）。取不到时 nil 或 available == false，界面不显示笔记
    @State private var notes: CloudNotesModel?
    @State private var raw = ""
    @State private var mathy = false
    @State private var showNotes = false
    @State private var jumpRow: Int?
    @State private var toast: (id: UUID, text: String)?
    @Environment(\.dismiss) private var dismiss

    /// 能划线、批注：公共文章、取到了笔记、不是带公式的（整篇交给网页排，选不了字）
    private var noting: Bool { !ref.priv && notes?.available == true && !mathy }

    private var files: [CloudEpisodeFile] { ref.priv || ref.episodeFiles.count < 2 ? [] : ref.episodeFiles }
    private var current: String { reading ?? ref.path }

    var body: some View {
        ScrollViewReader { proxy in articleScroll.onChange(of: jumpRow) { _, row in
            guard let row else { return }
            withMotion { proxy.scrollTo(row, anchor: .top) }
            jumpRow = nil
        } }
        .onGeometryChange(for: CGFloat.self) { $0.size.width } action: { pageWidth = $0 }
        .readableColumn()
        .pageStyle()
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            // 播客单集：小结、整理稿、文字记录切换，跟书架里读单集一样放在导航栏正中
            if !files.isEmpty { ToolbarItem(placement: .principal) { tabPicker } }
            // 公共库的条目才能推荐；「我的」里的不行
            if !ref.priv && store.canRecommend {
                ToolbarItem(placement: .topBarTrailing) {
                    Button { recommending = true } label: { Label("推荐", systemImage: "heart") }
                }
            }
            if !ref.priv, let notes, notes.available {
                ToolbarItem(placement: .topBarTrailing) {
                    Button { showNotes = true } label: { Label("笔记", systemImage: "note.text") }
                }
            }
        }
        .sheet(isPresented: $recommending) { CloudRecommendSheet(path: ref.path, title: ref.title) }
        .sheet(isPresented: $showNotes) {
            if let notes { CloudNotesSheet(model: notes) { quote in showNotes = false; scrollTo(quote) } }
        }
        .sheet(item: Binding(get: { notes?.draft }, set: { notes?.draft = $0 })) { d in
            if let notes { CloudNoteEditor(model: notes, draft: d) }
        }
        .task(id: current) { gen0 = session.generation; await load() }
        .onChange(of: notes?.version) { _, _ in rebuild() }
        // 退出登录、换服务器、登录过期：这一篇是旧服务器的内容，清空并退回上一页
        .onChange(of: session.generation) { _, now in
            if now != gen0 { blocks = []; loaded = false; error = nil; notes = nil; raw = ""; dismiss() }
        }
    }

    private var articleScroll: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                Text(ref.title).font(.heading(24)).foregroundStyle(p.ink)
                if !ref.meta.isEmpty { Text(ref.meta).font(.system(size: 13)).foregroundStyle(p.ink2) }
                if cached { Text("没连上网，显示上次看过的内容").font(.system(size: 13)).foregroundStyle(p.ink2) }
                if let error {
                    Text(error).foregroundStyle(error.hasPrefix(CloudMineRules.notOpenableText) ? p.ink2 : p.danger)
                } else if !loaded {
                    ProgressView()
                } else {
                    MarkdownView(blocks: blocks)
                        .environment(\.mdCloud, noting ? cloudHooks : nil)
                        .environment(\.mdOfflineOnly, true)      // 外链图不取，公式网页不联网
                        .environment(\.mdCloudImage, { [path = current, priv = ref.priv] src in
                            guard !priv, let full = CloudPath.imagePath(article: path, src: src) else { return nil }
                            return await CloudStore.shared.image(full)
                        })
                }
            }
            .padding(.horizontal, 20).padding(.vertical, 16)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .overlay(alignment: .bottom) {
            if let t = toast {
                Text(verbatim: t.text)
                    .font(.system(size: 15)).foregroundStyle(p.ink)
                    .padding(.horizontal, 16).padding(.vertical, 10)
                    .background(p.paper2, in: Capsule())
                    .overlay(Capsule().stroke(p.rule))
                    .padding(.bottom, 16)
                    .onTapGesture { toast = nil }
                    .task(id: t.id) { try? await Task.sleep(for: .seconds(2.5)); if toast?.id == t.id { toast = nil } }
                    .accessibilityAddTraits(.isStaticText)
            }
        }
        .onChange(of: notes?.quickError) { _, m in if let m { toast = (UUID(), m); notes?.quickError = nil } }
    }

    /// 选字后的操作。笔记模型在 noting 时才有
    private var cloudHooks: MDCloud? {
        guard let notes else { return nil }
        return MDCloud(
            highlight: { q, b in Task { await notes.highlight(quote: q, before: b) } },
            annotate: { q, b in notes.draft = CloudNoteDraft(mode: .newNote(quote: q, before: b)) },
            people: { n in toast = (UUID(), "\(n) 人划过") })
    }

    /// 回到笔记在文章里的位置：按选中那段字的开头找第一块；找不到不处理
    private func scrollTo(_ quote: String) {
        let first = quote.split(whereSeparator: \.isNewline).first.map(String.init) ?? quote
        guard let i = DocNotes.blockIndex(of: first, in: blocks) else { return }
        let row = MarkdownView.rowStart(i, blocks, grouped: noting)
        Task { try? await Task.sleep(for: .milliseconds(350)); jumpRow = row }
    }

    /// 我的里的一个文件：GET /private/file，不缓存
    private func privateText(_ path: String) async throws -> (text: String, fromCache: Bool) {
        guard CloudPath.valid(path) else { throw CloudError.api(status: 400, code: "bad_path", message: "", retryAfter: nil) }
        let r = try await session.authed { try CloudRequest.make($0, method: "GET", path: "/private/file", query: [("path", path)], token: $1, accept: "text/markdown, */*") }
        return (String(decoding: r.body, as: UTF8.self), false)
    }

    private func load() async {
        // 「我的」里的图片、PDF 等：不取、不当正文解析，只写一句话
        if ref.priv && !CloudMineRules.isMarkdown(ref.path) {
            error = CloudMineRules.notOpenableText + "：" + (ref.path as NSString).lastPathComponent
            return
        }
        let path = current
        do {
            let r = ref.priv ? try await privateText(path) : try await CloudStore.shared.article(path)
            guard path == current else { return }
            raw = r.text
            notes = nil
            rebuild()
            cached = r.fromCache
            error = nil
            loaded = true
            // 公共库的条目取笔记（划线、批注、N 人划过）。取不到静默：不显示笔记区
            if !ref.priv, !r.fromCache {
                let m = CloudNotesModel(path: path)
                await m.load(md: r.text)
                guard path == current else { return }
                notes = m
            }
        } catch is CancellationError {
        } catch {
            // 旧请求晚于新请求报错：不覆盖新页签的状态
            guard path == current else { return }
            self.error = cloudMessage(error)
        }
    }

    /// 按原文和笔记排出正文：有标记就用带记号的源文本，没有就是原文。带公式的整篇交给网页排，不画标记
    private func rebuild() {
        let plain = Markdown.stripPreamble(Markdown.parse(raw))
        mathy = MathHTML.hasMath(plain)
        var b = plain
        if !ref.priv, !mathy, let src = notes?.markedSource(), let base = notes?.source {
            // 记号可能改了块的结构（例如行首的列表序号变成了段落）：去掉记号后跟原文排出来的不一样，就不标
            let marked = Markdown.stripPreamble(Markdown.parse(src))
            if CloudNoteSentinel.stripAll(marked) == Markdown.stripPreamble(Markdown.parse(base)) { b = CloudNoteSentinel.clean(marked) }
        }
        blocks = ref.priv ? b : Self.noteBody(b)     // 公共库的文章都去掉点不开的整理稿、文字记录（服务端没给页签时也一样）
    }

    /// 稿子页签：跟 ReaderShell.tabPicker 一样，窄屏（Duo 合上、SE）用 CompactTabs，别的用系统分段控件
    @ViewBuilder
    private var tabPicker: some View {
        let tabs = files.compactMap { ReaderTab(rawValue: $0.role.rawValue) }
        let sel = Binding<ReaderTab>(
            get: { files.first(where: { $0.path == current }).flatMap { ReaderTab(rawValue: $0.role.rawValue) } ?? .note },
            set: { t in
                guard let f = files.first(where: { $0.role.rawValue == t.rawValue }), f.path != current else { return }
                blocks = []; loaded = false; error = nil; cached = false; notes = nil
                reading = f.path
            })
        if pageWidth > 0 && pageWidth < 390 {
            CompactTabs(tabs: tabs, selection: sel)
        } else {
            Picker("稿子", selection: sel) {
                ForEach(tabs, id: \.self) { Text($0.label).tag($0) }
            }
            .pickerStyle(.segmented)
            .fixedSize()
        }
    }

    /// 有页签时，小结文末「[整理稿](<../speech/…>) · [完整文字记录](<../transcripts/…>) · [原链接](…)」那行：
    /// 前两个上面切换就是（手机上也点不开），只留原链接；没有原链接就连分隔线一起去掉
    static func noteBody(_ blocks: [MDBlock]) -> [MDBlock] {
        var out: [MDBlock] = []
        var i = 0
        while i < blocks.count {
            if case .rule = blocks[i], i + 1 < blocks.count, case .paragraph(let next) = blocks[i + 1],
               next.contains("](<../") || next.contains("](../") {
                if let r = next.range(of: #"\[原链接\]\(https?://[^)\s]+\)"#, options: .regularExpression) {
                    out.append(blocks[i]); out.append(.paragraph(String(next[r])))
                }
                i += 2; continue
            }
            out.append(blocks[i]); i += 1
        }
        return out
    }
}

// MARK: 昵称、推荐

/// 设、改昵称（设置页「昵称」一行）
struct CloudNicknameSheet: View {
    @Environment(\.dismiss) private var dismiss
    @Environment(\.palette) private var p
    @State private var session = CloudSession.shared
    @State private var draft = ""
    @State private var busy = false
    @State private var error: String?

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    TextField("昵称", text: $draft).autocorrectionDisabled().submitLabel(.done).onSubmit { Task { await save() } }
                } footer: {
                    Text("推荐到广场时，大家看到的是昵称，看不到邮箱。2 到 20 个字，设了不能清空，24 小时最多改 3 次。")
                }
                if let error { Section { Text(error).foregroundStyle(p.danger) } }
            }
            .navigationTitle(session.nickname.name == nil ? "设置昵称" : "修改昵称")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("取消") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button(busy ? "请稍等…" : "保存") { Task { await save() } }
                        .disabled(busy || CloudLimits.nicknameProblem(draft) != nil)
                }
            }
            .onAppear { if draft.isEmpty { draft = session.nickname.name ?? "" } }
        }
        .presentationDetents([.medium])
    }

    private func save() async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        do { try await session.setNickname(draft); error = nil; dismiss() } catch is CancellationError {} catch { self.error = cloudMessage(error) }
    }
}

/// 阅读页右上角「推荐」：列出推荐的人，写附言、推荐或撤回。没昵称先设昵称
/// 把自己的一篇剪藏推荐到广场：去掉划线、批注、读后感，带上正文里的图（CloudClipShareModel）
struct CloudClipShareSheet: View {
    @State private var model: CloudClipShareModel
    @Environment(\.dismiss) private var dismiss
    @Environment(\.palette) private var p

    init(title: String, text: String, loadImage: @escaping (String) async -> Data?) {
        _model = State(initialValue: CloudClipShareModel(title: title, text: text, loadImage: loadImage))
    }

    /// 阅读页「更多」里放不放「推荐到广场」：登录了云端、服务器没说不支持，不是占位剪藏
    static func allowed(text: String) -> Bool {
        CloudSession.shared.endpoint != nil && CloudStore.shared.squareSupported != false
            && CloudSession.shared.nickname != .unsupported && !CloudShare.isStub(text)
    }

    var body: some View {
        NavigationStack {
            Form {
                Section { Text(model.title).foregroundStyle(p.ink2).lineLimit(2) }
                if let e = model.problem {
                    Section { Text(e).foregroundStyle(p.danger) }
                } else if !model.ready {
                    Section { ProgressView().frame(maxWidth: .infinity) }
                } else if model.unsupported {
                    Section { Text("这台服务器还不能推荐剪藏").foregroundStyle(p.ink2) }
                } else if model.done {
                    Section {
                        Text("已推荐到广场").foregroundStyle(p.ink2)
                        if let l = model.leftOut { Text(l).foregroundStyle(p.ink2) }
                    }
                } else if model.needsNickname {
                    Section {
                        TextField("昵称（2 到 20 个字）", text: $model.nicknameDraft).autocorrectionDisabled()
                        Button(model.busy ? "请稍等…" : "保存昵称") { Task { await model.saveNickname() } }
                            .disabled(model.busy || CloudLimits.nicknameProblem(model.nicknameDraft) != nil)
                    } footer: { Text("推荐之前先设昵称。大家看到的是昵称，看不到邮箱。") }
                } else {
                    Section {
                        TextField("附言（可不写，最多 140 字）", text: $model.note).disabled(model.noteLocked)
                        if let e = model.noteProblem { Text(e).foregroundStyle(p.danger) }
                        Button(model.busy ? (model.step ?? "请稍等…") : model.submitTitle) { Task { await model.submit() } }
                            .disabled(model.busy || model.noteProblem != nil)
                        if let l = model.leftOut { Text(l).foregroundStyle(p.ink2) }
                    } footer: {
                        Text("放进广场的是去掉划线、批注、读后感以后的正文和图片，大家都能看到。推荐人显示昵称。")
                    }
                }
                if let e = model.error { Section { Text(e).foregroundStyle(p.danger) } }
            }
            .navigationTitle("推荐到广场")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("完成") { dismiss() }.disabled(model.busy) } }
            .interactiveDismissDisabled(model.busy)
            .task { await model.load() }
        }
    }
}

struct CloudRecommendSheet: View {
    let title: String
    @State private var model: CloudRecommendModel
    @Environment(\.dismiss) private var dismiss
    @Environment(\.palette) private var p

    init(path: String, title: String) {
        self.title = title
        _model = State(initialValue: CloudRecommendModel(path: path))
    }

    var body: some View {
        NavigationStack {
            Form {
                Section { Text(title).foregroundStyle(p.ink2).lineLimit(2) }
                if model.loadFailed {
                    Section { Button("重试") { Task { await model.load() } } }
                } else if !model.loaded {
                    Section { ProgressView().frame(maxWidth: .infinity) }
                } else if model.needsNickname {
                    Section {
                        TextField("昵称（2 到 20 个字）", text: $model.nicknameDraft).autocorrectionDisabled()
                        Button(model.busy ? "请稍等…" : "保存昵称") { Task { await model.saveNickname() } }
                            .disabled(model.busy || CloudLimits.nicknameProblem(model.nicknameDraft) != nil)
                    } footer: { Text("推荐之前先设昵称。大家看到的是昵称，看不到邮箱。") }
                } else {
                    Section {
                        TextField("附言（可不写，最多 140 字）", text: $model.note)
                        if let e = model.noteProblem { Text(e).foregroundStyle(p.danger) }
                        Button(model.busy ? "请稍等…" : model.submitTitle) { Task { await model.submit() } }
                            .disabled(model.busy || model.noteProblem != nil)
                        if model.mine != nil {
                            Button("撤回推荐", role: .destructive) { Task { await model.withdraw() } }.disabled(model.busy)
                        }
                    }
                }
                if let e = model.error { Section { Text(e).foregroundStyle(p.danger) } }
                if let d = model.done { Section { Text(d).foregroundStyle(p.ink2) } }
                if model.loaded && !model.people.isEmpty {
                    Section("\(model.count) 人推荐") {
                        ForEach(Array(model.people.enumerated()), id: \.offset) { _, r in
                            VStack(alignment: .leading, spacing: 2) {
                                Text(r.mine ? r.nickname + "（我）" : r.nickname).font(.system(size: 15, weight: .medium))
                                if !r.note.isEmpty { Text(r.note).font(.system(size: 14)).foregroundStyle(p.ink2) }
                            }
                        }
                    }
                }
            }
            .navigationTitle("推荐到广场")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("完成") { dismiss() } } }
            .task { await model.load() }
        }
    }
}
