import Foundation
import CryptoKit

/// 来源图标的规则（只用 Foundation、CryptoKit，tests/test_source_icon_ios.py 用 swiftc 单独编出来跑）。
/// 规格 docs/规格-备注与智能助手.md §6.4 set_icon「缓存失效」：
/// - GET /api/v1/sources 的行里，有自选图标才带 icon_v（毫秒整数）；没有就没有这个键。
/// - 图标地址 /api/v1/sources/cover?rel=…&v=<icon_v>；服务端忽略 v，手机的磁盘缓存键含 v。
/// - 手机只给「有 icon_v 的来源」取图。没有自选图标的来源保持原样，不取封面。
/// 联网和界面在 SourceIconView.swift。
enum SourceIconCore {
    /// 一张图最大这么多字节（规格：256×256 PNG，最大 256 KB）
    static let maxBytes = 256 * 1024

    /// 来源键：服务端用 NFC 的 rel；手机文件名可能是别的写法，统一成 NFC 再比
    static func key(_ rel: String) -> String { rel.precomposedStringWithCanonicalMapping }

    /// GET /api/v1/sources 的响应体 → 有自选图标的来源 [NFC rel: icon_v]。
    /// 响应不是预期的形状返回 nil（调用方保留旧缓存）；形状对但没有一行有 icon_v 返回空表（调用方清掉旧图标）。
    /// icon_v 只收正整数（布尔、小数、负数、字符串都不收）
    static func parse(_ data: Data) -> [String: Int64]? {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let rows = obj["sources"] as? [Any] else { return nil }
        var out: [String: Int64] = [:]
        for case let row as [String: Any] in rows {
            guard let rel = row["rel"] as? String, !rel.isEmpty, let v = version(row["icon_v"]) else { continue }
            out[key(rel)] = v
        }
        return out
    }

    private static func version(_ any: Any?) -> Int64? {
        guard let n = any as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID() else { return nil }
        let d = n.doubleValue
        guard d > 0, d == d.rounded(), d < 9e15 else { return nil }
        return n.int64Value
    }

    /// 取图的查询串（不带 ?）：rel=…&v=…
    static func coverQuery(rel: String, v: Int64) -> String {
        let allowed = CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~/")
        return "rel=\(rel.addingPercentEncoding(withAllowedCharacters: allowed) ?? "")&v=\(v)"
    }

    /// 磁盘缓存的文件名：<rel 的 SHA-256 前 20 位>-<icon_v>.png。icon_v 变了就是另一个文件，旧的随后删
    static func fileName(rel: String, v: Int64) -> String { "\(prefix(rel))-\(v).png" }

    static func prefix(_ rel: String) -> String {
        SHA256.hash(data: Data(key(rel).utf8)).prefix(10).map { String(format: "%02x", $0) }.joined()
    }

    /// 是不是 PNG（文件头 8 字节）且不超上限
    static func isPNG(_ data: Data) -> Bool {
        data.count > 8 && data.count <= maxBytes && data.prefix(8) == Data([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A])
    }

    /// 服务端现在的表 fresh 对手机已缓存的表 have：要取的来源、要删的来源（服务端已经没有自选图标）
    static func plan(have: [String: Int64], fresh: [String: Int64]) -> (fetch: [String], drop: [String]) {
        let fetch = fresh.filter { have[$0.key] != $0.value }.keys.sorted()
        let drop = have.keys.filter { fresh[$0] == nil }.sorted()
        return (fetch, drop)
    }

    /// 缓存目录里的文件名 → (前缀, icon_v)；写法不对返回 nil
    static func parseFileName(_ name: String) -> (prefix: String, v: Int64)? {
        guard name.hasSuffix(".png") else { return nil }
        let parts = name.dropLast(4).split(separator: "-", maxSplits: 1)
        guard parts.count == 2, parts[0].count == 20, let v = Int64(parts[1]), v > 0 else { return nil }
        return (String(parts[0]), v)
    }
}
