import Foundation

/// 手机上有、电脑没有的剪藏图片交给电脑：只走数据线。电脑重新下载图片的网址会过期（微信的带签名网址 403），有的图根本没有网址，
/// 这些图只存在手机上。手机把它们拷一份到 App Group 容器的 Library/Spark/outbox-attachments/<库内路径>
/// （例：Spark/剪藏/attachments/<名>.png → outbox-attachments/Spark/剪藏/attachments/<名>.png，文件名不改），
/// 电脑整个同步时拉走、校验后收下（core/cable_sync，同 receive_pdfs），在同步结果里写回执 attachments：{库内路径: {state, text}}。
/// state：done（收下了或电脑已有）、rejected（电脑明确拒收：路径、名字或内容不对，重传也一样）、failed（这次没拉成，下次再来）。
/// 手机只删回执里点了名、state 是 done 或 rejected 的副本；failed 和没提到的留着。笔记库里的原件这里从不动，只拷不移。
/// 一次最多留 100 份、共 50MB（单张不超过 20MB） 在发件箱里，多的下次同步再拷。电脑清单里 removed 列出的路径（电脑上删了）不交。
/// 电脑端要点（core/cable_sync 实现时照这个）：
/// - 递归列 outbox-attachments/，点开头的文件（.<名字>.partial，手机正在拷）不收；
/// - 空的 attachments/ 文件夹可能留着，不用管；
/// - 回执的键是库内路径，只列这次同步处理过的文件；没列的手机不动；
/// - 单张图超过 20MB 电脑拒收，所以手机不拷这样的文件（maxFileBytes）；
/// - 电脑不核对内容哈希跟文件名（图片名是来源网址的 sha1），手机这边也没有这个检查；
/// - rejected 的路径手机记进 UserDefaults（vault.clipAttRejected），以后不再交。
/// 判断写成纯函数，方便单独编译测试（tests/test_clip_att_outbox_ios.py）。
enum ClipAttOutbox {
    static let dirName = "outbox-attachments"
    static let maxFiles = 100
    static let maxBytes = 50 * 1024 * 1024
    /// 单张图的上限（电脑超过 20MB 拒收），超过的不拷
    static let maxFileBytes = 20 * 1024 * 1024

    /// 只交这个文件夹的 attachments/ 下的图（同 PathRules.isClipImageKey，但只限剪藏）
    static func sendable(_ path: String) -> Bool {
        path.hasPrefix(PathRules.clipFolder + "/attachments/") && PathRules.isClipImageKey(path)
    }

    /// 手机上的剪藏引用了的图的库内路径：{剪藏路径: [正文里引用的 attachments/<名>]} → 去重、排好序、只留可交的
    static func referenced(_ refsByClip: [String: [String]]) -> [String] {
        var out = Set<String>()
        for (clip, refs) in refsByClip {
            guard let folder = PathRules.clipFolderOf(clip), folder == PathRules.clipFolder else { continue }
            for r in refs where sendable("\(folder)/\(r)") { out.insert("\(folder)/\(r)") }
        }
        return out.sorted()
    }

    /// 电脑清单：(files 的路径, removed：{路径: git blob sha})。读不懂是 nil（这时什么都不交）；removed 没有就是空（属性名、类型同 Vault.newCableManifest 的 removed）
    static func parseManifest(_ data: Data?) -> (files: Set<String>, removed: [String: String])? {
        guard let data, let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let files = obj["files"] as? [String: Any] else { return nil }
        return (Set(files.keys), (obj["removed"] as? [String: Any] ?? [:]).compactMapValues { $0 as? String })
    }

    /// 同步结果里的回执 attachments：{库内路径: {state, text}} → 点了名且可以删副本的路径（state 是 done 或 rejected）
    static func receipted(_ attachments: [String: Any]?) -> Set<String> {
        var out = Set<String>()
        for (path, v) in attachments ?? [:] {
            if let s = (v as? [String: Any])?["state"] as? String, s == "done" || s == "rejected" { out.insert(path) }
        }
        return out
    }

    /// 之前记下的拒收路径加上这次回执里 rejected 的：只增不减（文件名不变内容就不变，再交也是被拒）
    static func mergeRejected(stored: Set<String>, receipt: [String: Any]?) -> Set<String> {
        var out = stored
        for (path, v) in receipt ?? [:] where (v as? [String: Any])?["state"] as? String == "rejected" { out.insert(path) }
        return out
    }

    /// 这一轮对账：copy 要拷进发件箱的、drop 要从发件箱去掉的（都是库内路径）。
    /// - referenced：手机上的剪藏引用了的图（referenced()）；onPhone：手机笔记库里有的图 → 字节数（0 字节的不交）；
    /// - macFiles、removed：电脑清单的 files、removed 路径；receipted：回执点了名的（receipted()）；
    /// - inOutbox：发件箱里现有的 → 字节数。
    /// 要交的 = 引用了、手机上有、电脑清单里没有、不在 removed、回执没点名。
    /// drop：发件箱里不再要交的（电脑有了、被删了、没人引用了、回执点了名）。要交但还在发件箱里的不动，也先占名额。
    /// copy：新的按路径顺序补，直到 100 份或 50MB 满；单份超过 20MB 的跳过（不拷）。超出的下次同步再来
    static func plan(referenced: [String], onPhone: [String: Int], macFiles: Set<String>, removed: Set<String>,
                     receipted: Set<String>, rejected: Set<String> = [], inOutbox: [String: Int],
                     maxFiles: Int = ClipAttOutbox.maxFiles, maxBytes: Int = ClipAttOutbox.maxBytes,
                     maxFileBytes: Int = ClipAttOutbox.maxFileBytes) -> (copy: [String], drop: [String]) {
        let wanted = Set(referenced.filter {
            sendable($0) && (onPhone[$0] ?? 0) > 0 && !macFiles.contains($0) && !removed.contains($0) && !receipted.contains($0)
                && !rejected.contains($0)
        })
        let drop = inOutbox.keys.filter { !wanted.contains($0) }.sorted()
        var count = 0, bytes = 0
        for p in inOutbox.keys where wanted.contains(p) { count += 1; bytes += onPhone[p] ?? inOutbox[p] ?? 0 }
        var copy: [String] = []
        for p in wanted.subtracting(inOutbox.keys).sorted() {
            let size = onPhone[p] ?? 0
            if size > maxFileBytes { continue }
            if count + 1 > maxFiles || bytes + size > maxBytes { break }
            count += 1; bytes += size; copy.append(p)
        }
        return (copy, drop)
    }
}
