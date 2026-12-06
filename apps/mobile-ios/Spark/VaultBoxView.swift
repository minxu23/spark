import SwiftUI

/// 书架「保险箱」页签的内容，也是单独一页（VaultBoxView）的内容（docs/方案-保险箱.md §4）：没解锁时是解锁界面，解锁后列出各篇标题，点开只读。
/// 解出来的文字只在内存里（VaultBoxSession、这一屏的 @State），不写笔记库、不进缓存。
/// App 不在前台（切到后台、多任务界面）时整页盖上，系统截的多任务缩略图里没有明文。
struct VaultBoxView: View {
    @Environment(Vault.self) private var vault
    @Environment(\.scenePhase) private var phase
    @State private var box = VaultBoxSession.shared

    var body: some View {
        List { VaultBoxContent() }
        .readableColumn()
        .listStyle(.plain)
        .pageStyle()
        .navigationTitle("保险箱")
        .toolbar {
            if box.isUnlocked {
                ToolbarItem(placement: .topBarTrailing) {
                    Button { box.lock() } label: { Image(systemName: "lock") }.accessibilityLabel("锁上保险箱")
                }
            }
        }
        .task(id: vault.libraryVersion) { await box.load(vault) }
        .overlay { if phase != .active { VaultBoxCover() } }
    }
}

/// 保险箱的各行（放进外面的 List 里，自己不带 List）。外面的页面要自己盖 VaultBoxCover，
/// 也要自己在 vault.libraryVersion 变时调 box.load（任务挂在行上会每行各挂一份）
struct VaultBoxContent: View {
    @Environment(Vault.self) private var vault
    @Environment(\.palette) private var p
    @State private var box = VaultBoxSession.shared
    @State private var password = ""
    @State private var pwGuard = PasswordGuard()
    @State private var now = Date.now
    @FocusState private var typing: Bool
    /// 放在书架页签里：解锁后第一行是「锁上保险箱」（单独一页用导航栏右上角的锁）
    var lockRow = false

    var body: some View {
        if let err = box.headerError {
            Text(err).foregroundStyle(p.danger).listRowBackground(Color.clear)
        } else if box.header == nil {
            Text("这台手机上还没有保险箱。在电脑上建好、同步过来以后在这里打开。")
                .foregroundStyle(p.ink2).listRowBackground(Color.clear)
        } else if !box.isUnlocked {
            unlockSection
                .onChange(of: box.isUnlocked) { _, open in if !open { password = "" } }
        } else {
            if lockRow {
                Button { box.lock() } label: { Label("锁上保险箱", systemImage: "lock") }
                    .listRowBackground(Color.clear).listRowSeparatorTint(p.rule)
            }
            entriesSection
                .onChange(of: box.isUnlocked) { _, open in if !open { password = "" } }
            settingsSection
        }
    }

    private var unlockSection: some View {
        Section {
            VStack(alignment: .leading, spacing: 14) {
                Label("保险箱已锁上", systemImage: "lock.fill").font(.heading(17)).foregroundStyle(p.ink)
                SecureField("保险箱密码", text: $password)
                    .textContentType(.password)
                    .privacySensitive()
                    .keyboardType(.asciiCapable)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .onChange(of: password) { old, new in
                        if let t = pwGuard.change(old: old, new: new) { password = t }
                    }
                    .focused($typing)
                    .submitLabel(.go)
                    .onSubmit { submit() }
                    .padding(10)
                    .background(p.ink.opacity(0.06), in: RoundedRectangle(cornerRadius: 8))
                    .disabled(box.busy || waiting > 0)
                if pwGuard.rejected {
                    Text(PasswordInput.rejectMessage).font(.system(size: 13)).foregroundStyle(p.danger)
                }
                HStack(spacing: 12) {
                    Button { submit() } label: {
                        if box.busy { ProgressView() } else { Text("解锁") }
                    }
                    .buttonStyle(.borderedProminent)
                    .disabled(password.isEmpty || box.busy || waiting > 0)
                    if box.faceIDEnabled {
                        Button { Task { await box.unlockWithFaceID(vault: vault) } } label: { Label("用 Face ID", systemImage: "faceid") }
                            .buttonStyle(.bordered)
                            .disabled(box.busy)
                    }
                }
                if waiting > 0 {
                    Text("连续输错太多次。\(VaultBoxSession.waitText(waiting))").font(.system(size: 13)).foregroundStyle(p.danger)
                } else if let m = box.message {
                    Text(m).font(.system(size: 13)).foregroundStyle(p.danger)
                }
                Text("忘了密码就打不开，没有找回办法。").font(.system(size: 12)).foregroundStyle(p.ink2)
            }
            .padding(.vertical, 8)
            .listRowBackground(Color.clear)
            .task(id: box.lockout) {
                // 要等的时候每秒刷新一次倒计时
                while box.waitLeft() > 0 && !Task.isCancelled {
                    now = .now
                    try? await Task.sleep(for: .seconds(1))
                }
                now = .now
            }
        }
    }

    private var waiting: Double { box.lockout.remaining(now: now.timeIntervalSince1970) }

    private func submit() {
        guard !password.isEmpty else { return }
        let pw = password
        password = ""
        Task {
            await box.unlock(password: pw, vault: vault)
            now = .now
        }
    }

    private var entriesSection: some View {
        Section {
            if box.entries.isEmpty {
                Text("保险箱里还没有文章。").foregroundStyle(p.ink2).listRowBackground(Color.clear)
            }
            ForEach(box.entries) { e in
                NavigationLink { VaultBoxReader(entry: e) } label: {
                    VStack(alignment: .leading, spacing: 3) {
                        switch box.shown[e.path] {
                        case .title(let t, _)?:
                            Text(t).font(.heading(17)).foregroundStyle(p.ink)
                        case .failed(let why)?:
                            Text(e.id).font(.heading(17)).foregroundStyle(p.ink2)
                            Text(why).font(.system(size: 13)).foregroundStyle(p.danger)
                        case nil:
                            Text(e.id).font(.heading(17)).foregroundStyle(p.ink2)
                        }
                        if e.conflict { Text("同步冲突留下的另一份").font(.system(size: 13)).foregroundStyle(p.ink2) }
                    }
                    .padding(.vertical, 6)
                }
                .listRowBackground(Color.clear).listRowSeparatorTint(p.rule)
            }
        }
    }

    @ViewBuilder
    private var settingsSection: some View {
        if VaultBoxSession.biometryAvailable {
            Section {
                Toggle("用 Face ID 打开", isOn: Binding(get: { box.faceIDEnabled },
                                                       set: { $0 ? box.enableFaceID() : box.disableFaceID() }))
                    .listRowBackground(Color.clear)
                if let m = box.message { Text(m).font(.system(size: 13)).foregroundStyle(p.danger).listRowBackground(Color.clear) }
            } footer: {
                Text("打开后，保险箱的密钥存在这台手机的钥匙串里，只有当前登记的面容能取，不同步到 iCloud。换了面容要重新输密码。")
                    .font(.system(size: 12))
            }
        }
    }
}

/// 保险箱里的一篇：只读。解出来的 Markdown 只在这一屏的 @State 里；锁上（手动、进后台超过 1 分钟）就丢掉，换成提示
struct VaultBoxReader: View {
    let entry: VaultBoxSession.Entry
    @Environment(Vault.self) private var vault
    @Environment(\.palette) private var p
    @Environment(\.scenePhase) private var phase
    @Environment(\.dismiss) private var dismiss
    @State private var box = VaultBoxSession.shared
    @State private var title = ""
    @State private var blocks: [MDBlock] = []
    @State private var error: String?
    @State private var images = VaultPackImages()

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                if !box.isUnlocked {
                    Label("保险箱已锁上", systemImage: "lock.fill").foregroundStyle(p.ink2)
                } else if let error {
                    Text(error).foregroundStyle(p.danger)
                } else {
                    Text(title).font(.heading(24)).foregroundStyle(p.ink)
                    // 不联网、不进图片缓存（Markdown.swift 的 mdOfflineOnly）
                    MarkdownView(blocks: blocks)
                        .environment(\.mdOfflineOnly, true)
                        .environment(\.mdPackImage, { [images] src in images.bytes(of: src) })
                }
            }
            .padding(.horizontal, 20)
            .padding(.vertical, 16)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .readableColumn()
        .pageStyle()
        .navigationBarTitleDisplayMode(.inline)
        .task(id: box.isUnlocked) { await load() }
        .onChange(of: box.isUnlocked) { _, open in
            if !open { title = ""; blocks = []; images = VaultPackImages(); dismiss() }
        }
        .overlay { if phase != .active { VaultBoxCover() } }
    }

    private func load() async {
        guard box.isUnlocked else { title = ""; blocks = []; images = VaultPackImages(); return }
        do {
            let item = try await box.item(entry, vault)
            let text = try VaultPack.displayText(item)
            title = item.title.isEmpty ? entry.id : item.title
            blocks = Markdown.stripPreamble(Markdown.parse(text))
            images = VaultPackImages(item)
            error = nil
        } catch {
            blocks = []
            images = VaultPackImages()
            self.error = error.localizedDescription
        }
    }
}

/// 包里的图片：按文章里的地址（attachments/<名字>，可能带 %20）取字节。只在内存里，不写盘、不联网
final class VaultPackImages {
    private let item: VaultPack.Item?
    private let lock = NSLock()
    private var cache: [String: Data] = [:]

    init(_ item: VaultPack.Item? = nil) { self.item = item }

    func bytes(of src: String) -> Data? {
        guard let item, let name = Self.name(in: src) else { return nil }
        lock.lock(); defer { lock.unlock() }
        if let hit = cache[name] { return hit }
        guard let found = try? VaultPack.attachment(item, name: name) else { return nil }
        cache[name] = found.data
        return found.data
    }

    /// 同电脑端 vault_safe._ATTACH_RE：取 attachments/ 后面的一段，百分号解码；带 /、\、开头是点的不认
    static func name(in src: String) -> String? {
        guard let r = src.range(of: #"attachments/([^\s)\]\"'<>|#?]+)"#, options: .regularExpression) else { return nil }
        let raw = String(src[r].dropFirst("attachments/".count))
        let name = raw.removingPercentEncoding ?? raw   // 解不开（如 100%.png、%FF）就用原样，同 Python unquote
        guard !name.isEmpty, !name.hasPrefix("."), !name.contains("/"), !name.contains("\\") else { return nil }
        return name
    }
}

/// App 不在前台时盖住保险箱的页面
struct VaultBoxCover: View {
    @Environment(\.palette) private var p
    var body: some View {
        ZStack {
            p.paper
            Image(systemName: "lock.fill").font(.system(size: 40)).foregroundStyle(p.ink2)
        }
        .ignoresSafeArea()
    }
}
