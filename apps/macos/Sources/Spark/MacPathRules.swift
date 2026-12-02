import Foundation

/// Mac 端认阅读页路径（相对 Spark/）的规则。笔记库分层（docs/笔记库分层方案.md 第 5 批）后，信息订阅在「信息/」，
/// 老库还在「信息跟进/」；复盘新布局在「报告/复盘/」，老布局是「@r/复盘/」。两种都认。
/// 跟电脑 core/clips.is_article_path、core/review.is_review_path，手机 PathRules.isArticle、isReview 同一套。不依赖 SwiftUI。
enum MacPathRules {
    static let trackDirs = ["信息", "信息跟进"]
    static let briefName = "简报"

    /// 剪藏式文档：剪藏/ 或 论文/ 下直接的一篇 .md（索引.md、点开头的除外；同手机 PathRules.clipFolderOf）
    static func isClip(_ id: String) -> Bool {
        guard id.hasSuffix(".md") else { return false }
        for folder in ["剪藏", "论文"] where id.hasPrefix(folder + "/") {
            let rest = id.dropFirst(folder.count + 1)
            return !rest.contains("/") && rest != "索引.md" && !rest.hasPrefix(".")
        }
        return false
    }

    /// 信息订阅文件夹：信息/<订阅>（老名字 信息跟进/<订阅>；不是简报、不点开头）
    static func isFeedFolder(_ rel: String) -> Bool {
        let p = rel.split(separator: "/", omittingEmptySubsequences: false).map(String.init)
        return p.count == 2 && trackDirs.contains(p[0]) && !p[1].isEmpty && p[1] != briefName && !p[1].hasPrefix(".")
    }

    /// 文章：剪藏式文档，或信息订阅里直接放着的一篇（不含 <订阅>.md 总览页、点开头的、子文件夹里的单集）
    static func isArticle(_ id: String) -> Bool {
        if isClip(id) { return true }
        let p = id.split(separator: "/", omittingEmptySubsequences: false).map(String.init)
        guard p.count == 3, isFeedFolder(p[0] + "/" + p[1]), p[2].hasSuffix(".md"), !p[2].hasPrefix(".") else { return false }
        return p[2] != p[1] + ".md"
    }

    /// 复盘：新布局 报告/复盘/…，老布局 @r/复盘/…（含更深的），.md
    static func isReview(_ id: String) -> Bool {
        (id.hasPrefix("报告/复盘/") || id.hasPrefix("@r/复盘/")) && id.hasSuffix(".md") && !id.split(separator: "/").contains("..")
    }

    /// 能改名称、删除的：文章和复盘（同手机 PathRules.editable）
    static func editable(_ id: String) -> Bool { isArticle(id) || isReview(id) }

    /// 文章的叫法：论文、剪藏、文章（信息订阅里的），复盘等其他返回「复盘」
    static func articleKind(_ id: String) -> String {
        id.hasPrefix("论文/") ? "论文" : id.hasPrefix("剪藏/") ? "剪藏" : isArticle(id) ? "文章" : "复盘"
    }

    /// Spark/… 的文章路径 → 它在左边列表里该打开的位置：论文、剪藏，或这篇所在的信息订阅（rel）
    enum ArticlePlace: Equatable { case papers, clips, feed(String) }

    static func place(forArticle path: String) -> ArticlePlace {
        if path.hasPrefix("Spark/论文/") { return .papers }
        let rel = String(path.dropFirst(path.hasPrefix("Spark/") ? "Spark/".count : 0))
        let folder = rel.split(separator: "/").dropLast().joined(separator: "/")
        if isFeedFolder(folder) { return .feed(folder) }
        return .clips
    }
}
