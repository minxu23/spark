import SwiftUI

/// Spark Cloud 的界面（公共这一侧）：设置页的一节、登录/注册表单、书架的云端页签、读云端文章。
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

// MARK: 书架的云端页签

struct CloudArticleRef: Hashable {
    let path: String
    let title: String
    let meta: String
}

/// 书架的「云端」页签内容（放在书架那个 List 里）：两小块，「最新」和「关注」
struct CloudShelf: View {
    @Environment(\.palette) private var p
    @State private var store = CloudStore.shared
    @State private var session = CloudSession.shared
    @State private var part = 0

    var body: some View {
        if !session.loggedIn {
            Text(session.notice ?? "还没登录，去设置里登录 Spark Cloud").font(.system(size: 14)).foregroundStyle(p.danger)
                .listRowBackground(Color.clear).listRowSeparator(.hidden)
        } else {
            Picker("云端", selection: $part) {
                Text("最新").tag(0)
                Text("关注").tag(1)
            }
            .pickerStyle(.segmented)
            .listRowBackground(Color.clear).listRowSeparator(.hidden)
            .task(id: "\(session.generation)|\(store.latestLoaded)") {      // 关注变了（latestLoaded 置 false）也会重取
                if !store.latestLoaded { await store.reloadLatest() }
                if !store.catalogLoaded { await store.reloadCatalog() }
            }
            if part == 0 { latestPart } else { followPart }
        }
    }

    // MARK: 我的最新

    @ViewBuilder
    private var latestPart: some View {
        if store.offline {
            note("没连上网，显示上次看过的内容")
        }
        if let e = store.latestError { note(e, danger: true) }
        if store.latest.isEmpty && store.latestLoaded {
            let noFollows = store.catalogLoaded && !store.catalog.contains { $0.following }
            Text(noFollows ? "还没有关注的订阅，去「关注」里打开几个" : "关注的订阅还没有新内容")
                .font(.system(size: 14)).foregroundStyle(p.ink2)
                .listRowBackground(Color.clear).listRowSeparator(.hidden)
        }
        ForEach(store.latest) { item in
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
            .onAppear { if item.id == store.latest.last?.id { Task { await store.loadMore() } } }
        }
        if store.latestLoading { ProgressView().frame(maxWidth: .infinity).listRowBackground(Color.clear).listRowSeparator(.hidden) }
    }

    // MARK: 关注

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
                        .environment(\.mdCloudImage, { [path = ref.path] src in
                            guard let full = CloudPath.imagePath(article: path, src: src) else { return nil }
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

    private func load() async {
        do {
            let r = try await CloudStore.shared.article(ref.path)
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
