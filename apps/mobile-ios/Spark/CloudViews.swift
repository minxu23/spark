import SwiftUI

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
                    if let exp = session.expiresAt {
                        divider
                        HStack { Text("登录有效期到 \(exp.formatted(cloudDateStyle))").foregroundStyle(p.ink2); Spacer() }.frame(minHeight: 48)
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
            Text("只读公共内容，不会上传你的笔记。忘了密码请联系管理员。")
                .font(.system(size: 12.5)).foregroundStyle(p.ink2).lineLimit(2).padding(.horizontal, 4)
        }
        .onAppear {
            session.retryKeychain()
            if draft.isEmpty { draft = session.endpoint?.id ?? "" }
        }
        .sheet(item: $sheet) { CloudAuthSheet(mode: $0) }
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
    @AppStorage("cloud.tab") private var tabRaw = CloudKinds.defaultTab
    private var tab: String { CloudKinds.shown(tabRaw, catalog: store.catalog) }

    var body: some View {
        List {
            if !session.loggedIn {
                loggedOut
            } else {
                SectionTabs(items: CloudKinds.tabs(store.catalog), selection: Binding(get: { tab }, set: { tabRaw = $0 }))
                    .task(id: "\(session.generation)|\(store.latestLoaded)") {      // 关注变了（latestLoaded 置 false）也会重取
                        if !store.latestLoaded { await store.reloadLatest() }
                        if !store.catalogLoaded { await store.reloadCatalog() }
                    }
                if tab == CloudKinds.starred { soon("星标还在做") }
                else if tab == CloudKinds.later { soon("稍后再读还在做") }
                else if tab == CloudKinds.square { soon("广场还在做") }
                else if tab == CloudKinds.mine { CloudMinePart() }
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
        .onAppear { session.retryKeychain() }
        // 一直挂着（按状态换 if/else 会让整个 List 重建）；没登录时下拉什么也不做
        .refreshable {
            guard session.loggedIn else { return }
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
                                             meta: [item.subName, CloudParse.dayLabel(item.date)].filter { !$0.isEmpty }.joined(separator: " · "))) {
                VStack(alignment: .leading, spacing: 3) {
                    Text(item.title).font(.heading(17)).foregroundStyle(p.ink).lineSpacing(2)
                    Text([item.subName, CloudParse.dayLabel(item.date)].filter { !$0.isEmpty }.joined(separator: " · "))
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

/// 「我的」栏：私有区的文件夹和文件，只读（只有 GET，不写、不删、不传）
struct CloudMinePart: View {
    @Environment(\.palette) private var p
    @State private var session = CloudSession.shared
    @State private var nodes: [CloudTreeNode] = []
    @State private var loaded = false
    @State private var error: String?

    var body: some View {
        Group {
            // 第一次还没取回来也要有一行（List 里没有行，.task 就挂不上，永远不取）
            if !loaded && error == nil { ProgressView().frame(maxWidth: .infinity) }
            if let error { Text(error).font(.system(size: 13)).foregroundStyle(p.danger) }
            if loaded && nodes.isEmpty && error == nil {
                Text("这里还没有内容").font(.system(size: 13)).foregroundStyle(p.ink2)
            }
            CloudTreeRows(nodes: nodes)
        }
        .listRowBackground(Color.clear).listRowSeparator(.hidden)
        .task(id: session.generation) { await load() }
    }

    private func load() async {
        do {
            let r = try await session.authed { try CloudRequest.make($0, method: "GET", path: "/private/tree", token: $1) }
            nodes = CloudTreeNode.build(CloudTreeNode.paths(r.body))
            error = nil
            loaded = true
        } catch is CancellationError {
        } catch {
            self.error = cloudMessage(error)
        }
    }
}

/// 一层文件夹和文件；文件夹点开再往下（DisclosureGroup）
struct CloudTreeRows: View {
    let nodes: [CloudTreeNode]
    @Environment(\.palette) private var p

    var body: some View {
        ForEach(nodes) { n in
            if let kids = n.children {
                DisclosureGroup {
                    CloudTreeRows(nodes: kids)
                } label: {
                    Label(n.name, systemImage: "folder").font(.system(size: 16)).foregroundStyle(p.ink)
                }
                .tint(p.ink2)
                .listRowBackground(Color.clear).listRowSeparatorTint(p.rule)
            } else {
                PlainLink(value: CloudArticleRef(path: n.path, title: (n.name as NSString).deletingPathExtension, meta: "我的", priv: true)) {
                    Label(n.name, systemImage: "doc.text").font(.system(size: 16)).foregroundStyle(p.ink).padding(.vertical, 4)
                }
                .listRowBackground(Color.clear).listRowSeparatorTint(p.rule)
            }
        }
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
    @State private var gen0 = CloudSession.shared.generation
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                Text(ref.title).font(.heading(24)).foregroundStyle(p.ink)
                if !ref.meta.isEmpty { Text(ref.meta).font(.system(size: 13)).foregroundStyle(p.ink2) }
                if cached { Text("没连上网，显示上次看过的内容").font(.system(size: 13)).foregroundStyle(p.ink2) }
                if let error {
                    Text(error).foregroundStyle(p.danger)
                } else if !loaded {
                    ProgressView()
                } else {
                    MarkdownView(blocks: blocks)
                        .environment(\.mdOfflineOnly, true)      // 外链图不取，公式网页不联网
                        .environment(\.mdCloudImage, { [path = ref.path, priv = ref.priv] src in
                            guard !priv, let full = CloudPath.imagePath(article: path, src: src) else { return nil }
                            return await CloudStore.shared.image(full)
                        })
                }
            }
            .padding(.horizontal, 20).padding(.vertical, 16)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .readableColumn()
        .pageStyle()
        .navigationBarTitleDisplayMode(.inline)
        .task(id: ref.path) { gen0 = session.generation; await load() }
        // 退出登录、换服务器、登录过期：这一篇是旧服务器的内容，清空并退回上一页
        .onChange(of: session.generation) { _, now in
            if now != gen0 { blocks = []; loaded = false; error = nil; dismiss() }
        }
    }

    /// 我的里的一个文件：GET /private/file，不缓存
    private func privateText(_ path: String) async throws -> (text: String, fromCache: Bool) {
        guard CloudPath.valid(path) else { throw CloudError.api(status: 400, code: "bad_path", message: "", retryAfter: nil) }
        let r = try await session.authed { try CloudRequest.make($0, method: "GET", path: "/private/file", query: [("path", path)], token: $1, accept: "text/markdown, */*") }
        return (String(decoding: r.body, as: UTF8.self), false)
    }

    private func load() async {
        do {
            let r = ref.priv ? try await privateText(ref.path) : try await CloudStore.shared.article(ref.path)
            blocks = Markdown.stripPreamble(Markdown.parse(r.text))
            cached = r.fromCache
            error = nil
            loaded = true
        } catch is CancellationError {
        } catch {
            self.error = cloudMessage(error)
        }
    }
}
