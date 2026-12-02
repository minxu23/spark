import AppKit
import SwiftUI

/// 设计文档 3.1 色彩体系（Cool Architectural Stone & Crisp Gallery Light），深浅两套自适应。
enum SparkTheme {
    private static func dynamic(light: NSColor, dark: NSColor) -> Color {
        Color(nsColor: NSColor(name: nil) { appearance in
            appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua ? dark : light
        })
    }

    private static func srgb(_ r: CGFloat, _ g: CGFloat, _ b: CGFloat, _ a: CGFloat = 1) -> NSColor {
        NSColor(srgbRed: r / 255, green: g / 255, blue: b / 255, alpha: a)
    }

    static let bgWindow = dynamic(light: srgb(255, 255, 255), dark: srgb(22, 24, 28))
    static let bgSidebar = dynamic(light: srgb(244, 245, 248), dark: srgb(27, 30, 36))
    static let bgList = dynamic(light: srgb(250, 251, 253), dark: srgb(23, 26, 31))
    static let bgElevated = dynamic(light: srgb(255, 255, 255), dark: srgb(34, 38, 46))
    static let bgHover = dynamic(light: srgb(20, 22, 25, 0.045), dark: srgb(255, 255, 255, 0.06))
    static let bgSelected = dynamic(light: srgb(27, 79, 216, 0.09), dark: srgb(107, 158, 255, 0.16))

    static let inkPrimary = dynamic(light: srgb(20, 22, 25), dark: srgb(236, 239, 244))
    static let inkSecondary = dynamic(light: srgb(83, 90, 102), dark: srgb(161, 169, 184))
    static let inkMuted = dynamic(light: srgb(108, 116, 130), dark: srgb(132, 141, 158))

    static let borderHairline = dynamic(light: srgb(20, 22, 25, 0.085), dark: srgb(255, 255, 255, 0.09))
    static let borderStrong = dynamic(light: srgb(20, 22, 25, 0.14), dark: srgb(255, 255, 255, 0.16))

    static let accent = dynamic(light: srgb(27, 79, 216), dark: srgb(107, 158, 255))
    static let accentSoft = dynamic(light: srgb(27, 79, 216, 0.10), dark: srgb(107, 158, 255, 0.16))

    static let statusStar = dynamic(light: srgb(217, 119, 6), dark: srgb(251, 191, 36))
    static let statusOk = dynamic(light: srgb(21, 128, 61), dark: srgb(74, 222, 128))
    static let statusWarn = dynamic(light: srgb(180, 83, 9), dark: srgb(251, 191, 36))

    /// 首字母色块固定色板（克制的低饱和度建筑色）
    static let badgePalette: [Color] = [
        dynamic(light: srgb(30, 78, 121), dark: srgb(56, 108, 156)),
        dynamic(light: srgb(47, 94, 91), dark: srgb(68, 126, 122)),
        dynamic(light: srgb(76, 68, 122), dark: srgb(108, 98, 162)),
        dynamic(light: srgb(138, 79, 43), dark: srgb(172, 108, 68)),
        dynamic(light: srgb(58, 75, 92), dark: srgb(90, 112, 134)),
        dynamic(light: srgb(124, 59, 75), dark: srgb(160, 86, 104)),
        dynamic(light: srgb(42, 96, 118), dark: srgb(68, 130, 154)),
        dynamic(light: srgb(78, 93, 70), dark: srgb(106, 126, 96)),
    ]

    static func badgeColor(for key: String) -> Color {
        badgePalette[SidebarLogic.sourceColorIndex(key, count: badgePalette.count)]
    }
}
