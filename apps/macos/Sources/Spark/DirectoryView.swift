import AppKit
import SwiftUI

/// 来源封面：本机服务有缓存的显示封面，没有的显示同尺寸的首字母色块（设计文档 4.3）。
/// 封面载好后垫一层白底再画，色块和首字母不会从透明的地方透出来（DeepMind Blog、garymarcus 的图标是透明底）；
/// 带透明的图（网站图标、标志、a16z 的圆形徽章）按原比例缩到 85%、四周留白，不被圆角切掉；不透明的封面照旧铺满
struct SourceCover: View {
    let name: String
    let rel: String
    let hasCover: Bool
    /// 自选图标的版本；换图标后 .task 的键变，重新取图
    var iconV: Int64? = nil
    var corner: CGFloat = 10
    @State private var cover: CoverImage?

    var body: some View {
        GeometryReader { geo in
            let side = min(geo.size.width, geo.size.height)
            ZStack {
                SparkTheme.badgeColor(for: rel)
                Text(SidebarLogic.sourceAbbr(name))
                    .font(.system(size: max(9, side * 0.34), weight: .semibold))
                    .foregroundStyle(.white)
                    .minimumScaleFactor(0.5)
                    .padding(side * 0.08)
                if let cover {
                    Color.white
                    if cover.isLogo {
                        Image(nsImage: cover.image).resizable().scaledToFit().padding(side * CoverImage.logoInset)
                    } else {
                        Image(nsImage: cover.image).resizable().scaledToFill()
                    }
                }
            }
            .frame(width: side, height: side)
            .clipShape(RoundedRectangle(cornerRadius: corner, style: .continuous))
            .overlay(RoundedRectangle(cornerRadius: corner, style: .continuous).stroke(SparkTheme.borderHairline, lineWidth: 0.5))
        }
        .aspectRatio(1, contentMode: .fit)
        .accessibilityHidden(true)
        .task(id: hasCover ? CoverKey.cacheKey(rel: rel, iconV: iconV) : "") {
            cover = hasCover ? await CoverImage.load(rel, iconV: iconV) : nil
        }
    }
}

/// 封面图和它是不是标志类（带透明）；按来源缓存在内存里（侧栏、目录页、快速跳转共用，滚动时不重复取）
@MainActor
final class CoverImage {
    let image: NSImage
    let isLogo: Bool
    /// 标志类四周各留 7.5%：图占格子的 85%
    static let logoInset: CGFloat = 0.075

    init(image: NSImage, isLogo: Bool) {
        self.image = image
        self.isLogo = isLogo
    }

    private static let cache = NSCache<NSString, CoverImage>()

    static func load(_ rel: String, iconV: Int64? = nil) async -> CoverImage? {
        let key = CoverKey.cacheKey(rel: rel, iconV: iconV) as NSString
        if let hit = cache.object(forKey: key) { return hit }
        guard let url = AppModel.coverURL(rel, iconV: iconV),
              let (data, response) = try? await SparkServer.session.data(from: url),
              (response as? HTTPURLResponse)?.statusCode == 200,
              let image = NSImage(data: data) else { return nil }
        // 自选图标是 256×256 的整块图，铺满；不按透明度猜成标志缩到 85%
        let made = CoverImage(image: image, isLogo: iconV == nil && looksLikeLogo(data))
        cache.setObject(made, forKey: key)
        return made
    }

    /// 四个角、四条边的中点和正中间，有一处不是完全不透明，就当成标志类。
    /// 只看左上角不够：微软的四色方块角上是实的，方块之间的缝是透明的；a16z 的徽章边缘是半透明的
    nonisolated static func looksLikeLogo(_ data: Data) -> Bool {
        guard let rep = NSBitmapImageRep(data: data), rep.hasAlpha, rep.pixelsWide > 0, rep.pixelsHigh > 0 else { return false }
        let w = rep.pixelsWide - 1, h = rep.pixelsHigh - 1
        let points = [(0, 0), (w, 0), (0, h), (w, h), (w / 2, 0), (w / 2, h), (0, h / 2), (w, h / 2), (w / 2, h / 2)]
        return points.contains { x, y in (rep.colorAt(x: x, y: y)?.alphaComponent ?? 1) < 0.95 }
    }
}

/// 宽屏目录页：播客、信息、会议（设计文档 4.3，第 3 批）
struct DirectoryView: View {
    @ObservedObject var model: AppModel
    let kind: SourceKind
    @FocusState private var searchFocused: Bool
    @State private var remarking: RemarkTarget?

    private var query: Binding<DirectoryQuery> {
        Binding(get: { model.directoryQuery(kind) }, set: { model.setDirectoryQuery(kind, $0) })
    }

    private var all: [SourceInfo] { model.sources.filter { DirectoryLogic.matches($0, kind: kind.rawValue) } }
    private var visible: [SourceInfo] { DirectoryLogic.visible(model.sources, kind: kind.rawValue, query: query.wrappedValue) }

    private var purpose: String {
        switch kind {
        case .series: return "按节目看单集小结和整理稿"
        case .track: return "订阅的网站、博客和新闻源"
        case .summit: return "按会议看演讲整理，按年份分组"
        }
    }

    var body: some View {
        VStack(spacing: 0) {
            header
            filterBar
            Divider()
            content
        }
        .background(SparkTheme.bgWindow)
        .sheet(item: $remarking) { RemarkSheet(model: model, target: $0) }
    }

    private var header: some View {
        HStack(alignment: .center, spacing: 12) {
            VStack(alignment: .leading, spacing: 2) {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Text(kind.title)
                        .font(.system(size: 18, weight: .semibold))
                        .foregroundStyle(SparkTheme.inkPrimary)
                    Text("\(all.count) 个")
                        .font(.system(size: 12.5))
                        .foregroundStyle(SparkTheme.inkMuted)
                        .monospacedDigit()
                }
                Text(purpose)
                    .font(.system(size: 12.5))
                    .foregroundStyle(SparkTheme.inkSecondary)
            }
            Spacer(minLength: 12)
            HStack(spacing: 6) {
                Image(systemName: "magnifyingglass").foregroundStyle(SparkTheme.inkMuted)
                TextField("搜索\(kind.title)名称", text: query.search)
                    .textFieldStyle(.plain)
                    .focused($searchFocused)
                    .frame(width: 180)
                if !query.wrappedValue.search.isEmpty {
                    Button { query.wrappedValue.search = "" } label: { Image(systemName: "xmark.circle.fill") }
                        .buttonStyle(.plain)
                        .foregroundStyle(SparkTheme.inkMuted)
                        .accessibilityLabel("清除搜索")
                }
            }
            .padding(.horizontal, 8)
            .padding(.vertical, 6)
            .background(SparkTheme.bgList, in: RoundedRectangle(cornerRadius: 7))
            .overlay(RoundedRectangle(cornerRadius: 7).stroke(SparkTheme.borderStrong, lineWidth: 0.5))
            .background(Button("") { searchFocused = true }.keyboardShortcut("f", modifiers: [.command, .shift]).hidden())

            Menu {
                Picker("排序", selection: query.sort) {
                    ForEach(DirectorySort.allCases) { Text($0.title).tag($0) }
                }
                .pickerStyle(.inline)
                .labelsHidden()
            } label: {
                Label(query.wrappedValue.sort.title, systemImage: "arrow.up.arrow.down")
            }
            .menuStyle(.borderlessButton)
            .fixedSize()
            .help("排序")
        }
        .padding(.horizontal, 24)
        .padding(.top, 16)
        .padding(.bottom, 10)
    }

    private var filterBar: some View {
        HStack(spacing: 8) {
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 6) {
                    FilterPill(title: kind == .summit ? "全部年份" : "全部", count: nil,
                               on: query.wrappedValue.filter == nil) { query.wrappedValue.filter = nil }
                    ForEach(DirectoryLogic.filterOptions(model.sources, kind: kind.rawValue), id: \.0) { key, n in
                        FilterPill(title: key, count: n, on: query.wrappedValue.filter == key) {
                            query.wrappedValue.filter = query.wrappedValue.filter == key ? nil : key
                        }
                    }
                }
            }
            Spacer(minLength: 8)
            if kind != .summit {
                FilterPill(title: "仅看有未读", count: nil, on: query.wrappedValue.unreadOnly) {
                    query.wrappedValue.unreadOnly.toggle()
                }
            }
        }
        .padding(.horizontal, 24)
        .padding(.bottom, 12)
    }

    @ViewBuilder private var content: some View {
        let shown = visible
        if model.sources.isEmpty {
            VStack(spacing: 8) {
                if model.state == .running { ProgressView() }
                Text(model.state == .running ? "正在读取\(kind.title)…" : "本机服务还没有启动")
                    .foregroundStyle(SparkTheme.inkMuted)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else if shown.isEmpty {
            VStack(spacing: 10) {
                Text(all.isEmpty ? "还没有\(kind.title)" : "没有符合条件的\(kind.title)")
                    .foregroundStyle(SparkTheme.inkSecondary)
                if !all.isEmpty {
                    Button("清除搜索和筛选") { query.wrappedValue = DirectoryQuery(sort: query.wrappedValue.sort) }
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else {
            ScrollView {
                if kind == .summit {
                    LazyVStack(alignment: .leading, spacing: 28) {
                        ForEach(DirectoryLogic.yearGroups(shown), id: \.year) { group in
                            VStack(alignment: .leading, spacing: 12) {
                                Text(group.title)
                                    .font(.system(size: 13, weight: .semibold))
                                    .foregroundStyle(SparkTheme.inkSecondary)
                                grid(group.sources)
                            }
                        }
                    }
                    .padding(24)
                } else {
                    grid(shown).padding(24)
                }
            }
        }
    }

    private func grid(_ list: [SourceInfo]) -> some View {
        LazyVGrid(columns: [GridItem(.adaptive(minimum: 132, maximum: 184), spacing: 20, alignment: .top)],
                  alignment: .leading, spacing: 24) {
            ForEach(list) { source in
                SourceTile(model: model, source: source, kind: kind) {
                    remarking = RemarkTarget(rel: source.rel, title: source.name)
                }
            }
        }
    }
}

private struct FilterPill: View {
    let title: String
    let count: Int?
    let on: Bool
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(spacing: 4) {
                Text(title)
                if let count {
                    Text("\(count)").monospacedDigit().foregroundStyle(on ? SparkTheme.accent : SparkTheme.inkMuted)
                }
            }
            .font(.system(size: 12.5, weight: on ? .medium : .regular))
            .foregroundStyle(on ? SparkTheme.accent : SparkTheme.inkSecondary)
            .padding(.horizontal, 10)
            .padding(.vertical, 4)
            .background(on ? SparkTheme.accentSoft : SparkTheme.bgHover, in: Capsule())
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(on ? .isSelected : [])
    }
}

private struct SourceTile: View {
    @ObservedObject var model: AppModel
    let source: SourceInfo
    let kind: SourceKind
    let onRemark: () -> Void
    @State private var hovering = false
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        let fixed = model.isFixed(source.rel)
        VStack(alignment: .leading, spacing: 8) {
            SourceCover(name: source.name, rel: source.rel, hasCover: source.hasCover, iconV: source.iconV)
                .overlay(alignment: .topTrailing) {
                    if source.unread > 0, kind != .summit {
                        Text(source.unread > 99 ? "99+" : "\(source.unread)")
                            .font(.system(size: 11, weight: .semibold))
                            .monospacedDigit()
                            .foregroundStyle(.white)
                            .padding(.horizontal, 6)
                            .frame(minWidth: 20, minHeight: 20)
                            .background(SparkTheme.accent, in: Capsule())
                            .padding(6)
                            .accessibilityHidden(true)
                    }
                }
                .overlay(alignment: .topLeading) {
                    if hovering {
                        Button {
                            if fixed { model.unpinSource(source.rel) } else { model.pinSource(source.rel) }
                        } label: {
                            Image(systemName: fixed ? "pin.slash.fill" : "pin.fill")
                                .font(.system(size: 11, weight: .semibold))
                                .foregroundStyle(SparkTheme.inkPrimary)
                                .frame(width: 26, height: 26)
                                .background(.regularMaterial, in: Circle())
                        }
                        .buttonStyle(.plain)
                        .padding(6)
                        .help(fixed ? "取消固定" : "固定到侧栏")
                        .accessibilityLabel(fixed ? "取消固定" : "固定到侧栏")
                    } else if fixed {
                        Image(systemName: "pin.fill")
                            .font(.system(size: 9, weight: .bold))
                            .foregroundStyle(.white)
                            .frame(width: 18, height: 18)
                            .background(Color.black.opacity(0.45), in: Circle())
                            .padding(6)
                            .accessibilityHidden(true)
                    }
                }
                .shadow(color: .black.opacity(hovering ? 0.16 : 0), radius: hovering ? 8 : 0, y: hovering ? 3 : 0)
                .offset(y: hovering && !reduceMotion ? -2 : 0)
                .animation(reduceMotion ? nil : .easeOut(duration: 0.16), value: hovering)

            VStack(alignment: .leading, spacing: 2) {
                HStack(alignment: .firstTextBaseline, spacing: 4) {
                    Text(source.name)
                        .font(.system(size: 13, weight: source.unread > 0 ? .medium : .regular))
                        .foregroundStyle(SparkTheme.inkPrimary)
                        .lineLimit(2)
                        .fixedSize(horizontal: false, vertical: true)
                    if source.hasNote {
                        Image(systemName: "note.text").font(.system(size: 10)).foregroundStyle(SparkTheme.inkMuted)
                            .accessibilityHidden(true)
                    }
                }
                Text(DirectoryLogic.subtitle(source, kind: kind.rawValue))
                    .font(.system(size: 12))
                    .foregroundStyle(SparkTheme.inkMuted)
                    .monospacedDigit()
            }
        }
        .contentShape(Rectangle())
        .onHover { hovering = $0 }
        .onTapGesture { model.openFromDirectory(source.rel, kind: kind) }
        .contextMenu {
            Button(fixed ? "取消固定" : "固定到侧栏") {
                if fixed { model.unpinSource(source.rel) } else { model.pinSource(source.rel) }
            }
            Button(source.hasNote ? "改备注…" : "备注…", action: onRemark)
                .disabled(model.state != .running)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(source.name)，\(DirectoryLogic.subtitle(source, kind: kind.rawValue))\(source.hasNote ? "，" + RemarkLogic.markLabel : "")\(fixed ? "，已固定" : "")")
        .accessibilityAction(named: source.hasNote ? "改备注" : "写备注", onRemark)
        .accessibilityAddTraits(.isButton)
        .accessibilityAction { model.openFromDirectory(source.rel, kind: kind) }
    }
}
