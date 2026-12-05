import CryptoKit
import Foundation
import LocalAuthentication
import Security
import SwiftUI

/// 手机上的保险箱（docs/方案-保险箱.md §4）：解锁状态、Face ID、输错计时、进后台自动锁。格式在 VaultBox.swift。
///
/// - 数据密钥只放在这个对象的内存里：不写文件、不进 UserDefaults、不写日志。锁上时连同解出来的标题一起丢掉。
/// - Face ID：数据密钥另存一份进钥匙串，只能本机、解锁状态、当前登记的人脸取（BiometryCurrentSet），不同步 iCloud。
/// - 输错计时（VaultLockout）存 UserDefaults，里面只有次数和截止时刻。
/// - 进后台超过 1 分钟回来就锁（VaultAutoLock），SparkApp 的 scenePhase 调 scenePhaseChanged。
/// - 这一期只读：不放进、不取出、不在手机上新建保险箱、不改密码。
@MainActor
@Observable
final class VaultBoxSession {
    static let shared = VaultBoxSession()

    struct Entry: Identifiable, Hashable {
        let id: String       // 文件 id（文件名去掉 .spark-enc）
        let path: String     // 笔记库里的路径
        let conflict: Bool   // <id>.conflict.spark-enc：同步冲突留下的另一份
    }

    /// 解开后每篇的标题和放进的时间，或者解不开的原因（只在内存里，锁上就清）
    enum Shown: Equatable { case title(String, addedAt: String), failed(String) }

    private(set) var header: VaultBoxHeader?
    private(set) var headerError: String?
    private(set) var entries: [Entry] = []   // 解开后按放进的时间新到旧（相同按 id 大到小），解不开的排最后
    private(set) var shown: [String: Shown] = [:]
    private(set) var busy = false
    /// 解锁界面上的一行提示（密码不对、要等多久……）
    var message: String?
    private(set) var lockout = VaultLockout.decode(UserDefaults.standard.data(forKey: VaultBoxSession.lockoutKey))

    @ObservationIgnored private var key: SymmetricKey?
    private(set) var isUnlocked = false
    @ObservationIgnored private var backgroundedAt: Double?

    static let lockoutKey = "vaultBox.lockout"
    static let faceIDKey = "vaultBox.faceID"

    /// 笔记库里有没有保险箱（有 .vault.json 或任何一篇）：书架最下面那一行要不要显示
    static func exists(_ vault: Vault) -> Bool {
        let prefix = VaultBox.folder + "/"
        if vault.tree.keys.contains(where: { $0.hasPrefix(prefix) && ($0.hasSuffix(VaultBox.headerName) || $0.hasSuffix(VaultBox.fileSuffix)) }) {
            return true
        }
        return FileManager.default.fileExists(atPath: Vault.root.appending(path: VaultBox.folder + "/" + VaultBox.headerName).path)
    }

    // MARK: 读保险箱

    /// 读 .vault.json，列出 .spark-enc（文件树里的和本机已有的合起来）
    func load(_ vault: Vault) async {
        let prefix = VaultBox.folder + "/"
        var paths = Set(vault.tree.keys.filter { $0.hasPrefix(prefix) })
        let dir = Vault.root.appending(path: VaultBox.folder, directoryHint: .isDirectory)
        for name in (try? FileManager.default.contentsOfDirectory(atPath: dir.path)) ?? [] { paths.insert(prefix + name) }
        entries = paths.compactMap { p -> Entry? in
            let name = String(p.dropFirst(prefix.count))
            guard !name.contains("/"), let id = VaultBox.fileID(name: name) else { return nil }
            return Entry(id: id, path: p, conflict: VaultBox.isConflict(name: name))
        }
        .sorted { ($0.id, $0.conflict ? 1 : 0) < ($1.id, $1.conflict ? 1 : 0) }
        do {
            guard let data = try await read(VaultBox.folder + "/" + VaultBox.headerName, vault) else {
                header = nil; headerError = nil
                lock()   // 保险箱头没了（电脑上删了、同步掉了）：清掉密钥，阅读页跟着关
                return
            }
            let h = try VaultBoxHeader.parse(data)
            if let old = header, old != h { lock() }   // 电脑上改过密码或重建过：原来的密钥不一定还对
            header = h; headerError = nil
        } catch {
            header = nil
            headerError = error.localizedDescription
            lock()
        }
        if isUnlocked { await refreshTitles(vault) }
    }

    /// 读一个保险箱文件的原始字节：手机上没有就先下载
    private func read(_ path: String, _ vault: Vault) async throws -> Data? {
        let local = Vault.root.appending(path: path, directoryHint: .notDirectory)
        if FileManager.default.fileExists(atPath: local.path) { return try Data(contentsOf: local) }
        guard vault.tree[path] != nil, let url = await vault.fileURL(forDownloading: path) else { return nil }
        return try Data(contentsOf: url)
    }

    // MARK: 解锁、锁上

    /// 还要等几秒才能再输密码
    func waitLeft(now: Date = .now) -> Double { lockout.remaining(now: now.timeIntervalSince1970) }

    /// 用密码解锁。等待期间不验证、不计数
    func unlock(password: String, vault: Vault) async {
        guard let header, !busy else { return }
        let left = waitLeft()
        if left > 0 { message = Self.waitText(left); return }
        busy = true
        defer { busy = false }
        // PBKDF2 几十万次：放到后台线程，不卡界面
        let result: Result<SymmetricKey, Error> = await Task.detached(priority: .userInitiated) {
            Result { try VaultBox.unlock(header, password: password) }
        }.value
        switch result {
        case .success(let k):
            setLockout(lockout.succeeded())
            message = nil
            key = k
            isUnlocked = true
            await refreshTitles(vault)
        case .failure(VaultBoxError.wrongPassword):
            setLockout(lockout.failed(now: Date.now.timeIntervalSince1970))
            let w = waitLeft()
            message = w > 0 ? "密码不对。\(Self.waitText(w))" : "密码不对"
        case .failure(let e):
            message = e.localizedDescription
        }
    }

    /// 锁上：丢掉内存里的数据密钥和解出来的标题
    func lock() {
        key = nil
        isUnlocked = false
        shown = [:]
    }

    /// App 进后台、回前台（SparkApp 的 scenePhase）：在后台超过 1 分钟回来就锁
    func scenePhaseChanged(_ phase: ScenePhase, now: Date = .now) {
        switch phase {
        case .background:
            if backgroundedAt == nil { backgroundedAt = now.timeIntervalSince1970 }
        case .active:
            if VaultAutoLock.shouldLock(backgroundedAt: backgroundedAt, now: now.timeIntervalSince1970) { lock() }
            backgroundedAt = nil
        default:
            break
        }
    }

    private func setLockout(_ v: VaultLockout) {
        lockout = v
        UserDefaults.standard.set(v.encoded(), forKey: Self.lockoutKey)
    }

    static func waitText(_ seconds: Double) -> String {
        let s = Int(seconds.rounded(.up))
        return s >= 60 ? "请 \(s / 60) 分 \(s % 60) 秒后再试" : "请 \(s) 秒后再试"
    }

    // MARK: 解密

    /// 上一次刷新标题时：解开了几篇、几篇是标签对不上（密钥不对）。只用来判断 Face ID 里的密钥还对不对
    @ObservationIgnored private var lastOpened = 0
    @ObservationIgnored private var lastKeyMismatch = 0

    private func refreshTitles(_ vault: Vault) async {
        var out: [String: Shown] = [:]
        var opened = 0, mismatch = 0
        for e in entries {
            guard isUnlocked, !Task.isCancelled else { return }
            do {
                let item = try await self.item(e, vault)
                out[e.path] = .title(item.title.isEmpty ? e.id : item.title, addedAt: item.addedAt)
                opened += 1
            } catch {
                if error as? VaultBoxError == .tagMismatch { mismatch += 1 }
                out[e.path] = .failed(error.localizedDescription)
            }
        }
        if isUnlocked {
            shown = out
            entries = Self.sorted(entries, shown: out)
            lastOpened = opened
            lastKeyMismatch = mismatch
        }
    }

    /// 放进的时间新到旧，相同按 id 大到小（同电脑端 list_items）；解不开的当作时间为空，排最后。同 id 的冲突副本排在正本后面
    static func sorted(_ list: [Entry], shown: [String: Shown]) -> [Entry] {
        func added(_ e: Entry) -> String {
            if case .title(_, let a)? = shown[e.path] { return a }
            return ""
        }
        return list.sorted { a, b in
            let (x, y) = (added(a), added(b))
            if x != y { return x > y }
            if a.id != b.id { return a.id > b.id }
            return !a.conflict && b.conflict
        }
    }

    /// 解开一篇，返回包。只在内存里，不写文件、不进缓存。读文件在主线程（可能要下载），解密和解包放到后台线程
    func item(_ entry: Entry, _ vault: Vault) async throws -> VaultPack.Item {
        guard let key, isUnlocked else { throw VaultBoxError.wrongPassword }
        guard let data = try await read(entry.path, vault) else { throw VaultBoxError.badFile("手机上没有这个文件，可能还没同步过来") }
        let id = entry.id
        return try await Task.detached(priority: .userInitiated) {
            try VaultPack.parse(VaultBox.decrypt(data, fileID: id, key: key))
        }.value
    }

    // MARK: Face ID

    /// 这台设备能不能用 Face ID / Touch ID。样例库模式不读写钥匙串，当作不能用
    static var biometryAvailable: Bool {
        if Fixture.isOn { return false }
        var err: NSError?
        return LAContext().canEvaluatePolicy(.deviceOwnerAuthenticationWithBiometrics, error: &err)
    }

    /// Face ID 开关：存储属性，界面能跟着变；改了写回 UserDefaults（只存开关，不存密钥）
    private(set) var faceIDEnabled: Bool = UserDefaults.standard.bool(forKey: VaultBoxSession.faceIDKey) && !Fixture.isOn {
        didSet { UserDefaults.standard.set(faceIDEnabled, forKey: Self.faceIDKey) }
    }

    /// 打开 Face ID：把内存里的数据密钥存进钥匙串。要先用密码解开
    func enableFaceID() {
        guard let key, let header else { return }
        do {
            try VaultBoxKeychain.store(key, account: header.fingerprint)
            faceIDEnabled = true
            message = nil
        } catch {
            message = error.localizedDescription
        }
    }

    /// 关掉 Face ID：删掉钥匙串里那一条
    func disableFaceID() {
        if let header { VaultBoxKeychain.delete(account: header.fingerprint) }
        VaultBoxKeychain.deleteAll()
        faceIDEnabled = false
    }

    /// 用 Face ID 取钥匙串里的数据密钥。人脸换过、条目没了：删掉条目、关掉开关，改用密码
    func unlockWithFaceID(vault: Vault) async {
        guard let header, faceIDEnabled, !busy else { return }
        busy = true
        defer { busy = false }
        let account = header.fingerprint
        let r: Result<SymmetricKey?, Error> = await Task.detached(priority: .userInitiated) {
            Result { try VaultBoxKeychain.read(account: account, reason: "打开保险箱") }
        }.value
        switch r {
        case .success(let k?):
            key = k
            isUnlocked = true
            message = nil
            await refreshTitles(vault)
            // 钥匙串里的密钥跟现在的文件对不上（一篇都没解开、且有标签对不上的）：作废，改用密码。
            // 只是文件没下到手机（出门连不上电脑）不算，不删钥匙串
            if lastOpened == 0, lastKeyMismatch > 0 {
                lock()
                disableFaceID()
                message = "Face ID 里存的密钥打不开这些文章，已关掉 Face ID。请输入密码。"
            }
        case .success(nil):
            disableFaceID()
            message = "钥匙串里没有这个保险箱的密钥（面容登记变了，或者电脑上改过密码、重建过保险箱）。请输入密码，解开后可以重新打开 Face ID。"
        case .failure(let e):
            message = e.localizedDescription
        }
    }
}

/// 钥匙串里的数据密钥（Face ID 用）。每个碰钥匙串的函数先看 Fixture.isOn：样例库模式不读不写
/// （tests/test_fixture_network_scan.py 查这条）
enum VaultBoxKeychain {
    static let service = "com.minxu.spark.vaultbox"

    struct Failure: LocalizedError {
        let text: String
        var errorDescription: String? { text }
    }

    static func store(_ key: SymmetricKey, account: String) throws {
        if Fixture.isOn { throw Failure(text: "样例库模式不读写钥匙串") }
        var cfErr: Unmanaged<CFError>?
        guard let access = SecAccessControlCreateWithFlags(nil, kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
                                                           .biometryCurrentSet, &cfErr) else {
            throw Failure(text: "建不了钥匙串的访问控制")
        }
        delete(account: account)
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword,
                                kSecAttrService as String: service,
                                kSecAttrAccount as String: account,
                                kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
                                kSecAttrAccessControl as String: access,
                                kSecValueData as String: key.withUnsafeBytes { Data($0) }]
        let status = SecItemAdd(q as CFDictionary, nil)
        if status != errSecSuccess { throw Failure(text: "密钥存不进钥匙串（\(status)）") }
    }

    /// 取出数据密钥（会弹 Face ID）。条目不在（人脸换过后系统作废了条目）返回 nil；用户取消抛错
    static func read(account: String, reason: String) throws -> SymmetricKey? {
        if Fixture.isOn { return nil }
        let ctx = LAContext()
        ctx.localizedReason = reason
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword,
                                kSecAttrService as String: service,
                                kSecAttrAccount as String: account,
                                kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
                                kSecUseAuthenticationContext as String: ctx,
                                kSecReturnData as String: true,
                                kSecMatchLimit as String: kSecMatchLimitOne]
        var out: CFTypeRef?
        let status = SecItemCopyMatching(q as CFDictionary, &out)
        switch status {
        case errSecSuccess:
            guard let data = out as? Data, data.count == VaultBox.keySize else { return nil }
            return SymmetricKey(data: data)
        case errSecItemNotFound, errSecAuthFailed:
            // 条目没了（人脸登记变了，系统作废了条目），或者认证失败（未在真机验证会不会走到这里）：都改用密码
            return nil
        case errSecUserCanceled:
            throw Failure(text: "已取消 Face ID")
        default:
            throw Failure(text: "Face ID 没打开保险箱（\(status)）")
        }
    }

    static func delete(account: String) {
        if Fixture.isOn { return }
        SecItemDelete([kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                       kSecAttrAccount as String: account] as CFDictionary)
    }

    /// 关掉 Face ID 时把这个服务名下的条目全删（保险箱重建过、旧账户名的条目也不留）
    static func deleteAll() {
        if Fixture.isOn { return }
        SecItemDelete([kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service] as CFDictionary)
    }
}
