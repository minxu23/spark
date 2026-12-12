import Foundation

/// 文章「更多」菜单的纯逻辑（不依赖 SwiftUI，供单元测试直接验证）
enum ArticleMenuLogic {
    /// 补摘要、补翻译那一项的名字，按缺什么起（服务给的 fill）。什么都不缺返回 nil：菜单里不放这一项（同手机）。
    /// 旧服务没有 fill、只说 needs 时用老名字「补摘要和翻译」
    static func fillTitle(fill: String?, needs: Bool?) -> String? {
        switch fill {
        case "translate": return "翻译成中文"
        case "summary": return "补摘要"
        case "both": return "补摘要和翻译"
        default: return needs == true ? "补摘要和翻译" : nil
        }
    }

    /// 「下载视频」那一项：只存了链接（link）或手机上点了待下载（pending）才放；已下载（have）和没有视频的不放
    static func videoTitle(video: String?) -> String? {
        video == "link" || video == "pending" ? "下载视频" : nil
    }

    /// 那一项的名字：文件里没有摘要叫「写摘要」（点了不用高质量模型、不提档），有摘要叫「重写摘要」；读不到字段按有摘要算（同手机 ReaderShell）
    static func resummarizeTitle(lacksSummary: Bool?) -> String {
        lacksSummary == true ? "写摘要" : "重写摘要"
    }

    /// 保险箱里确认框的按钮：「发送并写摘要」「发送并重写摘要」「发送并翻译」
    static func vaultConfirmTitle(action: String?, lacksSummary: Bool?) -> String {
        action == "translate" ? "发送并翻译" : "发送并" + resummarizeTitle(lacksSummary: lacksSummary)
    }

    /// 「更多」里放不放「重写摘要」：旧写法不放；服务说不能（false）不放；旧服务没有这个字段照旧放（同手机）
    static func showsResummarize(legacy: Bool?, resummarize: Bool?) -> Bool {
        legacy != true && resummarize != false
    }
}
