import Foundation

/// 笔记库搬家（分层）的别名表：旧路径 → 新路径（docs/笔记库分层方案.md §3.3，电脑端 core/vault_moves.py，两边对一张表：
/// tests/test_vault_moves_ios.py）。
///
/// 来源有两处：电脑服务端 GET /sync/tree 回答里的 `moves`（手机存进 App 自己的 Application Support/vault-moves.json），
/// 和 GitHub 镜像里的 Spark/.moves.json（出门时读 GitHub 拿到）。格式相同：
///   {"version": 1, "moved_at": "…", "prefixes": {旧前缀: 新前缀}, "files": {旧路径: 新路径}, "trashed": [前缀],
///    "rewritten": {新路径: {"before": [SHA-256], "after": SHA-256}}}
/// files 是单个文件的精确对照（docs/output目录整理方案.md §2.2、§4.1：报告一个个换路径，前缀写法表达不了）：
/// 每一步先查 files（整条路径相等，按 NFC），对不上再按前缀换；换完接着查，最多 maxChain 步（同 core/vault_moves.resolve_moved）。
/// 路径相对笔记库根目录（「Spark/…」），前缀以「/」结尾。没有、读不出来、格式不对都是空表（行为跟原来一样）。
/// 这个文件只放规则（不碰界面、磁盘），只用 Foundation，tests 用 swiftc 单独编。
struct VaultMoves: Equatable {
    struct Rewrite: Equatable {
        var before: [String]
        var after: String
    }

    var movedAt = ""
    var prefixes: [String: String] = [:]
    /// 单个文件的旧路径 → 新路径（精确对照，先于前缀）
    var files: [String: String] = [:]
    var trashed: [String] = []
    var rewritten: [String: Rewrite] = [:]

    /// 搬过几次家时一路换下去，最多换这么多次（防环；同 core/vault_moves.MAX_CHAIN）
    static let maxChain = 8
    /// GitHub 镜像里放别名表的那个文件
    static let mirrorPath = "Spark/.moves.json"

    var isEmpty: Bool { prefixes.isEmpty && files.isEmpty && trashed.isEmpty && rewritten.isEmpty }

    // MARK: 读（整理的规则同 core/vault_moves.normalize）

    private static func nfc(_ s: String) -> String { s.precomposedStringWithCanonicalMapping }

    /// 一个前缀：相对笔记库、以「/」结尾、不带空段和「.」「..」段
    static func prefixOK(_ p: Any?) -> Bool {
        guard let p = p as? String, p.hasSuffix("/"), !p.hasPrefix("/"), !p.contains("\\") else { return false }
        return p.dropLast().split(separator: "/", omittingEmptySubsequences: false).allSatisfy { !$0.isEmpty && $0 != "." && $0 != ".." }
    }

    /// 一个文件路径：相对笔记库、不以「/」开头或结尾、不带空段和「.」「..」段（core/vault_moves._file_ok）
    static func fileOK(_ p: Any?) -> Bool {
        guard let p = p as? String, !p.isEmpty, !p.hasPrefix("/"), !p.hasSuffix("/"), !p.contains("\\") else { return false }
        return p.split(separator: "/", omittingEmptySubsequences: false).allSatisfy { !$0.isEmpty && $0 != "." && $0 != ".." }
    }

    private static func isHex64(_ s: String) -> Bool {
        s.utf8.count == 64 && s.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
    }

    /// 读进来的 JSON（整个对象）→ 整理过的表。认不出的项丢掉；整个不对就是空表
    static func parse(_ raw: Any?) -> VaultMoves {
        var out = VaultMoves()
        guard let obj = raw as? [String: Any] else { return out }
        if let m = obj["moved_at"] as? String { out.movedAt = String(m.prefix(40)) }
        if let pf = obj["prefixes"] as? [String: Any] {
            for (k, v) in pf where prefixOK(k) && prefixOK(v) && nfc(k) != nfc(v as! String) { out.prefixes[nfc(k)] = nfc(v as! String) }
        }
        if let fs = obj["files"] as? [String: Any] {
            for (k, v) in fs where fileOK(k) && fileOK(v) && nfc(k) != nfc(v as! String) { out.files[nfc(k)] = nfc(v as! String) }
        }
        if let t = obj["trashed"] as? [Any] {
            out.trashed = Array(Set(t.compactMap { prefixOK($0) ? nfc($0 as! String) : nil })).sorted()
        }
        if let rw = obj["rewritten"] as? [String: Any] {
            for (k, v) in rw {
                guard let d = v as? [String: Any], let after = d["after"] as? String, isHex64(after),
                      let b = d["before"] as? [Any] else { continue }
                let before = b.compactMap { $0 as? String }.filter(isHex64)
                if !before.isEmpty { out.rewritten[nfc(k)] = Rewrite(before: before, after: after) }
            }
        }
        return out
    }

    static func parse(data: Data?) -> VaultMoves {
        guard let data, let obj = try? JSONSerialization.jsonObject(with: data) else { return VaultMoves() }
        return parse(obj)
    }

    /// 存回 JSON（App 自己的 vault-moves.json 用）
    var json: [String: Any] {
        ["version": 1, "moved_at": movedAt, "prefixes": prefixes, "files": files, "trashed": trashed,
         "rewritten": rewritten.mapValues { ["before": $0.before, "after": $0.after] as [String: Any] }]
    }

    /// 两张表合起来（服务端给的、GitHub 镜像里的）：同一个旧前缀以 other 为准。两边都是同一份迁移的话内容一样
    func merged(with other: VaultMoves) -> VaultMoves {
        var out = self
        if !other.movedAt.isEmpty { out.movedAt = other.movedAt }
        out.prefixes.merge(other.prefixes) { _, new in new }
        out.files.merge(other.files) { _, new in new }
        out.trashed = Array(Set(trashed).union(other.trashed)).sorted()
        out.rewritten.merge(other.rewritten) { _, new in new }
        return out
    }

    // MARK: 用

    /// rel 落在哪个前缀下（最长的那个）；rel 正好是前缀去掉末尾「/」（文件夹本身）也算
    private func match(_ rel: String, in prefixes: some Sequence<String>) -> String? {
        var best: String?
        for p in prefixes where rel.utf8.starts(with: p.utf8) || rel + "/" == p {
            if best == nil || p.utf8.count > best!.utf8.count { best = p }
        }
        return best
    }

    /// 旧路径 → 新路径（相对笔记库）。不在表里的原样返回。文件夹本身（不带末尾「/」）也换，换完也不带「/」。
    /// 每一步先查 files 精确对照（整条路径相等），对不上再按前缀（最长的）换；换完接着查，最多 maxChain 步（防环）。
    /// 比较按 NFC；没换的原样返回（不改写法）
    func resolve(_ rel: String) -> String {
        guard !rel.isEmpty, !prefixes.isEmpty || !files.isEmpty else { return rel }
        var cur = Self.nfc(rel)
        var changed = false
        for _ in 0..<Self.maxChain {
            if let f = files[cur] {
                cur = f
                changed = true
                continue
            }
            guard let p = match(cur, in: prefixes.keys), let new = prefixes[p] else { break }
            cur = cur + "/" == p ? String(new.dropLast()) : new + String(cur.utf8.dropFirst(p.utf8.count))!
            changed = true
        }
        return changed ? cur : rel
    }

    /// rel 在进了废纸篓的前缀下（含文件夹本身）
    func isTrashed(_ rel: String) -> Bool {
        !rel.isEmpty && !trashed.isEmpty && match(Self.nfc(rel), in: trashed) != nil
    }

    /// 手机改的是迁移改写前那一版（base 是改前的 SHA-256）、电脑上这篇现在是改后那版：算同一版
    func rewrittenFrom(_ rel: String, base: String, currentSHA: String) -> Bool {
        guard !base.isEmpty, !currentSHA.isEmpty, let e = rewritten[Self.nfc(rel)] else { return false }
        return e.before.contains(base) && e.after == currentSHA
    }

    /// 书架 id、阅读记录里的写法换成新的：「<文件夹>#<条目 id>」（Episode.id）换文件夹那一段，其它当路径换。没变原样返回
    func resolveID(_ id: String) -> String {
        if let i = id.firstIndex(of: "#") {
            let folder = String(id[..<i])
            let new = resolve(folder)
            return new == folder ? id : new + String(id[i...])
        }
        return resolve(id)
    }
}

// MARK: 同步时用的几个纯函数（Vault 里调；这里放着好单独测，tests/test_layout_ios.py）

extension VaultMoves {
    /// 手机上记着的这些路径里，别名表要换的：旧路径 → 新路径。进了废纸篓前缀的、换出来写法不合规的不换
    func renames<S: Sequence>(of known: S, safe: (String) -> Bool) -> [String: String] where S.Element == String {
        var out: [String: String] = [:]
        for p in known where !p.isEmpty {
            let n = resolve(p)
            if n != p, safe(n), !isTrashed(p) { out[p] = n }
        }
        return out
    }

    /// 本地文件复制到新路径（不挪、不删旧的；新路径下已经有文件的不盖）。旧路径记的下载版本（local：路径 → sha）带到新路径，
    /// 已经有记录的不改：新文件树里新路径的 sha 一样就不用重下，不一样（搬家时改写过）按变了的重下。
    /// 返回复制好（新路径下有文件）的旧路径；旧文件不在、复制不成的不算
    static func carryFiles(_ renames: [String: String], in root: URL, local: inout [String: String]) -> Set<String> {
        let fm = FileManager.default
        var carried = Set<String>()
        for (old, new) in renames.sorted(by: { $0.key < $1.key }) {
            let src = root.appending(path: old, directoryHint: .notDirectory), dst = root.appending(path: new, directoryHint: .notDirectory)
            guard fm.fileExists(atPath: src.path) else { continue }
            if !fm.fileExists(atPath: dst.path) {
                do {
                    try fm.createDirectory(at: dst.deletingLastPathComponent(), withIntermediateDirectories: true)
                    try fm.copyItem(at: src, to: dst)
                } catch { continue }
            }
            if local[new] == nil, let sha = local[old] { local[new] = sha }
            carried.insert(old)
        }
        return carried
    }

    /// 同步时「电脑上没有、手机上要删」的那批要不要先留着（Vault.removeGone 的保险）：一次超过 atOnce 个、或者超过手机上文件的五分之一，
    /// 多半是电脑那边笔记库没找全，这次先不删（下次同步还是这一批才删）。搬家时已经复制到新路径的旧文件（carried）不算进去
    static func holdRemovals(gone: Set<String>, carried: Set<String>, localCount: Int, held: Set<String>, atOnce: Int) -> Bool {
        let risky = gone.subtracting(carried)
        return (risky.count > atOnce || risky.count * 5 > max(localCount - carried.count, 1)) && gone != held
    }

    /// 搬过家以后已经挪到新路径的待确认修改：起点是搬家时改写前那一版的，电脑认作同一版——再带上改写后的指纹；
    /// 文件树里这篇的版本（改写后的）记作「更早的一版」：电脑还没收下这次修改，不算电脑又改过
    static func adopt(_ records: [String: PendingEdits.Record], moved paths: Set<String>, rewritten: [String: Rewrite],
                      treeSHA: (String) -> String?) -> [String: PendingEdits.Record] {
        var out = records
        for new in paths {
            guard let rw = rewritten[new], var r = out[new], r.bases.contains(where: rw.before.contains) else { continue }
            if !r.bases.contains(rw.after), r.bases.count < PendingEdits.maxBases { r.bases.append(rw.after) }
            if let sha = treeSHA(new), sha != "local", !r.olderBlobs.contains(sha) { r.olderBlobs.append(sha) }
            out[new] = r
        }
        return out
    }
}
