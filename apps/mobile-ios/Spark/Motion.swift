import SwiftUI
import UIKit

/// 用户在「设置 → 辅助功能 → 动态效果」里开了「减少动态效果」时，界面不做位移、滑动类动画，直接切到结果。
/// 页面里的 withAnimation 都走这个，别直接写 withAnimation。
@MainActor
func withMotion<R>(_ animation: Animation? = .default, _ body: () throws -> R) rethrows -> R {
    if UIAccessibility.isReduceMotionEnabled { return try body() }
    return try withAnimation(animation, body)
}

extension Animation {
    /// 给 .animation(_:value:) 用：减少动态效果时没有动画
    @MainActor static func motion(_ animation: Animation = .default) -> Animation? {
        UIAccessibility.isReduceMotionEnabled ? nil : animation
    }
}
