import SwiftUI
import UIKit

/// 阅读配色：跟电脑上阅读页（static/common/read-prefs.css）同一套，整个 App 的底色也跟着它走。
enum ReadTheme: String, CaseIterable, Identifiable {
    case auto, parchment, white, sepia, gray, night
    var id: String { rawValue }

    var label: String {
        switch self {
        case .auto: "跟随系统"
        case .parchment: "羊皮纸"
        case .white: "白"
        case .sepia: "米黄"
        case .gray: "灰"
        case .night: "夜间"
        }
    }

    /// 跟随系统时，深色模式下用的那一套
    func resolved(_ scheme: ColorScheme) -> Palette {
        switch self {
        case .auto: scheme == .dark ? .parchmentDark : .parchment
        case .parchment: .parchment
        case .white: .white
        case .sepia: .sepia
        case .gray: .gray
        case .night: .night
        }
    }
}

/// 六套色（paper、ink、ink2、accent、rule、chip）跟 static/common/read-prefs.css 逐个一致，包括浅色羊皮纸的强调色 #1e4a8c；
/// ink2（次要字色）在每套的 paper、paper2、chip 上都 >= 4.5:1（tests/test_mobile_typography.py 核对）。danger 是手机自己的
struct Palette: Hashable {
    var paper: Color, paper2: Color, ink: Color, ink2: Color, accent: Color, rule: Color, chip: Color
    /// 错误、警告的文字色：浅色主题用深红，深色主题用浅红（对各自的 paper、paper2 都 >= 4.5:1）
    var danger: Color
    var isDark: Bool

    static let parchment = Palette(paper: .hex(0xf5f4ed), paper2: .hex(0xefeee5), ink: .hex(0x1f1d18), ink2: .hex(0x6a655b),
                                   accent: .hex(0x1e4a8c), rule: .hex(0xd4d1c5), chip: .hex(0xe6e3d7), danger: .hex(0xb42318), isDark: false)
    static let parchmentDark = Palette(paper: .hex(0x1c1b18), paper2: .hex(0x24231f), ink: .hex(0xe8e4d8), ink2: .hex(0xa39e90),
                                       accent: .hex(0x9fb6d8), rule: .hex(0x3a3831), chip: .hex(0x2e2c27), danger: .hex(0xff8a80), isDark: true)
    static let white = Palette(paper: .hex(0xffffff), paper2: .hex(0xf4f4f2), ink: .hex(0x1b1b1b), ink2: .hex(0x5f5f5f),
                               accent: .hex(0x1a56b0), rule: .hex(0xdcdcdc), chip: .hex(0xececea), danger: .hex(0xb42318), isDark: false)
    static let sepia = Palette(paper: .hex(0xf8f0e0), paper2: .hex(0xefe4cc), ink: .hex(0x4b3a2a), ink2: .hex(0x715e4a),
                               accent: .hex(0x8b4a1c), rule: .hex(0xdccdb0), chip: .hex(0xe9dcc0), danger: .hex(0xb42318), isDark: false)
    static let gray = Palette(paper: .hex(0x4a4a4f), paper2: .hex(0x55555b), ink: .hex(0xececee), ink2: .hex(0xd6d6d9),
                              accent: .hex(0xb3cdf7), rule: .hex(0x66666d), chip: .hex(0x5d5d63), danger: .hex(0xffd0ca), isDark: true)
    static let night = Palette(paper: .hex(0x121212), paper2: .hex(0x1c1c1c), ink: .hex(0xd2d2d2), ink2: .hex(0x8f8f8f),
                               accent: .hex(0x8ab4f8), rule: .hex(0x2c2c2c), chip: .hex(0x262626), danger: .hex(0xff8a80), isDark: true)
}

extension Color {
    static func hex(_ v: UInt32) -> Color {
        Color(red: Double((v >> 16) & 0xff) / 255, green: Double((v >> 8) & 0xff) / 255, blue: Double(v & 0xff) / 255)
    }
}

/// 类别的小圆点：跟网页版各工具的主题色一致
enum Category: String, CaseIterable, Identifiable {
    case summit, series, track, clip, paper, report, note
    var id: String { rawValue }
    var label: String {
        switch self {
        case .note: "随手记"
        case .summit: "会议"
        case .series: "播客"
        case .track: "信息"
        case .clip: "剪藏"
        case .paper: "论文"
        case .report: "报告"
        }
    }
    var color: Color {
        switch self {
        case .summit: .hex(0x6a4bb5)
        case .series: .hex(0x2563a8)
        case .track: .hex(0xb4531c)
        case .clip: .hex(0xa8436b)
        case .paper: .hex(0x1f7a7a)    // 论文：青绿，别的类别没用过
        case .report: .hex(0x2f7d4f)
        case .note: .hex(0x8a6a12)     // 随手记：荧光笔那种黄褐
        }
    }
}

// MARK: - 阅读偏好

/// 正文、标题可选的字体（标题默认思源黑体，没装就用系统黑体）。
struct BodyFont: Identifiable, Hashable {
    let id: String          // wenkai / sans / pingfang / songti … / user:<PostScript 名>
    let label: String
    let fontName: String?   // nil = 系统字体
    /// iOS 的「可下载字体」：系统有授权，第一次用时由系统从苹果服务器下载，不占 App 的空间
    var downloadable = false

    static let builtins: [BodyFont] = [
        BodyFont(id: "wenkai", label: "霞鹜文楷", fontName: Fonts.wenkai),
        BodyFont(id: "sans", label: "思源黑体", fontName: Fonts.heading),
        BodyFont(id: "pingfang", label: "苹方（系统黑体）", fontName: "PingFangSC-Regular"),
        BodyFont(id: "songti", label: "宋体", fontName: "STSongti-SC-Regular", downloadable: true),
        BodyFont(id: "kaiti", label: "楷体", fontName: "STKaitiSC-Regular", downloadable: true),
        BodyFont(id: "fangsong", label: "仿宋", fontName: "STFangsong", downloadable: true),
        BodyFont(id: "yuanti", label: "圆体", fontName: "STYuanti-SC-Regular", downloadable: true),
        BodyFont(id: "lantinghei", label: "兰亭黑", fontName: "FZLTXHK--GBK1-0", downloadable: true),
        BodyFont(id: "libian", label: "隶变", fontName: "STLibianSC-Regular", downloadable: true),
        BodyFont(id: "weibei", label: "魏碑", fontName: "Weibei-SC-Bold", downloadable: true),
        BodyFont(id: "xingkai", label: "行楷", fontName: "STXingkaiSC-Light", downloadable: true),
    ]
}

@Observable
final class ReadPrefs {
    var theme: ReadTheme { didSet { save() } }
    var bodyFontID: String { didSet { save() } }
    var size: Double { didSet { save() } }
    /// 中英对照整理稿显示哪一边
    var speechLang: Markdown.SpeechLang { didSet { save() } }
    /// 标题（篇名、章节标题、小标题）用的字体、颜色、大小
    var headingFontID: String { didSet { save() } }
    var headingColor: HeadingColor { didSet { save() } }
    var headingSize: HeadingSize { didSet { save() } }
    /// 排版的疏密：行间距、段间距、页面左右边距
    var lineGap: LineGap { didSet { save() } }
    var paraGap: ParaGap { didSet { save() } }
    var margin: Margin { didSet { save() } }
    /// 正文段落的对齐：左对齐（默认）或两端对齐
    var align: Align { didSet { save() } }
    static let sizes: ClosedRange<Double> = 15...23
    /// 上次在这台设备上改设置的时间：几台设备之间谁后改用谁的（DeviceSync）
    private(set) var changedAt: Double
    private var applying = false

    enum HeadingColor: String, CaseIterable, Identifiable {
        case accent, ink
        var id: String { rawValue }
        var label: String { self == .accent ? "强调色" : "和正文同色" }
    }

    enum HeadingSize: String, CaseIterable, Identifiable {
        case small, standard, large
        var id: String { rawValue }
        var label: String { ["small": "小", "standard": "标准", "large": "大"][rawValue]! }
        /// 篇名、章节标题（# 和 ##）、小标题（### 和整行加粗的）、四级以下标题相对正文字号的倍数（数值在 ReadTypography.swift）。
        /// 标准：1.6 / 1.35 / 1.15 / 1.0；小、大两档按原来跟标准档的比例缩放，三级标题在任何一档都比正文大
        var scales: HeadingScales {
            switch self {
            case .small: .small
            case .standard: .standard
            case .large: .large
            }
        }
    }

    /// 行与行之间多空出的高度（正文字号的倍数）。「紧凑」是原来的样子（约 1.75 倍行高），
    /// 「标准」约 2 倍，跟排得舒服的公众号差不多
    enum LineGap: String, CaseIterable, Identifiable {
        case tight, standard, loose, looser
        var id: String { rawValue }
        var label: String { ["tight": "紧凑", "standard": "标准", "loose": "舒展", "looser": "宽松"][rawValue]! }
        var factor: Double { ["tight": 0.5, "standard": 0.7, "loose": 0.9, "looser": 1.1][rawValue]! }
    }

    /// 段与段之间空多少（正文字号的倍数）
    enum ParaGap: String, CaseIterable, Identifiable {
        case tight, standard, loose
        var id: String { rawValue }
        var label: String { ["tight": "紧凑", "standard": "标准", "loose": "宽松"][rawValue]! }
        var factor: Double { ["tight": 0.9, "standard": 1.3, "loose": 1.7][rawValue]! }
    }

    /// 页面左右边距（点）。没设置过的人默认 medium（20，393pt 宽的屏幕上一行约 22 个汉字）；
    /// 原来选过「标准」（24）的人，存的值还是 standard，保持 24
    enum Margin: String, CaseIterable, Identifiable {
        case narrow, medium, standard, wide
        var id: String { rawValue }
        var label: String { ["narrow": "窄", "medium": "适中", "standard": "标准", "wide": "宽"][rawValue]! }
        var points: Double { ["narrow": 16, "medium": 20, "standard": 24, "wide": 32][rawValue]! }
    }

    /// 正文段落和列表项的对齐。只管正文，标题、表格、代码、图注不受影响
    enum Align: String, CaseIterable, Identifiable {
        case left, justify
        var id: String { rawValue }
        var label: String { self == .left ? "左对齐" : "两端对齐" }
    }

    init() {
        let d = UserDefaults.standard
        theme = ReadTheme(rawValue: d.string(forKey: "read.theme") ?? "") ?? .auto
        bodyFontID = d.string(forKey: "read.font") ?? "wenkai"
        let s = d.double(forKey: "read.size")
        size = s == 0 ? 17 : min(max(s, Self.sizes.lowerBound), Self.sizes.upperBound)
        speechLang = Markdown.SpeechLang(rawValue: d.string(forKey: "read.speechLang") ?? "") ?? .zh
        headingFontID = d.string(forKey: "read.headingFont") ?? "sans"
        headingColor = HeadingColor(rawValue: d.string(forKey: "read.headingColor") ?? "") ?? .accent
        headingSize = HeadingSize(rawValue: d.string(forKey: "read.headingSize") ?? "") ?? .standard
        lineGap = LineGap(rawValue: d.string(forKey: "read.lineGap") ?? "") ?? .standard
        paraGap = ParaGap(rawValue: d.string(forKey: "read.paraGap") ?? "") ?? .standard
        margin = Margin(rawValue: d.string(forKey: "read.margin") ?? "") ?? .medium
        align = Align(rawValue: d.string(forKey: "read.align") ?? "") ?? .left
        // 加同步之前就改过设置的：记成很早以前改的。各台设备先保持自己的，之后在哪台改一次，那一整套就带到别的设备；
        // 新装的（0）直接用别的设备上的
        changedAt = d.object(forKey: "read.changedAt") as? Double ?? (d.object(forKey: "read.font") == nil ? 0 : 1)
        d.set(changedAt, forKey: "read.changedAt")
    }

    private func save() {
        let d = UserDefaults.standard
        if !applying { changedAt = Date.now.timeIntervalSince1970 }
        d.set(changedAt, forKey: "read.changedAt")
        d.set(theme.rawValue, forKey: "read.theme")
        d.set(bodyFontID, forKey: "read.font")
        d.set(size, forKey: "read.size")
        d.set(speechLang.rawValue, forKey: "read.speechLang")
        d.set(headingFontID, forKey: "read.headingFont")
        d.set(headingColor.rawValue, forKey: "read.headingColor")
        d.set(headingSize.rawValue, forKey: "read.headingSize")
        d.set(lineGap.rawValue, forKey: "read.lineGap")
        d.set(paraGap.rawValue, forKey: "read.paraGap")
        d.set(margin.rawValue, forKey: "read.margin")
        d.set(align.rawValue, forKey: "read.align")
        if !applying { DeviceSync.writePrefs(self) }
    }

    /// 带给别的设备的那份
    var snapshot: [String: Any] {
        ["theme": theme.rawValue, "font": bodyFontID, "size": size, "speechLang": speechLang.rawValue,
         "headingFont": headingFontID, "headingColor": headingColor.rawValue, "headingSize": headingSize.rawValue,
         "lineGap": lineGap.rawValue, "paraGap": paraGap.rawValue, "margin": margin.rawValue, "align": align.rawValue]
    }

    /// 用别的设备上更新的设置。不认识的值（比如那台设备自己添加的字体）保持原样
    func apply(_ s: [String: Any], at: Double) {
        guard at > changedAt else { return }
        applying = true
        defer { applying = false }
        if let v = (s["theme"] as? String).flatMap(ReadTheme.init(rawValue:)), v != theme { theme = v }
        if let v = s["font"] as? String, v != bodyFontID, allFonts.contains(where: { $0.id == v }) { bodyFontID = v }
        if let v = s["size"] as? Double, v != size, Self.sizes.contains(v) { size = v }
        if let v = (s["speechLang"] as? String).flatMap(Markdown.SpeechLang.init(rawValue:)), v != speechLang { speechLang = v }
        if let v = s["headingFont"] as? String, v != headingFontID, allFonts.contains(where: { $0.id == v }) { headingFontID = v }
        if let v = (s["headingColor"] as? String).flatMap(HeadingColor.init(rawValue:)), v != headingColor { headingColor = v }
        if let v = (s["headingSize"] as? String).flatMap(HeadingSize.init(rawValue:)), v != headingSize { headingSize = v }
        if let v = (s["lineGap"] as? String).flatMap(LineGap.init(rawValue:)), v != lineGap { lineGap = v }
        if let v = (s["paraGap"] as? String).flatMap(ParaGap.init(rawValue:)), v != paraGap { paraGap = v }
        if let v = (s["margin"] as? String).flatMap(Margin.init(rawValue:)), v != margin { margin = v }
        if let v = (s["align"] as? String).flatMap(Align.init(rawValue:)), v != align { align = v }
        changedAt = at
        UserDefaults.standard.set(at, forKey: "read.changedAt")
        // 选的是系统可下载的字体（宋体、楷体……）：这台设备上没下过就下
        for f in [bodyFont, headingFontChoice] where f.downloadable && !Fonts.isAvailable(f.fontName) {
            if let name = f.fontName { Fonts.shared.downloadSystemFont(name) }
        }
    }

    /// iOS 默认不带宋体、楷体、仿宋（要在系统里另外下载），没装的不列出来；
    /// 自带的两款即使这次没打包进来也列着，标「未安装」
    /// 自带的两款、苹方，加上系统可下载的宋体、楷体、仿宋……（没下载的点了会下载）和自己添加的
    var allFonts: [BodyFont] {
        // 读一下下载状态，下载完了列表跟着刷新
        _ = Fonts.shared.downloadTick
        return BodyFont.builtins + Fonts.shared.userFonts
    }

    var bodyFont: BodyFont { allFonts.first { $0.id == bodyFontID } ?? BodyFont.builtins[0] }

    func body(_ scale: Double = 1) -> Font { Fonts.font(bodyFont.fontName, size: size * scale) }

    var headingFontChoice: BodyFont { allFonts.first { $0.id == headingFontID } ?? BodyFont.builtins[1] }
    func headingFont(_ size: Double) -> Font { Fonts.font(headingFontChoice.fontName, size: size).weight(.semibold) }
    /// 正文里的标题：## 及以上算章节标题，### 及以下（含整行加粗的小标题）算小标题
    func heading(_ level: Int) -> Font { headingFont(headingPoints(level)) }
    /// 第 level 级标题的字号（点）
    func headingPoints(_ level: Int) -> Double { size * headingSize.scales.scale(level: level) }
    /// 正文里标题的颜色：一到三级用标题颜色设置（强调色或跟正文同色），四到六级用次要字色
    func levelColor(_ level: Int, _ p: Palette) -> Color { level <= 3 ? headingTint(p) : p.ink2 }
    /// 正文里标题的 UIKit 字体（HeadingLabel 用，要定死行高）
    func headingUIFont(_ level: Int) -> UIFont { uiHeadingFont(size: headingPoints(level)) }
    /// 阅读页顶上的篇名
    var titleFont: Font { headingFont(titleSize) }
    var titleSize: Double { size * headingSize.scales.title }
    /// 篇名的 UIKit 字体（TitleText 用，要定死行高）：同 titleFont，标题字体 + semibold
    var titleUIFont: UIFont { uiHeadingFont(size: titleSize) }
    private func uiHeadingFont(size: Double) -> UIFont {
        let base = headingFontChoice.fontName.flatMap { UIFont(name: $0, size: size) }
        guard let base else { return .systemFont(ofSize: size, weight: .semibold) }
        let d = base.fontDescriptor.addingAttributes([.traits: [UIFontDescriptor.TraitKey.weight: UIFont.Weight.semibold]])
        return UIFont(descriptor: d, size: size)
    }
    /// 正文字体（MarkableText 用的就是它；SwiftUI Text 用的 body() 是同一款字、同一个字号）
    var bodyUIFont: UIFont { bodyFont.fontName.flatMap { UIFont(name: $0, size: size) } ?? .systemFont(ofSize: size) }
    /// 正文一行的高度 L：相邻两行正文基线的距离 = 字体行高 + 行距。阅读页的间距都按它算（ReaderSpacing）
    var lineStep: Double { bodyUIFont.lineHeight + lineSpacing }
    func headingTint(_ p: Palette) -> Color { headingColor == .accent ? p.accent : p.ink }
    var lineSpacing: Double { size * lineGap.factor }
    /// 这篇（这个页签）正文的行距：英文正文把整行高度收到 0.86 倍（TypeRule），中文照设置
    func lineSpacing(latin: Bool) -> Double {
        latin ? TypeRule.latinLineSpacing(fontLineHeight: bodyUIFont.lineHeight, lineSpacing: lineSpacing) : lineSpacing
    }
    var paraSpacing: Double { size * paraGap.factor }
}

// MARK: - 排版辅助

extension Font {
    static func heading(_ size: Double, weight: Font.Weight = .semibold) -> Font {
        Fonts.font(Fonts.heading, size: size).weight(weight)
    }
}

struct PaletteKey: EnvironmentKey { static let defaultValue = Palette.parchment }
extension EnvironmentValues {
    var palette: Palette {
        get { self[PaletteKey.self] }
        set { self[PaletteKey.self] = newValue }
    }
}

/// 根视图套一层：按阅读配色 + 系统深浅色算出当前的一套颜色，往下传
struct Themed: ViewModifier {
    @Environment(ReadPrefs.self) private var prefs
    @Environment(\.colorScheme) private var scheme
    func body(content: Content) -> some View {
        let p = prefs.theme.resolved(scheme)
        content
            .environment(\.palette, p)
            .tint(p.accent)
            .preferredColorScheme(prefs.theme == .auto ? nil : (p.isDark ? .dark : .light))
    }
}

extension View {
    /// iPad 上把滚动内容排成居中的一栏：铺满宽屏一行太长，读着累。窄屏（iPhone、分屏）不受影响
    func readableColumn(_ maxWidth: CGFloat = 720) -> some View { modifier(ReadableColumn(maxWidth: maxWidth)) }
}

private struct ReadableColumn: ViewModifier {
    let maxWidth: CGFloat
    @State private var width: CGFloat = 0

    func body(content: Content) -> some View {
        content
            .contentMargins(.horizontal, max(0, (width - maxWidth) / 2), for: .scrollContent)
            .onGeometryChange(for: CGFloat.self) { $0.size.width } action: { width = $0 }
    }
}
