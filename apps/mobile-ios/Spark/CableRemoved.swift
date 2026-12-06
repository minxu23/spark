import Foundation

/// 数据线清单里的 removed：电脑在最近 60 天里删掉或改名的文件 {路径: 删掉那一版的 blob sha}（路径写法同 files）。
/// 这些旧路径没进过手机的 local，removeGone 清不到，会一直留在手机上。这里只放判断规则，不碰文件和界面
/// （tests/test_cable_removed_ios.py 用 swiftc 编出来测）；移进废纸篓由 Vault.trashCableRemoved 做，从不彻底删。
enum CableRemoved {
    /// 废纸篓里写的原因
    static let reasonSame = "电脑上已删除或改名"
    static let reasonModified = "别的设备上删掉的"

    struct Decision: Equatable {
        var trash: [String: String] = [:]   // 路径 → 原因
    }

    /// removed：清单里的 removed。files：清单里的 files 路径。disk：手机上现在有的文件 → 内容的 blob sha（不在手机上的没有这一项）。
    /// busy：手机自己有没交的改动（unsentPaths、待确认记录、发件箱）
    static func decide(removed: [String: String], files: Set<String>, disk: [String: String], busy: Set<String>) -> Decision {
        var out = Decision()
        // 只差大小写的路径当成同一个（Mac 把 Foo.md 改成 foo.md：大小写不分的卷上，Foo.md 打开的就是现在的 foo.md）。
        // 组合写法（NFC/NFD）不同的字符串，Swift 的 == 已经认作相等
        let folded = Set(files.map { $0.lowercased() })
        for (path, sha) in removed {
            if files.contains(path) || folded.contains(path.lowercased()) || busy.contains(path) { continue }   // 电脑又有了、手机有没交的改动
            guard let have = disk[path] else { continue }                   // 手机上没有
            out.trash[path] = have == sha ? reasonSame : reasonModified
        }
        return out
    }

    /// 一次要移的很多（超过 atOnce 个、或超过手机上文件的五分之一）：多半是电脑那边笔记库没找全，这次先不动，记下这一批；
    /// 下次清单带来同一批才动（跟 removeGone 一样，直接用 VaultMoves.holdRemovals，数字也是 Vault.removeAtOnce）。
    /// 返回：这次要不要先留着、要记下的一批（不留着时清空）。batch 是 decide 要移的路径，已经移走的不在里面，所以重复收到同一份 removed 什么都不做
    static func gate(batch: Set<String>, localCount: Int, held: Set<String>, atOnce: Int) -> (hold: Bool, held: Set<String>) {
        guard !batch.isEmpty else { return (false, []) }
        if VaultMoves.holdRemovals(gone: batch, carried: [], localCount: localCount, held: held, atOnce: atOnce) { return (true, batch) }
        return (false, [])
    }

    // MARK: 磁盘那一半（读、指纹、移进废纸篓、写不成就退回），文件层可换，好单独测

    /// 能处理的类型：文字（.md）和剪藏图片。别的（.canvas、.json、PDF）先不管（暂不做.md）
    static let imageExts: Set<String> = ["png", "jpg", "jpeg", "gif", "webp"]
    static func isImage(_ path: String) -> Bool { imageExts.contains((path as NSString).pathExtension.lowercased()) }
    static func supported(_ path: String) -> Bool { path.lowercased().hasSuffix(".md") || isImage(path) }

    struct Result: Equatable {
        var trash: [PhoneTrash.Item]
        var held: Set<String>        // 记下的一批（下次同一批才动）
        var settled: [String] = []   // 已经移走的路径：local、tree、generatedPending 里也要去掉
        var kept: Set<String> = []   // 这次因批量保险先留着的：removeGone 也不要动
    }

    /// 一次同步里 removed 的全部处理：每条路径只读一次；一批太多就整批先留着；每条先有了可找回的副本才动手
    /// （文字：条目里有内容；图片：文件在废纸篓文件夹里，条目写不成就移回去）。重复收到同一份 removed：文件已不在，什么都不做
    static func run(removed: [String: String], files: Set<String>, busy: Set<String>, localPaths: Set<String>,
                    trash: [PhoneTrash.Item], held: Set<String>, atOnce: Int, io: CableRemovedIO, blobSHA: (Data) -> String,
                    stamp: () -> (at: Double, unverified: Bool), newID: () -> String,
                    kindLabel: (String) -> String) -> Result {
        var out = Result(trash: trash, held: held)
        guard !removed.isEmpty else { out.held = []; return out }
        var disk: [String: String] = [:]
        var data: [String: Data] = [:]
        var text: [String: String] = [:]
        let folded = Set(files.map { $0.lowercased() })
        for path in removed.keys where supported(path) && !files.contains(path) && !folded.contains(path.lowercased()) && !busy.contains(path) {
            guard let d = io.read(path) else { continue }
            if !isImage(path) {
                guard let t = String(data: d, encoding: .utf8) else { continue }   // 不是 UTF-8 文字：不动
                text[path] = t
            }
            data[path] = d
            disk[path] = blobSHA(d)   // Vault 传 ServerSyncCore.blobSHA（现成的那一个）
        }
        let d = decide(removed: removed, files: files, disk: disk, busy: busy)
        let batch = Set(d.trash.keys)
        let g = gate(batch: batch, localCount: localPaths.count + batch.subtracting(localPaths).count, held: held, atOnce: atOnce)
        out.held = g.held
        if g.hold { out.kept = batch; return out }
        for (path, reason) in d.trash.sorted(by: { $0.key < $1.key }) {
            let name = (path as NSString).lastPathComponent
            if let content = text[path] {
                if !out.trash.contains(where: { $0.path == path && $0.content == content && $0.reason == reason }) {
                    var item = PhoneTrash.Item(id: newID(), path: path, title: (name as NSString).deletingPathExtension,
                                               kind: kindLabel(path), deletedAt: 0, content: content)
                    let st = stamp()
                    item.deletedAt = st.at
                    item.clockUnverified = st.unverified
                    item.elsewhere = true   // 没有删除任务；彻底删除时不交 purge_images
                    item.reason = reason
                    let next = PhoneTrash.adding(out.trash, item)
                    guard (try? io.writeTrash(next)) != nil else { continue }   // 放不进废纸篓就不动
                    out.trash = next
                }
                io.remove(path)
            } else {
                let id = newID()
                guard let file = io.stash(path, id: id) else { continue }   // 先把文件移进废纸篓文件夹
                var item = PhoneTrash.Item(id: id, path: path, title: name, kind: "图片", deletedAt: 0, content: "")
                let st = stamp()
                item.deletedAt = st.at
                item.clockUnverified = st.unverified
                item.elsewhere = true
                item.reason = reason
                item.file = file
                let next = PhoneTrash.adding(out.trash, item)
                guard (try? io.writeTrash(next)) != nil else { io.unstash(path, file: file); continue }   // 条目写不成：文件移回去
                out.trash = next
            }
            out.settled.append(path)
        }
        return out
    }

}

protocol CableRemovedIO {
    /// 手机上这个路径的文件内容；不在（或是文件夹）是 nil
    func read(_ path: String) -> Data?
    /// 图片：整个文件移进废纸篓的文件夹（<id>/<原文件名>），返回相对路径；移不成是 nil
    func stash(_ path: String, id: String) -> String?
    /// 把 stash 过的文件移回原路径
    func unstash(_ path: String, file: String)
    /// 文字：废纸篓条目写成以后，删掉笔记库里那份（条目里有内容的副本）
    func remove(_ path: String)
    func writeTrash(_ items: [PhoneTrash.Item]) throws
}
