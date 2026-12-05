import Foundation

/// 手机发起放进保险箱时，从本机笔记库读一篇要打包的东西（只读，不写任何文件）。
/// 纯函数（拼包、取名、解析标签和处理记录）在 VaultPack.swift；这里只做读文件。
/// 规则同电脑端 core/vault_safe.py 的 _gather、attachment_paths：
/// 只收 <文章文件夹>/attachments/<名字> 下真实存在的普通文件，不收符号链接，realpath 的父目录必须正好是 attachments/。
/// 正文提到、但本机没有的附件列进 missing（下载和「同步后再放」的提示由任务接线批次做）。
enum VaultPackGather {
    struct Gathered {
        var article: Data
        var included: [(path: String, data: Data)]   // 按路径码点顺序
        var missing: [String]                          // 同样的路径写法，排好序
    }

    private static func url(_ root: URL, _ rel: String) -> URL {
        rel.split(separator: "/", omittingEmptySubsequences: false).reduce(root) { $0.appending(path: String($1), directoryHint: .inferFromPath) }
    }

    private static func realpath(_ path: String) -> String? {
        guard let p = Darwin.realpath(path, nil) else { return nil }
        defer { free(p) }
        return String(cString: p)
    }

    private static func isRegularFileNotLink(_ path: String) -> Bool {
        var l = stat(), s = stat()
        guard lstat(path, &l) == 0, stat(path, &s) == 0 else { return false }
        return (l.st_mode & S_IFMT) != S_IFLNK && (s.st_mode & S_IFMT) == S_IFREG
    }

    private static func ordered(_ a: String, _ b: String) -> Bool {
        a.unicodeScalars.map(\.value).lexicographicallyPrecedes(b.unicodeScalars.map(\.value))
    }

    // MARK: 读文件：「没有这个文件」和「有但读不了」要分开

    enum ReadState {
        case absent               // 真的没有这个文件
        case ok(Data)
        case unreadable           // 有，但读不了、没下载全（iCloud 占位）、是目录等
    }

    /// iCloud 没下载的文件：同目录有 .<名字>.icloud 占位文件，或者资源值说下载状态不是「已是最新」
    static func isNotDownloaded(_ fileURL: URL) -> Bool {
        let dir = fileURL.deletingLastPathComponent()
        let holder = dir.appending(path: "." + fileURL.lastPathComponent + ".icloud", directoryHint: .notDirectory)
        var st = stat()
        if lstat(holder.path, &st) == 0 { return true }
        if let status = (try? fileURL.resourceValues(forKeys: [.ubiquitousItemDownloadingStatusKey]))?.ubiquitousItemDownloadingStatus,
           status != .current { return true }
        return false
    }

    static func readState(_ fileURL: URL) -> ReadState {
        var st = stat()
        if lstat(fileURL.path, &st) != 0 {
            let err = errno   // 下面的 isNotDownloaded 也会调 lstat，先存下来
            if isNotDownloaded(fileURL) { return .unreadable }
            return err == ENOENT || err == ENOTDIR ? .absent : .unreadable
        }
        if isNotDownloaded(fileURL) { return .unreadable }
        guard let d = try? Data(contentsOf: fileURL) else { return .unreadable }
        return .ok(d)
    }

    /// 没有 → nil；有但读不了 → 抛 recordsUnavailable（带文件名）
    static func readRecord(_ fileURL: URL, label: String) throws -> Data? {
        switch readState(fileURL) {
        case .absent: return nil
        case .ok(let d): return d
        case .unreadable: throw VaultPackError.recordsUnavailable(label)
        }
    }

    private static func size(of path: String) -> Int? {
        var s = stat()
        return stat(path, &s) == 0 ? Int(s.st_size) : nil
    }

    /// 正文提到的一个附件名在本机的真实位置。名字完全对得上就用它；对不上时，在 attachments/ 里找大小写不同的同名文件，
    /// 正好一个就用它（电脑默认不分大小写，会收），多于一个算没有。包里的路径始终写正文里的写法
    private static func locate(_ folderPath: String, _ name: String) -> String? {
        let exact = folderPath + "/" + name
        if realpath(exact) != nil { return exact }
        guard let list = try? FileManager.default.contentsOfDirectory(atPath: folderPath) else { return nil }
        let hits = list.filter { $0.compare(name, options: [.caseInsensitive, .literal]) == .orderedSame }
        return hits.count == 1 ? folderPath + "/" + hits[0] : nil
    }

    /// 包大小的估计：原始字节 × 4/3（base64），不含 JSON 外壳。超过上限就不用读了
    static func estimatedPackageBytes(_ rawBytes: Int) -> Int { rawBytes / 3 * 4 + (rawBytes % 3 == 0 ? 0 : 4) }

    /// 读文章和它的附件。文章读不到抛错。
    /// 先只看大小（stat）：文章加全部要收的附件，估计的包大小已经超过 maxBytes 就抛 tooLarge，一个附件字节都不读
    static func gather(root: URL, rel: String, maxBytes: Int = VaultPack.maxPackageBytes) throws -> Gathered {
        let articleURL = url(root, rel)
        let tooLarge = VaultPackError.tooLarge(maxBytes / (1024 * 1024))
        if let n = size(of: articleURL.path), estimatedPackageBytes(n) > maxBytes { throw tooLarge }
        let article = try Data(contentsOf: articleURL)
        let text = String(decoding: article, as: UTF8.self)
        let folder = VaultPack.articleFolder(rel)
        // 不是剪藏式文档也不是信息文章（总览页、索引）：没有自己的 attachments/，不收也不算缺（Python 在这里会去根目录的 attachments/ 找，没有意义）
        if folder.isEmpty { return Gathered(article: article, included: [], missing: []) }
        // 按码点序列去重和排序（同 Python 的 str）：NFC 和 NFD 写法的同一个名字算两个，Swift 的 String 会把它们当成相等
        var seen = Set<[UInt32]>()
        var names: [String] = []
        for n in VaultPack.attachmentNames(in: text) where seen.insert(n.unicodeScalars.map(\.value)).inserted { names.append(n) }
        names.sort(by: ordered)
        // Python 的 realpath 对不存在的路径照样给一个规范化的路径；这里附件夹不存在时 base 是 nil，名字全算没有
        let attDir = url(root, folder + "/attachments").path
        let base = realpath(attDir)
        var plan: [(path: String, full: String, size: Int)] = []
        var missing: [String] = []
        for name in names {
            let path = "\(folder)/attachments/\(name)"
            guard let base, let full = locate(attDir, name), let real = realpath(full) else { missing.append(path); continue }
            // 在 attachments/ 外面（符号链接指出去）、符号链接、不是普通文件：电脑也不收，不算缺
            guard (real as NSString).deletingLastPathComponent == base, isRegularFileNotLink(full) else { continue }
            // 有，但没下载全或读不了：算缺（不当成「没有这个文件」悄悄略过，也不当成电脑不收）
            if isNotDownloaded(URL(fileURLWithPath: full)) || access(full, R_OK) != 0 { missing.append(path); continue }
            plan.append((path, full, size(of: full) ?? 0))
        }
        let total = plan.reduce(article.count) { $0 + $1.size }
        if estimatedPackageBytes(total) > maxBytes { throw tooLarge }   // 这之前没读过任何附件
        var included: [(path: String, data: Data)] = []
        for p in plan {
            guard let data = try? Data(contentsOf: URL(fileURLWithPath: p.full)) else { missing.append(p.path); continue }
            included.append((p.path, data))
        }
        missing.sort(by: ordered)
        return Gathered(article: article, included: included, missing: missing)
    }

    /// 一篇的全部材料读齐并拼成包：返回包的明文字节和缺的附件。
    /// feedRow、标签、摘录照 _gather 读：处理记录（只有信息文章）、Spark/.tags.json、Spark/摘录.md
    static func pack(root: URL, rel: String, addedAt: String = VaultPack.addedAt(),
                     maxBytes: Int = VaultPack.maxPackageBytes) throws -> (data: Data, missing: [String]) {
        let g = try gather(root: root, rel: rel, maxBytes: maxBytes)
        let text = String(decoding: g.article, as: UTF8.self)
        var feed: VaultPack.FeedRow?
        if VaultPack.isFeedArticle(rel) {
            let folder = rel.split(separator: "/", omittingEmptySubsequences: false).dropLast().joined(separator: "/")
            let name = rel.split(separator: "/", omittingEmptySubsequences: false).last.map(String.init) ?? rel
            feed = try VaultPack.feedRow(from: try readRecord(url(root, folder + "/.manifest.json"), label: ".manifest.json"), name: name)
        }
        // 没有这个文件：当空；有但读不了、没下载全、解析不了：抛错，不能把「读不到」当成「没有」
        let tagData = try readRecord(url(root, "Spark/.tags.json"), label: ".tags.json")
        if let tagData, String(data: tagData, encoding: .utf8) == nil || !((try? JSONSerialization.jsonObject(with: tagData, options: [])) is [String: Any]) {
            throw VaultPackError.recordsUnavailable(".tags.json")
        }
        let tags = VaultPack.tagDoc(from: tagData, rel: rel)
        var ex: [String] = []
        if let d = try readRecord(url(root, "Spark/摘录.md"), label: "摘录.md"), String(data: d, encoding: .utf8) != nil {
            ex = VaultPack.excerpts(from: VaultPack.universalNewlines(String(decoding: d, as: UTF8.self)), rel: rel)
        }
        let meta = VaultPack.meta(text: text, rel: rel, feedRow: feed?.row)
        let data = try VaultPack.build(rel: rel, article: g.article, attachments: g.included, feedRow: feed, tags: tags, excerpts: ex,
                                       meta: meta, addedAt: addedAt, maxBytes: maxBytes)
        return (data, g.missing)
    }
}
