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
}
