import Foundation

/// 笔记库里一个路径是什么、能做什么：只看路径字符串，不碰文件和界面。规则只写在这里，
/// Clips.isClip、Jottings.isJotting、DocEdit.annotatable、DocEdit.editable、Vault.canDelete 都转到这里。
/// tests/test_reader_features.py 用 swiftc 把它和 ReaderPlace、ReaderFeatures 一起单独编出来核对；
/// tests/test_jottings.py 编 Jottings.swift 时也带上它。
enum PathRules {
    // 文件夹。各处原来的常量（Clipper.folder、Clips.indexName、Jottings.folder、Library 的几个目录）
    // 跟这里的必须一样，test_reader_features.py 逐个核对
    static let clipFolder = "Spark/剪藏"
    static let paperFolder = "Spark/论文"
    /// 剪藏式文件夹：剪藏和论文，文件格式一样，各有自己的索引.md、attachments/、.renames.json（电脑 core/clips.CLIP_DIRS）
    static let clipFolders = [clipFolder, paperFolder]
    static let clipIndexName = "索引.md"
    static let jottingFolder = "Spark/笔记"
    static let sparkDir = "Spark/"
    static let trackDir = "Spark/信息跟进/"
    static let reportsDir = "output/"
    static let reviewsDir = "output/复盘/"

    /// 剪藏式文档所在的文件夹：Spark/剪藏/ 或 Spark/论文/ 下直接的一篇 .md（索引、点开头的除外）；不是返回 nil
    /// （电脑 core/clips.clip_folder 同一条，tests/test_clip_paths.py 两边对一张表）
    static func clipFolderOf(_ path: String) -> String? {
        guard path.hasSuffix(".md") else { return nil }
        for folder in clipFolders where path.hasPrefix(folder + "/") {
            let rest = path.dropFirst(folder.count + 1)
            return !rest.contains("/") && rest != clipIndexName && !rest.hasPrefix(".") ? folder : nil
        }
        return nil
    }

    /// 剪藏式文档：剪藏和论文。只管剪藏式文件夹自己的规则：索引.md、存新的一篇时找不重名的文件名、
    /// 电脑上没有基准时直接覆盖、再交和换名字重交。改名、删除、编辑、图片这些按 isArticle
    static func isClip(_ path: String) -> Bool { clipFolderOf(path) != nil }

    static let trackBriefName = "简报"

    /// 信息文章：Spark/信息跟进/<订阅>/ 下直接的一篇 .md，不含简报、<订阅>/<订阅>.md 总览页、点开头的、子文件夹里的
    /// （电脑 core/clips.is_feed_article 同一条，tests/test_article_paths.py 两边对一张表）
    static func isFeedArticle(_ path: String) -> Bool {
        let parts = path.split(separator: "/", omittingEmptySubsequences: false).map(String.init)
        guard parts.count == 4, isFeedFolder(parts[0..<3].joined(separator: "/")), parts[3].hasSuffix(".md"),
              !parts[3].hasPrefix("."), !path.contains("\\") else { return false }
        return parts[3] != parts[2] + ".md"
    }

    /// 一个订阅的文件夹：Spark/信息跟进/<订阅>（不是简报、不点开头；电脑 core/clips._is_feed_folder）
    static func isFeedFolder(_ folder: String) -> Bool {
        let parts = folder.split(separator: "/", omittingEmptySubsequences: false).map(String.init)
        return parts.count == 3 && parts[0] == "Spark" && parts[1] == "信息跟进" && !parts[2].isEmpty
            && parts[2] != trackBriefName && !parts[2].hasPrefix(".") && !folder.contains("\\")
    }

    /// 文章所在的文件夹：剪藏式文档（剪藏、论文）或信息文章（Spark/信息跟进/<订阅>）；都不是返回 nil
    /// （电脑 core/clips.article_folder 同一条）
    static func articleFolderOf(_ path: String) -> String? {
        if isFeedArticle(path) { return (path as NSString).deletingLastPathComponent }
        return clipFolderOf(path)
    }

    /// 文章：剪藏式文档或信息文章。改名、删除、图片、翻译、写摘要这些都按它
    static func isArticle(_ path: String) -> Bool { articleFolderOf(path) != nil }

    /// 论文：Spark/论文/ 下直接的一篇 .md。只用在要分开的地方：书架归属、种类名、索引标题、搜索和标签的类型
    static func isPaper(_ path: String) -> Bool { clipFolderOf(path) == paperFolder }

    /// 剪藏式文件夹的种类名（就是文件夹名）：剪藏、论文
    static func kindName(_ folder: String) -> String { (folder as NSString).lastPathComponent }

    /// 一篇文章的种类名（确认语、废纸篓里用）：剪藏、论文、文章（信息文章）；不是文章返回 nil
    static func articleKindName(_ path: String) -> String? {
        if isFeedArticle(path) { return "文章" }
        return clipFolderOf(path).map(kindName)
    }

    /// 文章文件夹 attachments/ 下的一张图：<文件夹>/attachments/<16 位十六进制>.jpg|png|gif|webp，
    /// 文件夹是剪藏式文件夹或一个订阅的文件夹（电脑 core/clips.image_key_ok_for）
    static func isClipImageKey(_ key: String) -> Bool {
        let marker = "/attachments/"
        guard let r = key.range(of: marker, options: .backwards) else { return false }
        let folder = String(key[..<r.lowerBound])
        guard clipFolders.contains(folder) || isFeedFolder(folder) else { return false }
        return isImageName(String(key[r.upperBound...]))
    }

    /// attachments/ 里一张图的文件名：<16 位十六进制>.jpg|png|gif|webp
    static func isImageName(_ name: String) -> Bool {
        let p = name.split(separator: ".", omittingEmptySubsequences: false)
        return p.count == 2 && p[0].count == 16 && p[0].allSatisfy { "0123456789abcdef".contains($0) }
            && ["jpg", "png", "gif", "webp"].contains(String(p[1]))
    }

    /// 随手记：Spark/笔记/ 下直接的一篇 .md
    static func isJotting(_ path: String) -> Bool {
        guard path.hasPrefix(jottingFolder + "/"), path.hasSuffix(".md"), !path.contains("\\") else { return false }
        let rest = path.dropFirst(jottingFolder.count + 1)
        return !rest.isEmpty && !rest.contains("/") && !rest.hasPrefix(".")
    }

    /// 复盘（output/复盘/ 下的 .md，含更深的）
    static func isReview(_ path: String) -> Bool {
        path.hasPrefix(reviewsDir) && path.hasSuffix(".md")
    }

    /// 能在手机上改名、删的：文章（剪藏、论文、信息文章）和复盘
    static func editable(_ path: String) -> Bool {
        isArticle(path) || isReview(path)
    }

    /// 能做笔记（划线、批注、读后感）的：笔记库 Spark/ 和 output/ 下所有给人读的 Markdown——剪藏、整理稿、
    /// 文字记录、信息跟进的原文、小结、会议资料、报告、复盘。新加的资料类型放在这两个目录下就自动能做笔记，
    /// 不用逐类开。剪藏索引、摘录、节目 / 会议文件夹的总览页这类生成的列表页除外。电脑上 core/annotations.annotatable 同一条规则
    static func annotatable(_ path: String) -> Bool {
        let parts = path.split(separator: "/", omittingEmptySubsequences: false).map(String.init)
        guard path.hasSuffix(".md"), parts.count >= 2, ["Spark", "output"].contains(parts[0]),
              !parts.contains(where: { $0.isEmpty || $0.hasPrefix(".") }) else { return false }
        let name = parts[parts.count - 1]
        if ["索引.md", "摘录.md"].contains(name) { return false }
        return !(parts.count >= 3 && name == parts[parts.count - 2] + ".md")
    }

    /// 手机上能删的：复盘（output/复盘/ 下直接的一篇）、文章（剪藏、论文、信息文章）和随手记
    static func canDelete(_ path: String) -> Bool {
        if isArticle(path) || isJotting(path) { return true }
        return path.hasPrefix(reviewsDir) && path.hasSuffix(".md") && !path.dropFirst(reviewsDir.count).contains("/")
    }
}
