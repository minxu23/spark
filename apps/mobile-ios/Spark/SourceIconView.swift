import SwiftUI
import UIKit

/// 来源图标：电脑上给来源选的图标（规格 §6.4 set_icon）显示在书架的来源行和节目页的头上。
/// - 只有 GET /api/v1/sources 里带 icon_v 的来源才有图标；没有就不显示，也不留空位。
/// - 图标存在 Application Support/source-icons/，文件名含 icon_v；icon_v 变了重取，服务端不再有的删掉。
/// - 不在家连不上电脑时用磁盘上的图标，不报错、不提示。
/// 规则（解析、文件名、取舍）在 SourceIcon.swift。
@MainActor
@Observable
final class SourceIconStore {
    static let shared = SourceIconStore()

    /// 手机上有图的来源（NFC rel）→ icon_v
    private(set) var versions: [String: Int64] = [:]
    @ObservationIgnored private var memory: [String: UIImage] = [:]
    @ObservationIgnored private var inFlight = false
    @ObservationIgnored private var lastTry: Date?
    /// 两次联网之间至少隔这么久（秒）：书架和节目页都会调，别每次进页面都问电脑
    private static let minGap: TimeInterval = 60

    init() { versions = Self.loadIndex() }

    nonisolated static var dir: URL {
        Fixture.support(URL.applicationSupportDirectory).appending(path: "source-icons", directoryHint: .isDirectory)
    }
    private nonisolated static var indexURL: URL { dir.appending(path: "index.json") }

    func has(_ rel: String) -> Bool { versions[SourceIconCore.key(rel)] != nil }

    func image(_ rel: String) -> UIImage? {
        let k = SourceIconCore.key(rel)
        guard let v = versions[k] else { return nil }
        let mk = "\(k)#\(v)"
        if let m = memory[mk] { return m }
        guard let data = try? Data(contentsOf: Self.dir.appending(path: SourceIconCore.fileName(rel: k, v: v))),
              let img = UIImage(data: data) else { return nil }
        memory[mk] = img
        return img
    }

    // MARK: 磁盘

    /// 索引 {"version":1,"items":{rel: icon_v}}；只留文件还在的。坏文件读成空
    private static func loadIndex() -> [String: Int64] {
        guard let data = try? Data(contentsOf: indexURL),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any], obj["version"] as? Int == 1,
              let items = obj["items"] as? [String: Any] else { return [:] }
        var out: [String: Int64] = [:]
        for (rel, any) in items {
            guard let v = (any as? NSNumber)?.int64Value, v > 0,
                  FileManager.default.fileExists(atPath: dir.appending(path: SourceIconCore.fileName(rel: rel, v: v)).path) else { continue }
            out[SourceIconCore.key(rel)] = v
        }
        return out
    }

    private func saveIndex() {
        let fm = FileManager.default
        try? fm.createDirectory(at: Self.dir, withIntermediateDirectories: true)
        let obj: [String: Any] = ["version": 1, "items": versions]
        guard let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]) else { return }
        try? data.write(to: Self.indexURL, options: .atomic)
        // 图标是能重新取的：不进 iCloud 备份
        var url = Self.dir
        var rv = URLResourceValues(); rv.isExcludedFromBackup = true
        try? url.setResourceValues(rv)
    }

    /// 删这个来源（前缀）的缓存文件；keep 是要留的那个文件名
    private func removeFiles(prefix: String, keep: String? = nil) {
        let fm = FileManager.default
        for name in (try? fm.contentsOfDirectory(atPath: Self.dir.path)) ?? [] where name != keep {
            if SourceIconCore.parseFileName(name)?.prefix == prefix { try? fm.removeItem(at: Self.dir.appending(path: name)) }
        }
    }

    // MARK: 联网

    /// 问电脑哪些来源有自选图标，缺的、icon_v 变了的重取，没有的删。没配对、连不上、响应看不懂：什么都不动。
    /// 同步完、打开书架和节目页时调；force 跳过「至少隔 60 秒」
    func refresh(force: Bool = false) async {
        guard !inFlight, let link = ServerPairing.load() else { return }
        if !force, let t = lastTry, Date().timeIntervalSince(t) < Self.minGap { return }
        inFlight = true
        lastTry = Date()
        defer { inFlight = false }
        let client = ServerClient(link, preferred: ServerPairing.lastHost)
        guard let resp = try? await client.send("GET", "/api/v1/sources", headers: ["Accept": "application/json"],
                                                idle: ServerLinkCore.connectTimeout, total: 15),
              resp.status == 200, let fresh = SourceIconCore.parse(resp.body) else { return }
        if let host = client.lastHost { ServerPairing.lastHost = host }
        let (fetch, drop) = SourceIconCore.plan(have: versions, fresh: fresh)
        var changed = false
        for rel in drop {
            versions[rel] = nil
            removeFiles(prefix: SourceIconCore.prefix(rel))
            changed = true
        }
        for rel in fetch {
            guard let v = fresh[rel] else { continue }
            guard let r = try? await client.send("GET", "/api/v1/sources/cover", query: SourceIconCore.coverQuery(rel: rel, v: v),
                                                 headers: ["Accept": "image/png"],
                                                 idle: ServerLinkCore.connectTimeout, total: 15),
                  r.status == 200, SourceIconCore.isPNG(r.body), UIImage(data: r.body) != nil else { continue }   // 这张没取到：下次再试
            try? FileManager.default.createDirectory(at: Self.dir, withIntermediateDirectories: true)
            let name = SourceIconCore.fileName(rel: rel, v: v)
            guard (try? r.body.write(to: Self.dir.appending(path: name), options: .atomic)) != nil else { continue }
            removeFiles(prefix: SourceIconCore.prefix(rel), keep: name)
            versions[rel] = v
            changed = true
        }
        if changed {
            memory = memory.filter { k, _ in versions.contains { k == "\($0.key)#\($0.value)" } }
            saveIndex()
        }
    }
}

/// 来源图标：装饰用，VoiceOver 不读（来源名在旁边的文字里）。没有图标时什么都不画，
/// 所以调用处写 `if SourceIconStore.shared.has(rel) { SourceIconView(rel: rel) }`，行里不留空位。
struct SourceIconView: View {
    let rel: String
    /// 随 Dynamic Type 放大；行里 36，节目页头 56
    @ScaledMetric private var size: CGFloat
    private let store = SourceIconStore.shared

    init(rel: String, size: CGFloat = 36) {
        self.rel = rel
        _size = ScaledMetric(wrappedValue: size, relativeTo: .body)
    }

    var body: some View {
        if let ui = store.image(rel) {
            Image(uiImage: ui)
                .resizable().interpolation(.high).scaledToFit()
                .frame(width: size, height: size)
                .clipShape(RoundedRectangle(cornerRadius: size * 0.22, style: .continuous))
                .accessibilityHidden(true)
        }
    }
}
