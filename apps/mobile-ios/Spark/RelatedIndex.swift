import Foundation

/// 相关推荐（手机只读）：笔记库里的 Spark/.related.json，由电脑算好写进去（core/related.py），手机不算，只读出来显示。
/// 只依赖 Foundation，能用 swiftc 单独编；tests/test_related_ios.py 用同一份输入逐项对照。
///
/// 键和 p 都是一篇的主文件路径（相对 Spark/，同 .tags.json 的 docs 键、TagIndex.mainFile）。
/// 每篇的列表电脑上已经排好序、截好数，手机照原样用。

struct RelatedRef: Equatable, Sendable {
    let path: String
    let reason: String   // 「共同：NBER、中美」；可以是空串
}

struct RelatedIndex: Sendable {
    private var docs: [String: [RelatedRef]] = [:]

    init(json text: String?) {
        // 坏文件、顶层不是对象、version 不是整数 1：当空索引（同 TagIndex）；Python 的 json 不收 BOM
        guard let text, text.unicodeScalars.first != "\u{feff}",
              let obj = try? JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any],
              let v = obj["version"] as? NSNumber, CFGetTypeID(v) != CFBooleanGetTypeID(), !CFNumberIsFloatType(v), v.intValue == 1,
              let d = obj["docs"] as? [String: Any] else { return }
        for (key, value) in d {
            guard let list = value as? [Any] else { continue }
            // 不是对象、p 不是字符串、p 为空或就是这一篇自己的：这一条丢掉，其余照用
            let refs: [RelatedRef] = list.compactMap {
                guard let e = $0 as? [String: Any], let p = e["p"] as? String, !p.isEmpty, p != key else { return nil }
                return RelatedRef(path: p, reason: e["r"] as? String ?? "")
            }
            if !refs.isEmpty { docs[key] = refs }
        }
    }

    func items(for mainPath: String) -> [RelatedRef] { docs[mainPath] ?? [] }

    /// 书架上的路径（Spark/ 开头）→ 索引里用的路径（相对 Spark/）
    static func relative(_ path: String) -> String { path.hasPrefix("Spark/") ? String(path.dropFirst(6)) : path }
}
