import SwiftUI

/// 全局快速跳转（⌘K，设计文档 4.6）：空输入显示最近访问、固定、常看、书架；输入后按名称找来源、书架、工作台和文章
struct CommandPaletteView: View {
    @ObservedObject var model: AppModel
    @State private var text = ""
    @State private var highlighted: Int?
    @State private var articles: [Item] = []
    @State private var articleTask: Task<Void, Never>?
    @FocusState private var focused: Bool

    private var places: [PaletteEntry] {
        var out = [
            PaletteEntry(title: "最新", subtitle: "阅读", symbol: "tray", target: .place(Place.latest.key)),
            PaletteEntry(title: "稍后再读", subtitle: "阅读", symbol: "clock", target: .place(Place.later.key)),
            PaletteEntry(title: "星标", subtitle: "阅读", symbol: "star", target: .place(Place.starred.key)),
        ]
        if CloudLogic.entryVisible(fixtureOn: Fixture.isOn) {
            for row in model.cloud.rows() {
                out.append(PaletteEntry(title: CloudLogic.paletteTitle(row), subtitle: "阅读", symbol: row.symbol,
                                        target: .place(Place.cloud(tab: row.tab).key)))
            }
        }
        out += model.shelfOrder.map {
            PaletteEntry(title: $0.title, subtitle: "书架", symbol: $0.symbol, target: .place(Place.forShelf($0).key))
        }
        return out
    }

    /// 空输入时「书架」一组：组名已经写了书架，右边不再重复
    private var shelfEntries: [PaletteEntry] {
        model.shelfOrder.map {
            PaletteEntry(title: $0.title, subtitle: "", symbol: $0.symbol, target: .place(Place.forShelf($0).key))
        }
    }

    private var tools: [PaletteEntry] {
        Tool.allCases.map { PaletteEntry(title: $0.title, subtitle: "工作台 · \($0.group.title)", symbol: $0.symbol, target: .tool($0.rawValue)) }
    }

    private var articleEntries: [PaletteEntry] {
        articles.map { PaletteEntry(title: $0.title, subtitle: [$0.show, $0.date].filter { !$0.isEmpty }.joined(separator: "  "),
                                    symbol: "doc.text", target: .article($0.id)) }
    }

    private var sections: [PaletteSection] {
        let q = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if q.isEmpty {
            return PaletteLogic.emptySections(
                sources: model.sources,
                stats: model.sourceStats,
                fixed: model.fixedOrder,
                frequent: model.frequentShows.map(\.rel),
                shelf: shelfEntries
            )
        }
        return PaletteLogic.searchSections(query: q, sources: model.sources, places: places, tools: tools, articles: articleEntries)
    }

    var body: some View {
        let secs = sections
        let flat = PaletteLogic.flatten(secs)
        ZStack(alignment: .top) {
            Color.black.opacity(0.18)
                .ignoresSafeArea()
                .onTapGesture { close() }
                .accessibilityHidden(true)

            VStack(spacing: 0) {
                HStack(spacing: 8) {
                    Image(systemName: "magnifyingglass").foregroundStyle(SparkTheme.inkMuted)
                    TextField("跳到来源、文章或工具", text: $text)
                        .textFieldStyle(.plain)
                        .font(.system(size: 16))
                        .focused($focused)
                        .onSubmit { open(flat) }
                    Text("esc")
                        .font(.system(size: 11))
                        .foregroundStyle(SparkTheme.inkMuted)
                        .padding(.horizontal, 5)
                        .padding(.vertical, 1)
                        .overlay(RoundedRectangle(cornerRadius: 4).stroke(SparkTheme.borderStrong, lineWidth: 0.5))
                        .accessibilityHidden(true)
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 12)
                Divider()
                if flat.isEmpty {
                    Text(text.isEmpty ? "还没有可跳转的内容" : "没有找到「\(text)」")
                        .foregroundStyle(SparkTheme.inkMuted)
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 28)
                } else {
                    ScrollViewReader { proxy in
                        ScrollView {
                            LazyVStack(alignment: .leading, spacing: 0, pinnedViews: []) {
                                ForEach(secs) { section in
                                    Text(section.title)
                                        .font(.system(size: 11.5, weight: .semibold))
                                        .foregroundStyle(SparkTheme.inkMuted)
                                        .padding(.horizontal, 14)
                                        .padding(.top, 10)
                                        .padding(.bottom, 4)
                                    ForEach(section.entries) { entry in
                                        let index = flat.firstIndex(of: entry)
                                        PaletteRow(entry: entry, highlighted: index != nil && index == highlighted)
                                            .id(entry.id)
                                            .onTapGesture { go(entry) }
                                            .onHover { if $0 { highlighted = index } }
                                    }
                                }
                            }
                            .padding(.bottom, 8)
                        }
                        .onChange(of: highlighted) {
                            if let h = highlighted, flat.indices.contains(h) { proxy.scrollTo(flat[h].id) }
                        }
                    }
                }
            }
            .frame(width: 560)
            .frame(maxHeight: 460)
            .fixedSize(horizontal: false, vertical: true)
            .background(SparkTheme.bgElevated, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
            .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).stroke(SparkTheme.borderStrong, lineWidth: 0.5))
            .shadow(color: .black.opacity(0.22), radius: 24, y: 10)
            .padding(.top, 72)
            .onKeyPress(.downArrow) { highlighted = PaletteLogic.move(highlighted, by: 1, count: flat.count); return .handled }
            .onKeyPress(.upArrow) { highlighted = PaletteLogic.move(highlighted, by: -1, count: flat.count); return .handled }
            .onKeyPress(.escape) { close(); return .handled }
        }
        .onAppear {
            focused = true
            highlighted = flat.isEmpty ? nil : 0
        }
        .onChange(of: text) {
            highlighted = 0
            searchArticles()
        }
        .onDisappear { articleTask?.cancel() }
    }

    private func searchArticles() {
        articleTask?.cancel()
        let q = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard q.count >= 2 else { articles = []; return }
        articleTask = Task {
            try? await Task.sleep(for: .milliseconds(250))
            guard !Task.isCancelled else { return }
            let found = await model.searchArticles(q)
            guard !Task.isCancelled else { return }
            // 同一篇的几个文件（小结、整理稿、文字记录）只留第一个
            var seen = Set<String>()
            articles = found.filter { seen.insert($0.title).inserted }
        }
    }

    private func open(_ flat: [PaletteEntry]) {
        guard let h = highlighted, flat.indices.contains(h) else { return }
        go(flat[h])
    }

    private func go(_ entry: PaletteEntry) {
        let hit: Item? = {
            if case .article(let id) = entry.target { return articles.first { $0.id == id } }
            return nil
        }()
        model.go(to: entry.target, searchQuery: text.trimmingCharacters(in: .whitespacesAndNewlines), hit: hit)
    }

    private func close() {
        model.paletteVisible = false
    }
}

private struct PaletteRow: View {
    let entry: PaletteEntry
    let highlighted: Bool

    var body: some View {
        HStack(spacing: 10) {
            if case .source = entry.target {
                SourceCover(name: entry.title, rel: entry.rel, hasCover: entry.hasCover, iconV: entry.iconV, corner: 5)
                    .frame(width: 24, height: 24)
            } else {
                Image(systemName: entry.symbol.isEmpty ? "doc" : entry.symbol)
                    .font(.system(size: 13))
                    .foregroundStyle(SparkTheme.inkSecondary)
                    .frame(width: 24, height: 24)
            }
            Text(entry.title)
                .font(.system(size: 13.5))
                .foregroundStyle(SparkTheme.inkPrimary)
                .lineLimit(1)
            Spacer(minLength: 8)
            Text(entry.subtitle)
                .font(.system(size: 12))
                .foregroundStyle(SparkTheme.inkMuted)
                .lineLimit(1)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 6)
        .background(highlighted ? SparkTheme.bgSelected : Color.clear)
        .contentShape(Rectangle())
        .accessibilityElement(children: .combine)
        .accessibilityAddTraits(highlighted ? [.isButton, .isSelected] : .isButton)
    }
}
