import SwiftUI

/// 四个页签共用的页头：系统大标题下面一行状态（一句话），再下面一条分区栏。
/// 分区栏是这一页的第一层切换（最新的来源、书架的分类、复盘的两块），用文字加下划线；
/// 分区里面再筛（剪藏的标签）才用胶囊按钮，两层看起来不一样。

/// 大标题下的一句话：同步到哪了、书架上有多少、这几天读了多少
struct PageStatus: View {
    let text: String
    var warning = false
    @Environment(\.palette) private var p

    var body: some View {
        Text(text)
            .font(.system(size: 13.5))
            .foregroundStyle(warning ? p.danger : p.ink2)
            .lineLimit(1).minimumScaleFactor(0.85)
            .frame(maxWidth: .infinity, alignment: .leading)
            .listRowBackground(Color.clear).listRowSeparator(.hidden)
            .listRowInsets(EdgeInsets(top: 0, leading: 20, bottom: 2, trailing: 20))
    }
}

/// 分区栏：选中的字加粗、下面一道强调色短线；放不下时左右滑。
/// 切换时只有短线滑过去带动画；selection 本身不带动画地改，外面整份列表的内容直接换，
/// 不把列表的替换包进动画（列表在动画里整份换内容，UICollectionView 可能报行数不对而崩溃）
struct SectionTabs<T: Hashable>: View {
    let items: [(value: T, label: String)]
    @Binding var selection: T
    @Environment(\.palette) private var p
    @Namespace private var bar
    @State private var barAt: T?      // 短线停在哪一项：单独带动画，nil 时跟着 selection

    var body: some View {
        ScrollViewReader { proxy in
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 22) {
                ForEach(Array(items.enumerated()), id: \.offset) { _, item in
                    let on = item.value == selection
                    Button {
                        var plain = Transaction()
                        plain.disablesAnimations = true
                        withTransaction(plain) { selection = item.value }
                        withAnimation(.easeOut(duration: 0.18)) { barAt = item.value }
                    } label: {
                        VStack(spacing: 7) {
                            Text(item.label)
                                .font(.system(size: 15.5, weight: on ? .semibold : .regular))
                                .foregroundStyle(on ? p.ink : p.ink2)
                            if (barAt ?? selection) == item.value {
                                Capsule().fill(p.accent).frame(height: 2.5).matchedGeometryEffect(id: "bar", in: bar)
                            } else {
                                Capsule().fill(.clear).frame(height: 2.5)
                            }
                        }
                        .fixedSize()
                        .frame(minHeight: 44)
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityAddTraits(on ? [.isSelected, .isButton] : .isButton)
                    .id(item.label)
                }
            }
            .padding(.horizontal, 20)
        }
        .contentMargins(.horizontal, 0, for: .scrollContent)
        // 别处改了 selection（比如代码里切到某一栏）：短线直接跟过去
        .onChange(of: selection) { _, now in
            if barAt != now { barAt = now }
            // 选中的那一项滚到中间：切换时带动画
            if let label = items.first(where: { $0.value == now })?.label {
                withAnimation(.easeOut(duration: 0.2)) { proxy.scrollTo(label, anchor: .center) }
            }
        }
        // 出现时（比如切回这一页）：不带动画直接放到中间
        .onAppear {
            if let label = items.first(where: { $0.value == selection })?.label {
                proxy.scrollTo(label, anchor: .center)
            }
        }
        }
        .overlay(alignment: .bottom) { Rectangle().fill(p.rule).frame(height: 0.5) }
        .listRowBackground(Color.clear).listRowSeparator(.hidden)
        .listRowInsets(EdgeInsets(top: 4, leading: 0, bottom: 8, trailing: 0))
    }
}

extension View {
    /// 只把点击区域放大到 44pt 高（HIG 的最小触控尺寸）：看得见的大小不变，放在按钮的 label 里、背景和描边之后
    func tapTarget() -> some View { frame(minHeight: 44).contentShape(Rectangle()) }
}

/// 列表右上角的排序：一个小圆图标，点开选怎么排（剪藏、书架各分类、节目页共用）。
/// 不单独占一行：放在标签一行、数量一行或分组标题的右边
struct SortMenu: View {
    let options: [(value: String, label: String)]
    @Binding var selection: String
    @Environment(\.palette) private var p

    private var current: String { options.first { $0.value == selection }?.label ?? options.first?.label ?? "" }

    var body: some View {
        Menu {
            Picker("排序", selection: $selection) {
                ForEach(options, id: \.value) { Text($0.label).tag($0.value) }
            }
        } label: {
            Image(systemName: "arrow.up.arrow.down").font(.system(size: 14, weight: .medium)).foregroundStyle(p.ink2)
                .frame(width: 34, height: 34).overlay(Circle().stroke(p.rule))
                .frame(width: 44, height: 44).contentShape(Rectangle())
        }
        .accessibilityLabel("排序：\(current)")
    }
}

/// 书架分类最上面一行：左边写有多少、现在怎么排，右边是排序图标
struct SortBar: View {
    let count: String
    let options: [(value: String, label: String)]
    @Binding var selection: String
    @Environment(\.palette) private var p

    var body: some View {
        HStack(spacing: 8) {
            let label = options.first { $0.value == selection }?.label ?? options.first?.label ?? ""
            Text("\(count)，\(label)").font(.system(size: 13)).foregroundStyle(p.ink2)
            Spacer(minLength: 0)
            SortMenu(options: options, selection: $selection)
        }
        .listRowBackground(Color.clear).listRowSeparator(.hidden)
        .listRowInsets(EdgeInsets(top: 0, leading: 20, bottom: 0, trailing: 12))
    }
}

/// 中文名称按拼音排（「Anthropic」「百川」「Claude」排在一起，不是英文全在前）
enum NameOrder {
    private static let zh = Locale(identifier: "zh_Hans")
    static func less(_ a: String, _ b: String) -> Bool {
        a.compare(b, options: [.caseInsensitive, .numeric], range: nil, locale: zh) == .orderedAscending
    }
}
