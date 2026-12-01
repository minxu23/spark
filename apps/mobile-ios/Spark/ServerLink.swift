import Foundation
import Observation
import Security

/// 跟电脑服务端（设备入口）的配对信息（阶段 E1）。
///
/// 数据线同步时，电脑把连接信息写进 App Group 的 Library/Caches/Spark/server-link/server.json
/// （core/cable_sync.push_server_link；放在 Caches 下，不进 iCloud 和本机备份）。
/// 收、存、忘的规则在 ServerPairingStore（ServerPairingStore.swift）：令牌和证书指纹存钥匙串，
/// 地址和端口存 UserDefaults，收完删掉明文文件。
/// 令牌只在钥匙串和请求头里：不写 UserDefaults、不打印、不进崩溃记录、不上传。
/// 只在家里局域网直连电脑。出门时连不上，不回退到别的方式。
enum ServerPairing {
    /// 电脑推来的连接信息文件。不用 SharedStore.groupDir：那个在 Library/Spark/ 下，会进备份
    static var linkFileURL: URL? {
        Fixture.groupContainer(FileManager.default.containerURL(forSecurityApplicationGroupIdentifier: SharedStore.groupID))?
            .appending(path: "Library/Caches/Spark/server-link/server.json")
    }

    private static var store: ServerPairingStore {
        ServerPairingStore(secrets: KeychainSecretStore(), defaults: .standard, linkFile: linkFileURL)
    }

    static var hasPending: Bool { !Fixture.isOn && store.hasPending }

    /// 样例库模式：钥匙串不读不写，当作没有文件
    static func importPending() -> Result<Void, ServerAPIError>? {
        if Fixture.isOn { return nil }
        return store.importPending()
    }

    static func load() -> ServerLinkInfo? {
        if Fixture.isOn { return nil }
        return store.load()
    }

    static func forget() {
        if Fixture.isOn { return }
        store.forget()
    }

    static var lastHost: String? {
        get { Fixture.isOn ? nil : store.lastHost }
        set { if !Fixture.isOn { store.lastHost = newValue } }
    }
}

/// 钥匙串里的令牌和证书指纹。只在这台设备上、第一次解锁后可读：不进 iCloud 钥匙串，不随备份迁到别的设备
struct KeychainSecretStore: ServerSecretStore {
    private static let service = "com.minxu.spark.server"

    func read() -> Data? {
        if Fixture.isOn { return nil }
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: Self.service,
                                kSecReturnData as String: true, kSecMatchLimit as String: kSecMatchLimitOne]
        var out: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess else { return nil }
        return out as? Data
    }

    func write(_ data: Data) -> String? {
        if Fixture.isOn { return "样例库模式不读写钥匙串" }
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: Self.service,
                                kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
                                kSecValueData as String: data]
        let status = SecItemAdd(q as CFDictionary, nil)
        return status == errSecSuccess ? nil : "存不进钥匙串（\(status)）"
    }

    func delete() {
        if Fixture.isOn { return }
        SecItemDelete([kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: Self.service] as CFDictionary)
    }
}

/// 「设置」页「电脑服务端」那一块的状态。只在打开设置页、收到新的连接信息、点「重新检查」时连一次，不在后台反复试。
///
/// 代次（generation）：「忘记这台电脑」、收下新的连接信息都会加 1。一次检查开始时记下代次，
/// await 回来代次变了就丢掉这次的结果（不写回旧状态、不记上次连上的地址）。
/// 检查进行中收下了新的连接信息：这次结束后再补查一次。
@MainActor
@Observable
final class ServerStatus {
    static let shared = ServerStatus()

    enum State: Equatable {
        case unpaired
        case checking
        case connected(version: String, host: String)
        case unreachable
        case certMismatch
        case tooOld(String)
        case failed(String)
    }

    private(set) var state: State = ServerPairing.load() == nil ? .unpaired : .unreachable
    private(set) var checkedAt: Date?
    /// 最近一次收连接信息出的问题（文件不对、存不进钥匙串）
    private(set) var importProblem: String?
    private var generation = 0
    private var inFlight = false
    private var recheck = false

    /// 有新的连接信息就收下、连一次。回到前台、数据线清单变了时调；没有文件时什么都不做
    func importIfPresent() {
        guard ServerPairing.hasPending, let result = ServerPairing.importPending() else { return }
        switch result {
        case .success: importProblem = nil
        case .failure(let e): importProblem = e.message
        }
        ServerTasks.setPaired(ServerPairing.load() != nil)   // 分享扩展按它决定任务进不进服务端队列（E3）
        generation += 1
        if inFlight { recheck = true } else { Task { await refresh() } }
    }

    func refresh() async {
        if inFlight { return }
        guard let link = ServerPairing.load() else { state = .unpaired; return }
        inFlight = true
        let gen = generation
        state = .checking
        let (next, host) = await Self.check(link, preferred: ServerPairing.lastHost)
        inFlight = false
        if gen == generation {
            if let host { ServerPairing.lastHost = host }
            state = next
            checkedAt = .now
        } else if state == .checking {
            // 检查期间换了配对：这次的结果作废；补查之前先别显示「正在连接」
            state = ServerPairing.load() == nil ? .unpaired : .unreachable
        }
        if recheck {
            recheck = false
            await refresh()
        }
    }

    /// 连一次：health 再 info。返回状态和这次连上的地址（没连上是 nil）
    private nonisolated static func check(_ link: ServerLinkInfo, preferred: String?) async -> (State, String?) {
        let client = ServerClient(link, preferred: preferred)
        do {
            _ = try await client.health()
            let info = try await client.info()
            if ServerLinkCore.tooOld(info) {
                return (.tooOld("电脑上的 Spark 要求更新的手机 App（接口版本至少 \(info.minClientVersion)，这台是 \(ServerLinkCore.clientFormatVersion)）。请更新 App"),
                        client.lastHost)
            }
            return (.connected(version: info.serverVersion, host: client.lastHost ?? ""), client.lastHost)
        } catch let e as ServerAPIError {
            switch e {
            case .unreachable: return (.unreachable, nil)
            case .certMismatch: return (.certMismatch, nil)
            case .clientTooOld(let m): return (.tooOld(m), client.lastHost)
            default: return (.failed(e.message), client.lastHost)
            }
        } catch {
            return (.failed("连接出错"), client.lastHost)
        }
    }

    func forget() {
        generation += 1
        recheck = false
        ServerPairing.forget()
        ServerTasks.setPaired(false)   // 以后的任务走原来的路；队里没交的下次发队时交回原来的路（E3）
        importProblem = nil
        state = .unpaired
        checkedAt = nil
    }

    var paired: Bool { state != .unpaired }

    /// 一行状态
    var title: String {
        switch state {
        case .unpaired: return "未配对"
        case .checking: return "正在连接…"
        case .connected(let v, _): return v.isEmpty ? "已连接" : "已连接（服务端 \(v)）"
        case .unreachable: return "连不上"
        case .certMismatch: return "证书不对"
        case .tooOld: return "版本过低"
        case .failed: return "出错了"
        }
    }

    /// 状态下面的说明
    var detail: String {
        switch state {
        case .unpaired: return importProblem ?? "电脑上打开「设备入口」并重启 Spark 后，用数据线同步一次就会配对"
        case .checking: return ""
        case .connected(_, let host): return host.isEmpty ? "" : "经 \(host)"
        case .unreachable: return ServerAPIError.unreachable.message
        case .certMismatch: return ServerAPIError.certMismatch.message
        case .tooOld(let m): return m
        case .failed(let m): return m
        }
    }
}
