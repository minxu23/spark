import Foundation

/// 存配对信息的钥匙串那一层。App 里是 KeychainSecretStore（ServerLink.swift）；对照测试换成内存里的替身
protocol ServerSecretStore {
    func read() -> Data?
    /// 存进去。成功返回 nil，失败返回给人看的原因
    func write(_ data: Data) -> String?
    func delete()
}

/// 跟电脑服务端的配对信息怎么收、怎么存、怎么忘（阶段 E1）。
/// - 令牌和证书指纹只存进 secrets（钥匙串）；地址、端口、上次连上的地址存 defaults。
/// - importPending 读电脑推来的 server.json，收下后删掉。解不开、存不进钥匙串时也删：
///   令牌不在明文文件里过夜，重新数据线同步一次就又有了。解不开时原来的配对不动。
/// 只用 Foundation：tests/test_server_link_ios.py 跟 ServerAPI.swift 一起单独编出来测。
final class ServerPairingStore {
    let secrets: ServerSecretStore
    let defaults: UserDefaults
    let linkFile: URL?

    static let hostsKey = "server.hosts"
    static let portKey = "server.port"
    static let lastHostKey = "server.lastHost"

    init(secrets: ServerSecretStore, defaults: UserDefaults, linkFile: URL?) {
        self.secrets = secrets
        self.defaults = defaults
        self.linkFile = linkFile
    }

    /// 有没有待收的连接信息文件（只看文件在不在）
    var hasPending: Bool {
        guard let url = linkFile else { return false }
        return FileManager.default.fileExists(atPath: url.path)
    }

    /// 收下电脑推来的连接信息。nil：没有文件；.success：收下了；.failure：文件不对或存不进钥匙串。文件都会删掉
    func importPending() -> Result<Void, ServerAPIError>? {
        guard let url = linkFile, FileManager.default.fileExists(atPath: url.path) else { return nil }
        defer { try? FileManager.default.removeItem(at: url) }
        do {
            let link = try ServerLinkCore.parseLink(try Data(contentsOf: url))
            try save(link)
            return .success(())
        } catch let e as ServerAPIError {
            return .failure(e)
        } catch {
            return .failure(.badLink("读不出来"))
        }
    }

    func load() -> ServerLinkInfo? {
        guard let data = secrets.read(),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: String],
              let token = obj["token"], !token.isEmpty, let fp = obj["fingerprint"], ServerLinkCore.isFingerprint(fp)
        else { return nil }
        let hosts = (defaults.stringArray(forKey: Self.hostsKey) ?? []).filter(ServerLinkCore.validHost)
        let port = defaults.integer(forKey: Self.portKey)
        guard !hosts.isEmpty, (1...65535).contains(port) else { return nil }
        return ServerLinkInfo(token: token, fingerprint: fp, port: port, hosts: hosts)
    }

    func save(_ link: ServerLinkInfo) throws {
        let data = try JSONSerialization.data(withJSONObject: ["token": link.token, "fingerprint": link.fingerprint])
        secrets.delete()
        if let why = secrets.write(data) { throw ServerAPIError.badLink(why) }
        // 地址变了：上次连上的那个可能已经不在里面
        if defaults.stringArray(forKey: Self.hostsKey) != link.hosts || defaults.integer(forKey: Self.portKey) != link.port {
            defaults.removeObject(forKey: Self.lastHostKey)
        }
        defaults.set(link.hosts, forKey: Self.hostsKey)
        defaults.set(link.port, forKey: Self.portKey)
    }

    /// 忘记这台电脑：钥匙串里的令牌和指纹、存下的地址、还没收的连接信息文件都清掉
    func forget() {
        secrets.delete()
        for k in [Self.hostsKey, Self.portKey, Self.lastHostKey] { defaults.removeObject(forKey: k) }
        if let url = linkFile { try? FileManager.default.removeItem(at: url) }
    }

    var lastHost: String? {
        get { defaults.string(forKey: Self.lastHostKey) }
        set { defaults.set(newValue, forKey: Self.lastHostKey) }
    }
}
