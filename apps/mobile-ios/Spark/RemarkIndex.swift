import Foundation

/// 备注索引（手机只读）：笔记库里的 Spark/.remarks.json，由电脑写。规格 docs/规格-备注与智能助手.md §3.2。
/// 只依赖 Foundation，能用 swiftc 单独编；tests/test_remarks_ios.py 按场景跑。
///
/// 播客单集、演讲、旧写法信息文章的备注在 items 里，键是处理记录的条目 id（不用路径：改名、挪文件都不变）；
/// 节目、信息源、会议、来源文件夹的备注在 sources 里，键是文件夹相对 Spark/ 的路径。
/// 剪藏、论文、剪藏写法的信息文章的备注在文件头里，不在这个文件里（RemarkOps.headNote 读）。
struct RemarkIndex: Equatable {
    struct Item: Equatable {
        var folder: String
        var note: String
    }
    struct Source: Equatable {
        var note: String
        var name: String
    }

    static let filePath = "Spark/.remarks.json"

    var items: [String: Item] = [:]
    var sources: [String: Source] = [:]
    /// 文件坏了或版本号更高：读当空（界面提示一次）
    private(set) var unreadable = false

    init() {}

    /// 坏文件、顶层不是对象、version 不是整数 1：当空索引。合法对象里类型不对的那一项丢掉，其余照用
    init(json text: String?) {
        guard let text, !text.isEmpty else { return }
        guard text.unicodeScalars.first != "\u{feff}",   // Python 的 json 不收 BOM
              let obj = try? JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any] else { unreadable = true; return }
        if let v = obj["version"] {
            guard let n = v as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID(), !CFNumberIsFloatType(n), n.intValue == 1 else { unreadable = true; return }
        }
        if let d = obj["items"] as? [String: Any] {
            for (id, v) in d {
                guard let r = v as? [String: Any], let note = r["note"] as? String, !note.isEmpty else { continue }
                items[id] = Item(folder: Self.nfc(r["folder"] as? String ?? ""), note: note)
            }
        }
        if let d = obj["sources"] as? [String: Any] {
            for (rel, v) in d {
                guard let r = v as? [String: Any], let note = r["note"] as? String, !note.isEmpty else { continue }
                sources[Self.nfc(rel)] = Source(note: note, name: r["name"] as? String ?? "")
            }
        }
    }

    /// NFC 与 NFD 写法的同一路径认作同一个键
    static func nfc(_ s: String) -> String { s.precomposedStringWithCanonicalMapping }

    private static func isUnder(_ child: String, _ parent: String) -> Bool { !parent.isEmpty && child.hasPrefix(parent + "/") }

    // MARK: 取

    /// 一期（条目）的备注。folder：这一期现在所在的来源文件夹（相对 Spark/）；exists：某个文件夹现在还在不在（相对 Spark/）。
    /// 规则 3：记录里的 folder 等于现在的，是这一篇；不等、而且那个目录还在，不是这一篇（另一个文件夹里同 id 的一期）；
    /// 目录已经不在（被合并、改名）、或和现在的互为父子目录（大会录像按专题整理），认作这一篇。找不到返回空串
    func itemNote(folder: String, id: String, exists: (String) -> Bool) -> String {
        guard let r = items[id] else { return "" }
        let here = Self.nfc(folder)
        if r.folder == here || r.folder.isEmpty { return r.note }
        if Self.isUnder(r.folder, here) || Self.isUnder(here, r.folder) { return r.note }
        return exists(r.folder) ? "" : r.note
    }

    /// 来源文件夹的备注。按路径找；找不到、而且这个路径的目录又是现在才有的：
    /// 找「记录里的路径已经不存在、文件夹名相同」的那一条，要唯一（同名的现有来源不止这一个、或旧记录有多条都不猜）。
    /// existing：全库现有的来源文件夹（相对 Spark/），用来判断「同名只有这一个」
    func sourceNote(rel: String, exists: (String) -> Bool, existing: () -> [String]) -> String {
        let key = Self.nfc(rel)
        if let s = sources[key] { return s.note }
        guard !sources.isEmpty else { return "" }
        let name = (key as NSString).lastPathComponent
        guard !name.isEmpty else { return "" }
        guard existing().map(Self.nfc).filter({ ($0 as NSString).lastPathComponent == name }).count == 1 else { return "" }
        let hits = sources.filter { k, s in k != key && !exists(k) && (s.name.isEmpty ? (k as NSString).lastPathComponent : Self.nfc(s.name)) == name }
        return hits.count == 1 ? hits.first!.value.note : ""
    }
}
