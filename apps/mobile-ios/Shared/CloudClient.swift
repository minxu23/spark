import Foundation
import Observation
import Security
#if canImport(UIKit)
import UIKit
#endif

/// Spark Cloud 客户端（公共这一侧）：令牌、会话、联网、缓存。纯逻辑在 CloudCore.swift。
///
/// 令牌只在四个地方出现：钥匙串（CloudTokenStore）、钥匙串存不进时 CloudSession 的内存兜底（memoryToken，退出 App 就没了）、
/// 内存里这一次请求的局部变量、Authorization 请求头。
/// 不进 UserDefaults、文件、日志、崩溃记录、网址。UserDefaults 里只有服务器地址、邮箱、令牌到期时刻（都不是秘密）。
/// 样例库模式（Fixture.isOn）：钥匙串换成内存、联网换成 CloudFixtureStub（DEBUG 构建），不发真实请求。

// MARK: 钥匙串

/// 令牌的钥匙串。service 独立，account = 服务器地址（域名）；不进 iCloud 钥匙串。
/// iOS：第一次解锁后可读、只在这台设备上（kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly）。
/// macOS：条目在传统的 login keychain 里，kSecAttrAccessible…ThisDeviceOnly 不起作用；
/// 条目的访问控制绑定创建它的程序签名（ad-hoc 签名每次重编都变）。
/// 数据保护钥匙串（kSecUseDataProtectionKeychain）要 entitlements，这一版不用。
enum CloudTokenStore {
    static let productionService = "spark.cloud.token"
    private static let lock = NSLock()
    private static var memory: [String: String] = [:]   // 样例库模式：不碰钥匙串，只在内存里

    #if DEBUG
    // 只在 DEBUG 下可换（测试用 "spark.cloud.token.test"）；Release 固定为正式值。读写都过 lock。
    nonisolated(unsafe) private static var serviceOverride: String?
    static var service: String { lock.lock(); defer { lock.unlock() }; return serviceOverride ?? productionService }
    static func setServiceForTesting(_ s: String?) { lock.lock(); serviceOverride = s; lock.unlock() }
    #else
    static var service: String { productionService }
    #endif

    private static func query(_ account: String) -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service, kSecAttrAccount as String: account,
         kSecUseAuthenticationUI as String: kSecUseAuthenticationUIFail]
    }

    /// 钥匙串暂时读不了（设备第一次解锁前后台启动，errSecInteractionNotAllowed；macOS 上被拒绝授权等）要跟「没有令牌」分开：前者不清资料
    enum Lookup: Equatable { case token(String), missing, unavailable }

    static func lookup(account: String) -> Lookup {
        if Fixture.isOn { lock.lock(); defer { lock.unlock() }; return memory[account].map { .token($0) } ?? .missing }
        var q = query(account)
        q[kSecReturnData as String] = true
        q[kSecMatchLimit as String] = kSecMatchLimitOne
        var out: CFTypeRef?
        let status = SecItemCopyMatching(q as CFDictionary, &out)
        if status == errSecItemNotFound { return .missing }       // 只有「没有这一条」算 missing
        if status != errSecSuccess { return .unavailable }         // 其余错误：保留资料
        guard let d = out as? Data, let t = String(data: d, encoding: .utf8) else { return .missing }
        #if os(macOS)
        if d.isEmpty { return .missing }   // 被清空的条目（见 shouldBlank）：当作没有令牌
        #endif
        return .token(t)
    }

    #if os(macOS)
    /// macOS：同一证书、不同构建之间，SecItemDelete 删不掉别的构建写的条目，返回 errSecInvalidOwnerEdit（-25244）；
    /// 但 SecItemUpdate 和读取都能成功。所以删除遇到 -25244 时，改用 Update 把令牌数据清成空 Data（等于抹掉令牌），lookup 把空数据当作没有。
    /// 纯函数：delete 的返回码 → 要不要改用 update 清空
    static func shouldBlank(afterDelete status: OSStatus) -> Bool { status == errSecInvalidOwnerEdit }

    /// 把一条的令牌数据清成空 Data。成功返回 errSecSuccess，失败返回 Update 的错误码
    private static func blank(_ q: [String: Any]) -> OSStatus {
        if Fixture.isOn { return errSecSuccess }
        return SecItemUpdate(q as CFDictionary, [kSecValueData as String: Data()] as CFDictionary)
    }
    #endif

    @discardableResult
    static func write(_ token: String, account: String) -> Bool {
        if Fixture.isOn { lock.lock(); defer { lock.unlock() }; memory[account] = token; return true }
        SecItemDelete(query(account) as CFDictionary)
        var q = query(account)
        q[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        q[kSecValueData as String] = Data(token.utf8)
        let added = SecItemAdd(q as CFDictionary, nil)
        if added == errSecSuccess { return true }
        if added == errSecDuplicateItem {   // 先删没删掉（比如旧条目属于别的签名）：改为更新数据
            return SecItemUpdate(query(account) as CFDictionary, [kSecValueData as String: Data(token.utf8)] as CFDictionary) == errSecSuccess
        }
        return false
    }

    /// 这个 service 下的全部条目（iOS：App 删了重装，钥匙串里会留着旧令牌）
    static func deleteAll() {
        if Fixture.isOn { lock.lock(); defer { lock.unlock() }; memory = [:]; return }
        var q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                kSecUseAuthenticationUI as String: kSecUseAuthenticationUIFail]
        #if os(macOS)
        // macOS 的 SecItemDelete 不带 kSecMatchLimitAll 只删第一条；iOS 上带了会返回 errSecParam（-50），什么也不删。所以只在 macOS 加。
        q[kSecMatchLimit as String] = kSecMatchLimitAll
        #endif
        let st = SecItemDelete(q as CFDictionary)
        #if os(macOS)
        if shouldBlank(afterDelete: st) {
            // 删不掉别的构建写的条目：列出这个 service 下的 account，逐个清空数据
            var l: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                    kSecMatchLimit as String: kSecMatchLimitAll, kSecReturnAttributes as String: true,
                                    kSecUseAuthenticationUI as String: kSecUseAuthenticationUIFail]
            l[kSecReturnData as String] = false
            var out: CFTypeRef?
            if SecItemCopyMatching(l as CFDictionary, &out) == errSecSuccess, let rows = out as? [[String: Any]] {
                for row in rows { if let a = row[kSecAttrAccount as String] as? String { _ = blank(query(a)) } }
            }
        }
        #endif
    }

    @discardableResult
    static func delete(account: String) -> OSStatus {
        if Fixture.isOn { lock.lock(); defer { lock.unlock() }; memory[account] = nil; return errSecSuccess }
        let st = SecItemDelete(query(account) as CFDictionary)
        #if os(macOS)
        if shouldBlank(afterDelete: st) {
            if blank(query(account)) == errSecSuccess { return errSecSuccess }
            return st    // Update 也失败：返回原来的 -25244
        }
        #endif
        return st
    }

    /// 删除结果是否要提示用户：成功和「本来就没有」不提示
    static func deleteFailed(_ s: OSStatus) -> Bool { s != errSecSuccess && s != errSecItemNotFound }
}

// MARK: 缓存（公共内容，不是秘密）

/// Caches/spark-cloud/<域名>/ 下的文章、图片和第一页的列表。退出登录、换服务器、登录过期时整个 spark-cloud 文件夹删掉
enum CloudCache {
    private static var root: URL { Fixture.caches(URL.cachesDirectory).appending(path: "spark-cloud", directoryHint: .isDirectory) }

    private static func folder(_ endpointID: String) -> URL {
        let safe = endpointID.map { $0.isLetter || $0.isNumber || $0 == "." || $0 == "-" ? $0 : "_" }
        return root.appending(path: String(safe), directoryHint: .isDirectory)
    }

    static func read(_ endpointID: String, _ key: String) -> Data? {
        try? Data(contentsOf: folder(endpointID).appending(path: key, directoryHint: .notDirectory))
    }

    static func write(_ endpointID: String, _ key: String, _ data: Data) {
        let dir = folder(endpointID)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        try? data.write(to: dir.appending(path: key, directoryHint: .notDirectory), options: .atomic)
    }

    static func clearAll() { try? FileManager.default.removeItem(at: root) }
}

// MARK: 联网

// MARK: 会话

/// 登录状态和地址。设置页、书架的云端页签都读这一份
@MainActor
@Observable
final class CloudSession {
    static let shared = CloudSession()

    private enum Key {
        static let host = "cloud.host", email = "cloud.email", expires = "cloud.expires"
    }

    private(set) var endpoint: CloudEndpoint?
    private(set) var email = ""
    private(set) var expiresAt: Date?
    private(set) var loggedIn = false
    /// 设置页和云端页签上的提示（登录过期）
    private(set) var notice: String?
    /// 地址、登录状态变一次加 1：正在飞的请求回来时发现变了就丢掉结果
    private(set) var generation = 0

    /// 钥匙串暂时读不了：资料留着，这次不加载令牌（retryKeychain 再试）
    private(set) var keychainLocked = false

    /// 登录时令牌存不进钥匙串（比如 Mac 上拒绝了钥匙串授权）：令牌只放在内存里，照常登录；退出 App 后要重新登录。
    /// 只给 authed 和 logout 用；不进 UserDefaults、文件、日志、错误文字。退出、换地址、401 时清掉
    private var memoryToken: (account: String, token: String)?
    /// 这次登录只在内存里（界面显示 tokenOnlyInMemoryNotice）
    var tokenOnlyInMemory: Bool { memoryToken != nil }

    /// 昵称只在内存里：登录、注册时从账号对象取；以前登录的，进设置页或云端页时问一次 /auth/session
    private(set) var nickname: CloudNickname = .unknown

    /// 账号在注销中（v0.7 批 7c）：GET /account 带 closing、申请成功、任何请求回 403 account_closing 时进入。
    /// 云端页换成「注销中」页；这时被服务端拒绝的请求不再发出去（authed 里拦）
    private(set) var closingTracker = CloudClosingTracker()
    var closing: CloudClosing? { closingTracker.current }

    private init() {
        let d = UserDefaults.standard
        email = d.string(forKey: Key.email) ?? ""
        let t = d.double(forKey: Key.expires)
        expiresAt = t > 0 ? Date(timeIntervalSince1970: t) : nil
        if let raw = d.string(forKey: Key.host), case .success(let ep) = CloudAddress.normalize(raw) {
            endpoint = ep
            applyLookup(CloudTokenStore.lookup(account: ep.id))
        } else {
            #if os(iOS)
            // 没有服务器地址（比如 App 重装，UserDefaults 空了）：钥匙串里这个 service 下留着的旧令牌全删，不会自动登录
            CloudTokenStore.deleteAll()
            #endif
            // macOS 不删：Mac 上删 App 不清偏好设置，这个「重装」判断在 Mac 上无效；
            // 另外 swift run 和 xctest 进程没有 bundle id，读不到 cloud.host，会误判成「没有地址」而删掉真实令牌。
            forgetProfile()
        }
    }

    private func applyLookup(_ r: CloudTokenStore.Lookup) {
        switch r {
        case .token: loggedIn = true; keychainLocked = false
        case .unavailable: loggedIn = false; keychainLocked = true
        case .missing: loggedIn = false; keychainLocked = false; forgetProfile()
        }
    }

    /// 钥匙串之前读不了：再试一次（回到设置页、书架时调）
    func retryKeychain() {
        guard keychainLocked, let ep = endpoint else { return }
        applyLookup(CloudTokenStore.lookup(account: ep.id))
        if loggedIn { generation += 1 }
    }

    #if os(iOS)
    var deviceName: String { CloudRequest.deviceName(UIDevice.current.model) }
    #else
    var deviceName: String { CloudRequest.deviceName("Mac") }
    #endif

    // MARK: 地址

    /// 改服务器地址（登录前后都能改）。地址变了：旧地址的令牌、云端缓存、邮箱和到期时间全清，要重新登录
    func setAddress(_ raw: String) -> CloudAddress.Problem? {
        switch CloudAddress.normalize(raw) {
        case .failure(let p): return p
        case .success(let ep):
            if ep == endpoint { return nil }
            clearAll(keepNotice: false)
            let st = CloudTokenStore.delete(account: ep.id)    // 新地址下钥匙串里可能留着旧令牌（重装、以前登录过）：不让它生效
            if CloudTokenStore.deleteFailed(st) { notice = Self.keychainDeleteNotice }
            endpoint = ep
            UserDefaults.standard.set(ep.id, forKey: Key.host)
            generation += 1
            return nil
        }
    }

    // MARK: 登录、注册、退出

    func login(email: String, password: String) async throws {
        let ep = try needEndpoint()
        let spec = try CloudRequest.make(ep, method: "POST", path: "/auth/login",
                                         json: ["email": email, "password": password, "device_name": deviceName])
        try await finishAuth(ep, spec)
    }

    func register(invite: String, email: String, password: String) async throws {
        if let p = CloudPassword.problem(password) { throw CloudFormError(p) }
        let ep = try needEndpoint()
        let spec = try CloudRequest.make(ep, method: "POST", path: "/auth/register",
                                         json: ["invite_code": invite, "email": email, "password": password, "device_name": deviceName])
        try await finishAuth(ep, spec)
    }

    private func needEndpoint() throws -> CloudEndpoint {
        guard let ep = endpoint else { throw CloudFormError("还没填服务器地址") }
        return ep
    }

    private func finishAuth(_ ep: CloudEndpoint, _ spec: CloudRequestSpec) async throws {
        let gen = generation
        let r = try await CloudRace.guarded(isCurrent: { gen == generation && ep == endpoint }) { try await CloudHTTP.send(spec) }
        guard (200..<300).contains(r.status) else {
            throw CloudText.parseError(status: r.status, body: r.body, retryAfter: r.headers["retry-after"])
        }
        let auth = try CloudParse.auth(r.body)
        // 存不进钥匙串（拒绝授权、条目归旧签名）：令牌只放内存，照常登录，界面提示退出 App 后要重新登录。令牌不进日志和错误文字
        memoryToken = CloudTokenStore.write(auth.token, account: ep.id) ? nil : (ep.id, auth.token)
        keychainLocked = false
        email = auth.email
        expiresAt = auth.expiresAt
        nickname = auth.nickname
        let d = UserDefaults.standard
        d.set(email, forKey: Key.email)
        d.set(auth.expiresAt.timeIntervalSince1970, forKey: Key.expires)
        loggedIn = true
        notice = nil
        closingTracker.reset()           // 新登录：账号在不在注销中，进云端页时问 GET /account
        generation += 1
    }

    /// 先取出令牌、立刻清本机（令牌、缓存、界面状态），再在后台请服务端作废这个令牌；后台那一步失败不管
    func logout() {
        var spec: CloudRequestSpec?
        if let ep = endpoint, let token = currentToken(ep) {
            spec = try? CloudRequest.make(ep, method: "POST", path: "/auth/logout", token: token)
        }
        clearAll(keepNotice: false)
        generation += 1
        if let spec { Task.detached { _ = try? await CloudHTTP.send(spec) } }
    }

    /// 退出时要作废的令牌：先看内存兜底，再看钥匙串
    private func currentToken(_ ep: CloudEndpoint) -> String? {
        if let m = memoryToken, m.account == ep.id { return m.token }
        if case .token(let t) = CloudTokenStore.lookup(account: ep.id) { return t }
        return nil
    }

    /// 401：令牌没用了。清令牌、缓存、界面状态，提示重新登录
    func expire() {
        guard loggedIn else { return }
        let deleteFailed = clearAll(keepNotice: true)
        notice = deleteFailed ? CloudError.unauthorized.text + "\n" + Self.keychainDeleteNotice : CloudError.unauthorized.text
        generation += 1
    }

    #if os(macOS)
    static let keychainDeleteNotice = "钥匙串里旧的登录信息删不掉。请打开「钥匙串访问」，删除名为 spark.cloud.token 的条目"
    static let tokenOnlyInMemoryNotice = "这次登录没存进钥匙串，只在这次打开 App 时有效；退出 App 后要重新登录。想下次不用再登录：允许 Spark 访问钥匙串，或在「钥匙串访问」里删除名为 spark.cloud.token 的条目，再退出登录、重新登录"
    #else
    static let keychainDeleteNotice = "钥匙串里旧的登录信息这次没删掉，请解锁设备后再试"
    static let tokenOnlyInMemoryNotice = "这次登录没存进钥匙串，只在这次打开 App 时有效；退出 App 后要重新登录"
    #endif

    @discardableResult
    private func clearAll(keepNotice: Bool) -> Bool {
        var failed = false
        memoryToken = nil
        if let ep = endpoint { failed = CloudTokenStore.deleteFailed(CloudTokenStore.delete(account: ep.id)) }
        CloudCache.clearAll()
        CloudStore.shared.reset()
        forgetProfile()
        nickname = .unknown
        closingTracker.reset()
        loggedIn = false
        keychainLocked = false
        if !keepNotice { notice = nil }
        if failed { notice = Self.keychainDeleteNotice }
        return failed
    }

    private func forgetProfile() {
        email = ""
        expiresAt = nil
        let d = UserDefaults.standard
        d.removeObject(forKey: Key.email)
        d.removeObject(forKey: Key.expires)
    }

    // MARK: 昵称

    /// 还不知道昵称时问一次 /auth/session。失败不管（下次再问）
    func refreshAccount() async {
        guard loggedIn, nickname == .unknown else { return }
        do {
            let r = try await authed { ep, t in try CloudRequest.make(ep, method: "GET", path: "/auth/session", token: t) }
            nickname = try CloudParse.accountNickname(r.body)
        } catch {}
    }

    /// 设、改昵称。先查长度和换行；服务器回 404 说明它还没有昵称功能
    func setNickname(_ raw: String) async throws {
        if let p = CloudLimits.nicknameProblem(raw) { throw CloudFormError(p) }
        let gen = generation
        do {
            let r = try await authed { try CloudRequest.setNickname($0, nickname: CloudLimits.trimmed(raw), token: $1) }
            let name = try CloudParse.nickname(r.body)
            if gen == generation { nickname = .named(name) }
        } catch CloudError.api(404, _, _, _) {
            if gen == generation { nickname = .unsupported }
            throw CloudFormError("这台服务器还不支持昵称")
        }
    }

    /// 推荐时服务端回 403 nickname_required：本机记的昵称过时了
    func markNicknameUnset() { if nickname != .unsupported { nickname = .unset } }

    // MARK: 带令牌的请求

    /// 取令牌。钥匙串暂时读不了：这次不加载，不当成登录过期
    private func tokenFor(_ ep: CloudEndpoint) throws -> String {
        let found: CloudTokenStore.Lookup
        if let m = memoryToken, m.account == ep.id { found = .token(m.token) } else { found = CloudTokenStore.lookup(account: ep.id) }
        switch found {
        case .token(let t): return t
        case .missing: throw CloudError.unauthorized
        case .unavailable: keychainLocked = true; throw CloudError.network
        }
    }

    /// 账号在注销中时，服务端会拒绝的请求不发出去：静默丢弃（CancellationError），界面已经换成注销中页
    private func gate(_ spec: CloudRequestSpec) throws {
        if !closingTracker.allows(method: spec.method, path: CloudClosingRules.apiPath(of: spec.url)) { throw CancellationError() }
    }

    /// 非 2xx 的响应：401 清登录；403 account_closing 进注销中状态（静默，不当普通错误）；别的按错误码分类
    private func failure(_ r: CloudResponse) -> Error {
        if r.status == 401 {
            expire()
            return CloudError.unauthorized
        }
        let e = CloudText.parseError(status: r.status, body: r.body, retryAfter: r.headers["retry-after"])
        if r.status == 403, closingTracker.observe(e) { return CancellationError() }
        return e
    }

    /// 取令牌、发请求、按状态码分类。401：清掉本机登录。
    /// 等的时候登录状态或地址变了：成功还是失败（超时、证书、401）都丢掉（CancellationError），不碰新状态
    func authed(maxBytes: Int = 8_000_000, _ make: (CloudEndpoint, String) throws -> CloudRequestSpec) async throws -> CloudResponse {
        guard let ep = endpoint else { throw CloudError.unauthorized }
        let token = try tokenFor(ep)
        let gen = generation
        let spec = try make(ep, token)
        try gate(spec)
        let r = try await CloudRace.guarded(isCurrent: { gen == generation && ep == endpoint }) { try await CloudHTTP.send(spec, maxBytes: maxBytes) }
        guard (200..<300).contains(r.status) else { throw failure(r) }
        return r
    }

    /// 带令牌下载到临时文件（导出）。规矩同 authed。非 2xx：下载代理已把错误体解析成 CloudError
    func authedDownload(progress: @escaping @Sendable (Int64) -> Void, _ make: (CloudEndpoint, String) throws -> CloudRequestSpec) async throws -> CloudDownload {
        guard let ep = endpoint else { throw CloudError.unauthorized }
        let token = try tokenFor(ep)
        let gen = generation
        let spec = try make(ep, token)
        try gate(spec)
        do {
            let d = try await CloudHTTP.download(spec, progress: progress)
            // 下载完时登录状态或地址变了：文件是整个账号的数据，不留在临时目录里
            guard gen == generation, ep == endpoint else {
                try? FileManager.default.removeItem(at: d.file)
                throw CancellationError()
            }
            return d
        } catch let e as CloudError {
            guard gen == generation, ep == endpoint else { throw CancellationError() }
            if e == .unauthorized { expire() }
            else if closingTracker.observe(e) { throw CancellationError() }
            throw e
        } catch is CancellationError {
            throw CancellationError()
        } catch {
            guard gen == generation, ep == endpoint else { throw CancellationError() }
            throw error
        }
    }

    // MARK: 注销中

    /// GET /account 的结果。注销中变回正常（别的设备上取消了）：会话代号加 1，云端页重新加载
    func applyAccount(_ info: CloudAccountInfo) {
        if closingTracker.apply(account: info.closing) == .left { generation += 1 }
    }

    /// 申请注销成功
    func closingRequested(_ c: CloudClosing) { closingTracker.requested(c) }

    /// 取消注销成功：回到正常，会话代号加 1，云端页重新加载
    func closingCancelled() {
        closingTracker.cancelled()
        generation += 1
    }
}

/// 表单上的错（本地检查没过、钥匙串存不进）：直接显示这句话
struct CloudFormError: Error, LocalizedError {
    let text: String
    init(_ t: String) { text = t }
    var errorDescription: String? { text }
}

/// 把任何错误换成给人看的一句话
func cloudMessage(_ error: Error) -> String {
    if let e = error as? CloudError { return e.text }
    if let e = error as? CloudFormError { return e.text }
    if error is CloudRequest.BuildError { return "客户端出错了，请更新 App" }
    return "出错了，请再试一次"
}

// MARK: 数据

/// 云端页签和阅读页的数据。只在内存和 Caches/spark-cloud 里；不进 Vault、不进搜索、不进「最新」页
@MainActor
@Observable
final class CloudStore {
    static let shared = CloudStore()

    private(set) var latest: [CloudLatestItem] = []
    private(set) var nextBefore: String?
    private(set) var latestLoaded = false
    private(set) var latestLoading = false
    private(set) var latestError: String?
    private(set) var offline = false
    private(set) var catalog: [CloudCatalogItem] = []
    private(set) var catalogLoaded = false
    private(set) var catalogError: String?
    /// 关注开关拨失败时的提示
    private(set) var followNote: String?
    private var inFlight = Set<String>()

    // 广场（v0.3）：不缓存
    private(set) var square: [CloudSquareItem] = []
    private(set) var squareNext: String?
    private(set) var squareLoaded = false
    /// 第一页在取（下拉刷新、推荐后重取）
    private(set) var squareLoading = false
    /// 下一页在取。第一页重取时，在飞的下一页结果作废（squareSeq 变了）
    private(set) var squareMoreLoading = false
    private var squareSeq = 0
    private(set) var squareError: String?
    /// nil：还没问过；false：GET /square 回 404，服务器还没有广场（显示「广场还在做」，不显示推荐）
    private(set) var squareSupported: Bool?

    func reset() {
        latest = []; nextBefore = nil; latestLoaded = false; latestLoading = false; latestError = nil; offline = false
        catalog = []; catalogLoaded = false; catalogError = nil; followNote = nil
        square = []; squareNext = nil; squareLoaded = false; squareLoading = false; squareMoreLoading = false; squareError = nil; squareSupported = nil
        squareSeq += 1
    }

    /// 能不能推荐：广场和昵称两个接口服务器都有
    var canRecommend: Bool { squareSupported == true && CloudSession.shared.nickname != .unsupported }

    private func fail(_ e: Error, _ set: (String) -> Void) {
        if e is CancellationError { return }
        set(cloudMessage(e))
    }

    /// 第一页（下拉刷新、第一次进页签）。网络不通时显示缓存的上一次内容
    func reloadLatest() async {
        guard !latestLoading else { return }
        latestLoading = true
        defer { latestLoading = false }
        let session = CloudSession.shared
        do {
            let r = try await session.authed { try CloudRequest.latest($0, token: $1, before: nil) }
            let page = try CloudParse.latest(r.body)
            latest = page.items; nextBefore = page.nextBefore; latestError = nil; offline = false; latestLoaded = true
            if let ep = session.endpoint { CloudCache.write(ep.id, "latest.json", r.body) }
        } catch {
            fail(error) { latestError = $0 }
            if case CloudError.network = error, let ep = session.endpoint, let d = CloudCache.read(ep.id, "latest.json"),
               let page = try? CloudParse.latest(d) {
                latest = page.items; nextBefore = nil; offline = true; latestLoaded = true; latestError = nil
            }
        }
    }

    /// 往下滚到底取下一页（next_before 原样放进 before）
    func loadMore() async {
        guard let before = nextBefore, !latestLoading else { return }
        latestLoading = true
        defer { latestLoading = false }
        do {
            let r = try await CloudSession.shared.authed { try CloudRequest.latest($0, token: $1, before: before) }
            let page = try CloudParse.latest(r.body)
            let seen = Set(latest.map(\.path))
            latest += page.items.filter { !seen.contains($0.path) }
            nextBefore = page.nextBefore
            latestError = nil
        } catch { fail(error) { latestError = $0 } }
    }

    func reloadCatalog() async {
        let session = CloudSession.shared
        do {
            let r = try await session.authed { ep, t in try CloudRequest.make(ep, method: "GET", path: "/catalog", token: t) }
            catalog = try CloudParse.catalog(r.body)
            catalogError = nil; catalogLoaded = true
            if let ep = session.endpoint { CloudCache.write(ep.id, "catalog.json", r.body) }
        } catch {
            fail(error) { catalogError = $0 }
            if case CloudError.network = error, let ep = session.endpoint, let d = CloudCache.read(ep.id, "catalog.json"),
               let list = try? CloudParse.catalog(d) { catalog = list; catalogLoaded = true; catalogError = nil }
        }
    }

    /// 拨开关：先改界面，失败拨回去并提示
    func setFollow(_ id: String, on: Bool) async {
        guard !inFlight.contains(id), let i = catalog.firstIndex(where: { $0.id == id }) else { return }
        inFlight.insert(id)
        defer { inFlight.remove(id) }
        let before = catalog[i].following
        catalog[i].following = on
        followNote = nil
        do {
            let r = try await CloudSession.shared.authed { try CloudRequest.follow($0, id: id, on: on, token: $1) }
            let now = try CloudParse.following(r.body)
            if let j = catalog.firstIndex(where: { $0.id == id }) { catalog[j].following = now }
            // 关注变了，「最新」要重新取
            latestLoaded = false
        } catch is CancellationError {
            return      // 等的时候换了服务器或退出了：新状态里的 catalog 不是这一份，不碰
        } catch {
            if let j = catalog.firstIndex(where: { $0.id == id }) { catalog[j].following = before }
            followNote = "没改成：" + cloudMessage(error)
        }
    }

    // MARK: 广场、推荐

    /// 广场第一页。也是能力探测：404 表示服务器还没有广场
    func reloadSquare() async {
        guard !squareLoading else { return }
        let gen = CloudSession.shared.generation
        squareSeq += 1
        squareLoading = true; squareMoreLoading = false
        // 等的时候退出、换服务器、登录过期：reset() 已清过，这里不再碰新状态
        defer { if gen == CloudSession.shared.generation { squareLoading = false } }
        do {
            let r = try await CloudSession.shared.authed { try CloudRequest.square($0, token: $1, cursor: nil) }
            let page = try CloudParse.square(r.body)
            square = Self.dedupe(page.items); squareNext = page.nextCursor
            squareSupported = true; squareLoaded = true; squareError = nil
        } catch CloudError.api(404, _, _, _) {
            squareSupported = false; squareLoaded = true; squareError = nil
        } catch {
            if gen == CloudSession.shared.generation { fail(error) { squareError = $0 } }
        }
    }

    /// 下一页：next_cursor 原样放进 cursor。翻页期间有新推荐的条目会移到最前，按 path 去重
    func loadMoreSquare() async {
        guard let cursor = squareNext, !squareLoading, !squareMoreLoading else { return }
        let seq = squareSeq
        squareMoreLoading = true
        defer { if seq == squareSeq { squareMoreLoading = false } }
        do {
            let r = try await CloudSession.shared.authed { try CloudRequest.square($0, token: $1, cursor: cursor) }
            let page = try CloudParse.square(r.body)
            guard seq == squareSeq else { return }      // 第一页已重取：这一页作废
            square = Self.dedupe(square + page.items); squareNext = page.nextCursor; squareError = nil
        } catch {
            if seq == squareSeq { fail(error) { squareError = $0 } }
        }
    }

    /// 没问到广场支不支持（上次是网络错、503）：再问一次。刷新时调
    func probeSquareIfUnknown() async {
        if squareSupported == nil { await reloadSquare() }
    }

    /// 按 path 去重，留先出现的
    nonisolated static func dedupe(_ items: [CloudSquareItem]) -> [CloudSquareItem] {
        var seen = Set<String>()
        return items.filter { seen.insert($0.path).inserted }
    }

    func recommendations(_ path: String) async throws -> CloudRecommendations {
        let r = try await CloudSession.shared.authed { try CloudRequest.recommendations($0, path: path, token: $1) }
        return try CloudParse.recommendations(r.body)
    }

    /// 推荐或改附言。成功后广场下次重取，最新里这一条的人数跟着改
    func recommend(_ path: String, note: String) async throws {
        if let p = CloudLimits.noteProblem(note) { throw CloudFormError(p) }
        do {
            let r = try await CloudSession.shared.authed { try CloudRequest.recommend($0, path: path, note: CloudLimits.trimmedNote(note), token: $1) }
            recommended(path, count: try CloudParse.recommendCount(r.body))
        } catch CloudError.api(403, "nickname_required", _, _) {
            CloudSession.shared.markNicknameUnset()
            throw CloudFormError("推荐之前要先设昵称")
        }
    }

    /// 撤回自己的推荐
    func unrecommend(_ path: String) async throws {
        let r = try await CloudSession.shared.authed { try CloudRequest.unrecommend($0, path: path, token: $1) }
        recommended(path, count: try CloudParse.recommendCount(r.body))
    }

    // MARK: 推荐剪藏（docs/cloud-api.md「剪藏推荐进广场」）

    /// 第一步：建草稿。服务端回 404：这台服务器还不能推荐剪藏
    func createClip(_ p: CloudShare.Prepared, note: String, images: [CloudShare.Image]) async throws -> CloudClipDraft {
        if let e = CloudLimits.noteProblem(note) { throw CloudFormError(e) }
        do {
            let r = try await CloudSession.shared.authed { try CloudRequest.createClip($0, markdown: p.markdown, note: CloudLimits.trimmedNote(note),
                                                                                       images: images.map { ($0.name, $0.sha256, $0.size) }, token: $1) }
            return try CloudParse.clipDraft(r.body)
        } catch CloudError.api(404, _, _, _) {
            throw CloudFormError("这台服务器还不能推荐剪藏")
        } catch CloudError.api(403, "nickname_required", _, _) {
            CloudSession.shared.markNicknameUnset()
            throw CloudFormError("推荐之前要先设昵称")
        }
    }

    /// 第二步：传一张图（重传同一张照样成功）
    func putClipImage(_ id: String, name: String, data: Data) async throws {
        _ = try await CloudSession.shared.authed {
            try CloudRequest.putClipImage($0, id: id, name: name, data: data, contentType: CloudShare.contentType(name), token: $1)
        }
    }

    /// 第三步：发布。成功后广场下次重取，最新里这一条的人数跟着改
    func publishClip(_ id: String) async throws -> String {
        do {
            let r = try await CloudSession.shared.authed { try CloudRequest.publishClip($0, id: id, token: $1) }
            let (path, n) = try CloudParse.clipPublished(r.body)
            recommended(path, count: n)
            return path
        } catch CloudError.api(403, "nickname_required", _, _) {
            CloudSession.shared.markNicknameUnset()
            throw CloudFormError("推荐之前要先设昵称")
        }
    }

    private func recommended(_ path: String, count: Int) {
        if let i = latest.firstIndex(where: { $0.path == path }) { latest[i].recCount = count }
        squareLoaded = false
    }

    // MARK: 文章和图片

    /// 一篇文章的正文。先问服务端；连不上时用看过的缓存。path 先过客户端的检查（服务端会拒的写法不发）
    func article(_ path: String) async throws -> (text: String, fromCache: Bool) {
        guard CloudPath.valid(path) else { throw CloudError.api(status: 400, code: "bad_path", message: "", retryAfter: nil) }
        let session = CloudSession.shared
        let key = CloudPath.cacheName(path) + ".md"
        do {
            let r = try await session.authed { try CloudRequest.publicFile($0, path: path, token: $1) }
            if let ep = session.endpoint { CloudCache.write(ep.id, key, r.body) }
            return (String(decoding: r.body, as: UTF8.self), false)
        } catch CloudError.network {
            if let ep = session.endpoint, let d = CloudCache.read(ep.id, key) { return (String(decoding: d, as: UTF8.self), true) }
            throw CloudError.network
        }
    }

    /// 文章里的一张图：路径已经过 CloudPath.imagePath。缓存里有就用；取不到返回 nil（显示占位）
    func image(_ path: String) async -> Data? {
        guard CloudPath.valid(path), CloudPath.imageExtensions.contains((path as NSString).pathExtension.lowercased()) else { return nil }
        let session = CloudSession.shared
        guard let ep = session.endpoint else { return nil }
        let key = CloudPath.cacheName(path) + ".img"
        if let d = CloudCache.read(ep.id, key) { return d }
        // 声明的长度超过 20 MB 直接放弃，不下完（CloudHTTP.send 看到响应头就停）
        guard let r = try? await session.authed(maxBytes: 20_000_000, { try CloudRequest.publicFile($0, path: path, token: $1, image: true) }),
              (r.headers["content-type"] ?? "").lowercased().hasPrefix("image/") else { return nil }
        CloudCache.write(ep.id, key, r.body)
        return r.body
    }
}

// MARK: 推荐剪藏的表单（手机、Mac 共用的状态）

/// 把自己的一篇剪藏推荐到广场：本机先去笔记、挑图（CloudShare），再建草稿、传图、发布。
/// 没有删草稿的接口：没做完的草稿记在这里，「再试一次」从传图或发布接着做，不再建新草稿（每人最多 3 个、占推荐次数）
@MainActor
@Observable
final class CloudClipShareModel {
    let title: String
    private let text: String
    private let loadImage: (String) async -> Data?
    var note = ""
    var nicknameDraft = ""
    private(set) var ready = false
    private(set) var busy = false
    /// 正在做的一步（「正在传图 2/5」）
    private(set) var step: String?
    private(set) var error: String?
    /// 推荐成功
    private(set) var done = false
    /// 「2 张图太大没带上」
    private(set) var leftOut: String?
    /// 本机检查就不能推荐的原因（占位剪藏、没原链接……）
    private(set) var problem: String?
    private var flow: CloudClipFlow?
    /// 草稿建好了、还没发布（flow 不是 @Observable，跑完一遍抄过来给界面）
    private(set) var hasDraft = false
    /// 这台服务器能不能推荐（广场 404、昵称接口没有：不能）
    var unsupported: Bool { CloudStore.shared.squareSupported == false || CloudSession.shared.nickname == .unsupported }

    /// text：剪藏文件的全文；loadImage：按图片名取本篇 attachments/ 里的图，取不到给 nil
    init(title: String, text: String, loadImage: @escaping (String) async -> Data?) {
        self.title = title
        self.text = text
        self.loadImage = loadImage
        do { flow = CloudClipFlow(prepared: try CloudShare.prepare(text), load: loadImage) } catch { problem = cloudMessage(error) }
    }

    var needsNickname: Bool { CloudSession.shared.nickname == .unset }
    var noteProblem: String? { CloudLimits.noteProblem(note) }
    /// 草稿建好以后附言就定了
    var noteLocked: Bool { hasDraft }
    var submitTitle: String { hasDraft ? "再试一次" : "推荐到广场" }

    func load() async {
        await CloudSession.shared.refreshAccount()
        await CloudStore.shared.probeSquareIfUnknown()
        ready = true
    }

    func saveNickname() async {
        await run { try await CloudSession.shared.setNickname(self.nicknameDraft) }
    }

    func submit() async {
        await run {
            guard let flow = self.flow else { throw CloudFormError(self.problem ?? "这篇不能推荐") }
            let steps = CloudClipFlow.Steps(
                create: { try await CloudStore.shared.createClip($0, note: $1, images: $2) },
                put: { try await CloudStore.shared.putClipImage($0, name: $1, data: $2) },
                publish: { try await CloudStore.shared.publishClip($0) })
            defer { self.hasDraft = flow.draft != nil; self.leftOut = flow.picked?.leftOut }
            _ = try await flow.run(note: self.note, steps: steps) { self.step = $0 }
            self.done = true
        }
    }

    private func run(_ op: () async throws -> Void) async {
        guard !busy else { return }
        busy = true; error = nil
        defer { busy = false; step = nil }
        do { try await op() } catch is CancellationError {} catch {
            self.error = cloudMessage(error)
        }
    }
}

// MARK: 推荐表单（手机、Mac 共用的状态）

/// 一篇文章的推荐：列出已有推荐、写附言、推荐或改附言、撤回自己的。没昵称先设昵称
@MainActor
@Observable
final class CloudRecommendModel {
    let path: String
    /// 推荐的人（最近的在前）
    private(set) var people: [CloudRecommender] = []
    private(set) var count = 0
    private(set) var loaded = false
    private(set) var busy = false
    private(set) var error: String?
    /// 刚做成的事（「已推荐」「已撤回」）
    private(set) var done: String?
    var note = ""
    var nicknameDraft = ""

    init(path: String) { self.path = path }

    var mine: CloudRecommender? { people.first { $0.mine } }
    var needsNickname: Bool { CloudSession.shared.nickname == .unset }
    var noteProblem: String? { CloudLimits.noteProblem(note) }
    var submitTitle: String { mine == nil ? "推荐" : "更新附言" }

    func load() async {
        await CloudSession.shared.refreshAccount()
        do {
            let r = try await CloudStore.shared.recommendations(path)
            people = r.items; count = r.count; loaded = true; error = nil
            if let m = mine, note.isEmpty { note = m.note }
        } catch is CancellationError {
        } catch {
            // 取不到已有的推荐：不显示表单（否则看不出自己推荐过，空附言会盖掉原来的），只给「重试」
            self.error = cloudMessage(error)
        }
    }

    /// 已有的推荐没取到
    var loadFailed: Bool { !loaded && error != nil }

    func saveNickname() async {
        await run { try await CloudSession.shared.setNickname(self.nicknameDraft) }
    }

    func submit() async {
        let was = mine != nil
        if await run({ try await CloudStore.shared.recommend(self.path, note: self.note) }) {
            done = was ? "附言已更新" : "已推荐"
            await load()
        }
    }

    func withdraw() async {
        if await run({ try await CloudStore.shared.unrecommend(self.path) }) {
            done = "已撤回"; note = ""
            await load()
        }
    }

    @discardableResult
    private func run(_ op: () async throws -> Void) async -> Bool {
        guard !busy else { return false }
        busy = true; error = nil; done = nil
        defer { busy = false }
        do { try await op(); return true } catch is CancellationError { return false } catch {
            self.error = cloudMessage(error); return false
        }
    }
}

// MARK: 我的（私有区）：用量、上传、回收区

/// 「我的」栏的写操作和回收区（v0.4）。读清单、读文件仍在各端的界面里（只有 GET）。
/// - 上传只新建（If-None-Match: *），不覆盖、不删；一次只传一个（服务端每个账号同时只收一个大文件）。
/// - 彻底删除只由界面在用户确认后调用；回收区 id 先按服务端的格式核对再拼进网址。
/// - 换服务器、退出登录（generation 变了）：丢掉上一个账号的用量和回收区。
@MainActor
@Observable
final class CloudMine {
    static let shared = CloudMine()

    /// nil：还没取到用量（这时不显示上传和回收区入口）
    private(set) var caps: CloudMineCaps?
    /// 清单要重取时加一（上传、恢复以后）
    private(set) var treeVersion = 0

    private(set) var trash: [CloudTrashItem] = []
    private(set) var trashLoaded = false
    private(set) var trashTruncated = false
    private(set) var trashError: String?
    /// 正在恢复或彻底删除的那一格
    private(set) var trashBusy: String?

    /// 清单里每个文件的 sha（移到回收区时放进 If-Match）
    private var shas: [String: String] = [:]
    /// 正在移到回收区的文件
    private(set) var deleting: String?
    /// 移到回收区失败时给人看的一句话；成功或换账号时清掉
    var notice: String?

    private(set) var uploading = false
    private(set) var uploadStep: String?
    /// 这一次上传每个文件的结果（一行一个）
    private(set) var uploadLog: [String] = []

    private var gen = -1

    private init() {}

    private func sync() {
        let now = CloudSession.shared.generation
        guard now != gen else { return }
        gen = now
        caps = nil; trash = []; trashLoaded = false; trashTruncated = false; trashError = nil; trashBusy = nil
        uploadStep = nil; uploadLog = []
        shas = [:]; deleting = nil; notice = nil
    }

    /// 清单取回来以后记下每个文件的 sha
    func rememberTree(_ body: Data) {
        sync()
        shas = CloudParse.mineShas(body)
    }

    /// 移到回收区。界面要先让用户确认。
    /// generation：确认框打开时的 CloudSession.generation。中途换了账号或服务器，就不删。
    /// 真删成功返回 true；失败的原因放进 notice；取消、换了账号返回 false、不写 notice
    @discardableResult
    func trashFile(_ path: String, generation: Int) async -> Bool {
        guard generation == CloudSession.shared.generation else { return false }
        sync()
        guard deleting == nil, trashBusy == nil, !uploading else { notice = "上一个还没做完，等它做完再删"; return false }
        guard let sha = shas[path] else {
            treeVersion += 1
            notice = "列表已经刷新，请再试一次"
            return false
        }
        let g = gen
        deleting = path
        defer { if g == CloudSession.shared.generation { deleting = nil } }
        do {
            _ = try await CloudSession.shared.authed { try CloudRequest.privateDelete($0, path: path, sha: sha, token: $1) }
            guard g == CloudSession.shared.generation else { return false }
            shas[path] = nil; notice = nil
            treeVersion += 1
            await loadCaps()
            return true
        } catch is CancellationError {
            return false
        } catch {
            guard g == CloudSession.shared.generation else { return false }
            let text: String
            switch error {
            case CloudError.api(404, _, _, _): text = "这个文件已经不在了，列表已刷新"; treeVersion += 1
            case CloudError.api(412, _, _, _): text = "这个文件在别处改过了，没有删。列表已刷新，请再看一眼"; treeVersion += 1
            default: text = cloudMessage(error)
            }
            notice = text
            return false
        }
    }

    /// 新建一条随手记。成功返回 nil（列表会刷新），失败返回给人看的一句话
    func saveJotting(title: String, body: String, generation: Int) async -> String? {
        guard generation == CloudSession.shared.generation else { return "账号已经变了，请重新打开" }
        if let p = CloudMineRules.jottingProblem(title: title, body: body) { return p }
        sync()
        let g = gen
        do {
            _ = try await CloudSession.shared.authed { try CloudRequest.jottingCreate($0, title: title, body: body, token: $1) }
            guard g == CloudSession.shared.generation else { return nil }
            treeVersion += 1
            await loadCaps()
            return nil
        } catch is CancellationError {
            return "已取消"
        } catch CloudError.api(404, _, _, _) {
            return "这台服务器还不支持随手记"
        } catch {
            return cloudMessage(error)
        }
    }

    /// 进「我的」时取用量：有没有回收区、能传哪些类型
    func loadCaps() async {
        sync()
        let g = gen
        do {
            let r = try await CloudSession.shared.authed { try CloudRequest.privateUsage($0, token: $1) }
            guard g == CloudSession.shared.generation else { return }
            caps = try CloudParse.mineCaps(r.body)
        } catch {
            // 取不到用量：不猜，入口先不显示；下次进来或刷新再取
        }
    }

    func loadTrash() async {
        sync()
        let g = gen
        do {
            let r = try await CloudSession.shared.authed { try CloudRequest.privateTrash($0, token: $1) }
            guard g == CloudSession.shared.generation else { return }
            let list = try CloudParse.trash(r.body)
            trash = list.items; trashTruncated = list.truncated; trashError = nil; trashLoaded = true
            if let d = list.retentionDays { caps?.trashDays = d }
        } catch CloudError.api(404, "not_found", _, _) {
            caps?.trashDays = nil          // 服务器没有回收区：收起入口
            trash = []; trashLoaded = true; trashError = nil
        } catch is CancellationError {
        } catch {
            trashError = cloudMessage(error)
        }
    }

    /// 放回原位置。成功返回 nil，失败返回给人看的一句话
    func restore(_ item: CloudTrashItem) async -> String? {
        await trashOp(item) { try CloudRequest.privateTrashRestore($0, id: item.id, token: $1) }
    }

    /// 彻底删除。界面必须先让用户确认（「彻底删除后不能恢复」）
    func purge(_ item: CloudTrashItem) async -> String? {
        await trashOp(item) { try CloudRequest.privateTrashPurge($0, id: item.id, token: $1) }
    }

    private func trashOp(_ item: CloudTrashItem, _ make: (CloudEndpoint, String) throws -> CloudRequestSpec) async -> String? {
        guard trashBusy == nil else { return "上一个还没做完" }
        sync()
        // 换了账号或服务器：sync() 已清空回收区，旧账号的条目不发请求
        guard trash.contains(where: { $0.id == item.id }) else { return "回收区已经刷新，请重新打开" }
        let g = gen
        trashBusy = item.id
        defer { trashBusy = nil }
        do {
            _ = try await CloudSession.shared.authed(make)
            guard g == CloudSession.shared.generation else { return nil }
            trash.removeAll { $0.id == item.id }
            treeVersion += 1
            await loadCaps()
            return nil
        } catch is CancellationError {
            return nil
        } catch {
            if case CloudError.api(404, "not_found", _, _) = error { trash.removeAll { $0.id == item.id } }  // 已经不在了（过期清掉、别处删了）
            return cloudMessage(error)
        }
    }

    /// 把选好的文件一个一个传到 folder 下面。只新建，同名的不覆盖。
    /// 先按 upload_types 挡住类型不收、超过上限的，不读也不传
    /// generation：表单打开时的 CloudSession.generation。中途换了账号或服务器，就不传
    func upload(_ urls: [URL], to folder: String, generation: Int) async {
        guard !uploading, generation == CloudSession.shared.generation else { return }
        sync()
        let g = gen
        uploading = true; uploadLog = []
        defer { uploading = false; uploadStep = nil }
        var created = 0
        for (i, url) in urls.enumerated() {
            guard g == CloudSession.shared.generation else { return }
            let name = url.lastPathComponent.precomposedStringWithCanonicalMapping
            let caps = self.caps ?? .legacy()
            uploadStep = urls.count > 1 ? "正在上传 \(i + 1)/\(urls.count)：\(name)" : "正在上传：\(name)"
            let scoped = url.startAccessingSecurityScopedResource()
            defer { if scoped { url.stopAccessingSecurityScopedResource() } }
            guard let size = (try? url.resourceValues(forKeys: [.fileSizeKey]))?.fileSize else {
                uploadLog.append("「\(name)」：读不到这个文件"); continue
            }
            if let p = CloudMineRules.problem(name: name, size: size, caps: caps) { uploadLog.append(p); continue }
            guard let dest = CloudMineRules.destination(folder: folder, name: name) else {
                uploadLog.append("「\(name)」：文件名或文件夹层数不合规，没有上传"); continue
            }
            guard let data = try? Data(contentsOf: url, options: .mappedIfSafe), data.count == size else {
                uploadLog.append("「\(name)」：读不到这个文件"); continue
            }
            do {
                _ = try await CloudSession.shared.authed { try CloudRequest.privateUpload($0, path: dest, data: data, token: $1) }
                uploadLog.append("「\(name)」已上传")
                created += 1
            } catch is CancellationError {
                return
            } catch CloudError.api(400, "not_markdown", _, _) {
                self.caps = caps.markdownOnly()
                uploadLog.append("「\(name)」：这个服务器只收 .md 文件")
            } catch CloudError.api(_, "too_large", _, _) {
                uploadLog.append("「\(name)」太大了，服务器没收")
            } catch {
                uploadLog.append("「\(name)」：" + cloudMessage(error))
                // 登录过期、连不上、空间满：后面的也传不上，停下
                if case CloudError.api(_, let code, _, _) = error, !["quota_exceeded", "too_many_entries", "busy"].contains(code) { continue }
                break
            }
        }
        if created > 0 && g == CloudSession.shared.generation {
            treeVersion += 1
            await loadCaps()
        }
    }
}

// MARK: 公共文章上的批注和「N 人划过」（v0.7，docs/云端规格/v0.7-社交与数据主权.md 第三节）

/// 接口调用。每个函数只发一次请求，返回解析好的模型；失败抛 CloudError（用 cloudMessage 取中文），本地检查没过抛 CloudFormError。
/// 不缓存、不写盘、不写日志：笔记原文只在内存里。
/// 公开笔记回 403 nickname_required：记下本机昵称过时了，抛「公开之前要先在设置里设昵称」。
/// 不含 PUT /public-notes/highlights（个人版的整篇划线上行，v0.8 批 8）。
@MainActor
enum CloudNotesAPI {
    private static func call<T>(_ make: (CloudEndpoint, String) throws -> CloudRequestSpec, _ parse: (Data) throws -> T) async throws -> T {
        do {
            let r = try await CloudSession.shared.authed(make)
            return try parse(r.body)
        } catch CloudError.api(403, "nickname_required", _, _) {
            CloudSession.shared.markNicknameUnset()
            throw CloudFormError(CloudNoteRules.nicknameText)
        }
    }

    /// 一篇文章的社交信息。path 是公共库里的路径（.md）
    static func view(path: String) async throws -> CloudNotesView {
        try await call({ try CloudRequest.publicNotes($0, path: path, token: $1) }, CloudParse.notesView)
    }

    /// 划线。quote 是选中的原文，before 是它前面的几个字（用 PublicNoteRules.before 取）。同一段再划一次，服务端返回已有的那条
    static func highlight(path: String, quote: String, before: String) async throws -> CloudMyNote {
        if let p = CloudNoteRules.quoteProblem(quote) { throw CloudFormError(p) }
        return try await call({ try CloudRequest.publicNoteCreate($0, path: path, kind: .highlight, quote: quote, before: before, text: nil, token: $1) },
                              CloudParse.myNote)
    }

    /// 批注：划一段，写一句话
    static func note(path: String, quote: String, before: String, text: String) async throws -> CloudMyNote {
        if let p = CloudNoteRules.quoteProblem(quote) { throw CloudFormError(p) }
        if let p = CloudNoteRules.textProblem(kind: .note, text: text) { throw CloudFormError(p) }
        return try await call({ try CloudRequest.publicNoteCreate($0, path: path, kind: .note, quote: quote, before: before, text: text, token: $1) },
                              CloudParse.myNote)
    }

    /// 读后感：每篇每人一条（已经有：409 reflection_exists，请改用 update）
    static func reflection(path: String, text: String) async throws -> CloudMyNote {
        if let p = CloudNoteRules.textProblem(kind: .reflection, text: text) { throw CloudFormError(p) }
        return try await call({ try CloudRequest.publicNoteCreate($0, path: path, kind: .reflection, quote: nil, before: nil, text: text, token: $1) },
                              CloudParse.myNote)
    }

    /// 改文字或可见范围。text 的上限看这条笔记的种类，所以种类也要给
    static func update(id: String, kind: CloudNoteKind, text: String? = nil, visibility: String? = nil) async throws -> CloudMyNote {
        if let text, let p = CloudNoteRules.textProblem(kind: kind, text: text) { throw CloudFormError(p) }
        return try await call({ try CloudRequest.publicNoteUpdate($0, id: id, text: text, visibility: visibility, token: $1) }, CloudParse.myNote)
    }

    static func delete(id: String) async throws {
        try await call({ try CloudRequest.publicNoteDelete($0, id: id, token: $1) }, { _ in () })
    }

    /// 我所有的笔记，一页 50 条。第一页 before 给 nil，往后用上一页的 next
    static func mine(before: String?) async throws -> CloudNotePage {
        try await call({ try CloudRequest.publicNotesMine($0, before: before, token: $1) }, CloudParse.notesMine)
    }

    /// 我的划线算不算进别人看到的「N 人划过」
    static func countHighlights() async throws -> Bool {
        try await call({ try CloudRequest.socialGet($0, token: $1) }, CloudParse.social)
    }

    @discardableResult
    static func setCountHighlights(_ on: Bool) async throws -> Bool {
        try await call({ try CloudRequest.socialSet($0, countHighlights: on, token: $1) }, CloudParse.social)
    }
}

/// 服务端的模型 + 本地的文章源文本 → 源文本里的范围。PublicSkeleton.swift 不依赖 Cloud 模型，这里接上
extension CloudNotesView {
    /// md：这篇文章的源文本（GET /public/file 取到的正文）。骨架长度、sha 对得上才信服务端的下标
    func doc(md: String) -> PublicNoteDoc { PublicNoteDoc(md: md, server: (skeleton.length, skeleton.sha)) }
}

extension CloudMyNote {
    /// 在 doc.skeleton.source（NFC 文本）里的范围（标量下标）。nil：原文已变，或是读后感。before：本地存了前文才有
    func range(in doc: PublicNoteDoc, before: String = "") -> Range<Int>? {
        kind == CloudNoteKind.reflection.rawValue ? nil : doc.range(quote: quote, start: start, end: end, before: before)
    }
}

extension CloudOtherNote {
    func range(in doc: PublicNoteDoc) -> Range<Int>? {
        kind == CloudNoteKind.reflection.rawValue ? nil : doc.range(quote: quote, start: start, end: end)
    }
}

extension CloudPeopleRange {
    /// 下标不可信时 nil：这一段没有可搜的字，只能不画
    func range(in doc: PublicNoteDoc) -> Range<Int>? { doc.peopleRange(start: start, end: end) }
}

// MARK: 账号：导出我的数据、注销账号（v0.7 批 7b、7c，docs/云端规格/v0.7-社交与数据主权.md 第四、五节）

/// 接口调用。每个函数只发一次请求；失败抛 CloudFormError（中文，用 cloudMessage 取）。
/// 账号在注销中时，被服务端拒绝的请求不会发出，也不会抛错：抛 CancellationError（调用处静默丢弃），状态在 CloudSession.closing。
/// 密码只放请求体，不进日志、不存盘、不进错误文字；zip 内容只落在临时文件里，由调用的人移走。
@MainActor
enum CloudAccountAPI {
    private static func call<T>(_ action: CloudAccountText.Action, _ run: () async throws -> T) async throws -> T {
        do {
            return try await run()
        } catch let e as CloudError {
            if e == .unauthorized { throw e }                           // 登录过期：照常走（authed 已清登录）
            throw CloudFormError(CloudAccountText.message(e, action: action))
        }
    }

    /// GET /account：本人信息。注销中带 closing；结果记进 CloudSession（进入、退出注销中状态）
    @discardableResult
    static func info() async throws -> CloudAccountInfo {
        let r = try await CloudSession.shared.authed { try CloudRequest.account($0, token: $1) }
        let a = try CloudParse.account(r.body)
        CloudSession.shared.applyAccount(a)
        return a
    }

    /// 申请注销。密码不能空。成功：账号进注销中，返回清除日期
    @discardableResult
    static func requestClosing(password: String) async throws -> CloudClosing {
        if password.isEmpty { throw CloudFormError(CloudAccountText.passwordRequired) }
        return try await call(.close) {
            let r = try await CloudSession.shared.authed { try CloudRequest.closeAccount($0, password: password, token: $1) }
            let c = try CloudParse.closingState(r.body)
            CloudSession.shared.closingRequested(c)
            return c
        }
    }

    /// 取消注销。成功：账号回到正常，云端页重新加载
    static func cancelClosing(password: String) async throws {
        if password.isEmpty { throw CloudFormError(CloudAccountText.passwordRequired) }
        try await call(.cancel) {
            _ = try await CloudSession.shared.authed { try CloudRequest.cancelClosing($0, password: password, token: $1) }
            CloudSession.shared.closingCancelled()
        }
    }

    /// 导出我的数据：下载 zip 到临时文件，返回文件和服务端建议的文件名。progress 是已下载的字节数（后台线程）。
    /// 注销中也能导出。409 export_running、503 export_busy、429（24 小时内最多 3 次）有专门的话
    static func export(progress: @escaping @Sendable (Int64) -> Void) async throws -> CloudDownload {
        try await call(.export) {
            try await CloudSession.shared.authedDownload(progress: progress) { try CloudRequest.exportAccount($0, token: $1) }
        }
    }
}
