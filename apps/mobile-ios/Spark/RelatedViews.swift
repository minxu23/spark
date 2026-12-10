import SwiftUI

/// 阅读页文末的「相关推荐」：电脑算好写进 Spark/.related.json（RelatedIndex），手机只读、查到书架上的哪一篇、点开。
/// 书架上找不到的（那份文件没同步到手机）不显示；一条都找不到整段不出现。

struct RelatedRow: Identifiable {
    enum Target { case doc(Doc), episode(Episode) }
    let target: Target
    let type: String, title: String, source: String, date: String   // date：yyyyMMdd
    let reason: String
    let id: String
}

/// 索引按同步时刻记着：同一次同步里翻几篇文章不重读重解析
@MainActor private enum RelatedCache {
    static var stamp: TimeInterval?
    static var index = RelatedIndex(json: nil)

    /// 文件有几 MB、几万条：解析放到后台，主线程只读文件、换结果，免得同步后第一次打开文章卡一下
    static func load(_ vault: Vault) async -> RelatedIndex {
        let now = vault.lastSync?.timeIntervalSince1970 ?? 0
        if stamp != now {
            let text = vault.localText("Spark/.related.json")
            index = await Task.detached(priority: .userInitiated) { RelatedIndex(json: text) }.value
            stamp = now
        }
        return index
    }
}

struct RelatedSection: View {
    let key: String
    /// 滚动定位用的 id（目录里的「相关推荐」滚到这里）
    static let anchor = "related-section"
    /// 有几条推荐：读页拿它决定目录里放不放「相关推荐」
    var onCount: (Int) -> Void = { _ in }
    @Environment(Vault.self) private var vault
    @Environment(\.palette) private var p
    @State private var rows: [RelatedRow] = []

    var body: some View {
        // 外层用 VStack 不用 Group：还没有结果时里面是空的，Group 上的 .task 不会跑，就永远出不来
        VStack(alignment: .leading, spacing: 0) {
            if !rows.isEmpty {
                VStack(alignment: .leading, spacing: 0) {
                    Text("相关推荐").font(.heading(17)).foregroundStyle(p.ink).padding(.bottom, 6)
                    ForEach(rows) { row in
                        link(row) {
                            VStack(alignment: .leading, spacing: 5) {
                                Text(Markdown.latinQuotes(row.title)).font(.heading(16)).foregroundStyle(p.ink).lineSpacing(2).lineLimit(2)
                                HStack(spacing: 8) {
                                    Text(row.type).font(.system(size: 11, weight: .medium)).foregroundStyle(p.ink2)
                                        .padding(.horizontal, 6).padding(.vertical, 2).background(p.chip, in: Capsule())
                                    Text(row.source).font(.system(size: 12.5)).foregroundStyle(p.ink2).lineLimit(1)
                                    Text(Dates.label(row.date)).font(.system(size: 12.5)).foregroundStyle(p.ink2).fixedSize()
                                }
                                if !row.reason.isEmpty {
                                    Text(row.reason).font(.system(size: 12.5)).foregroundStyle(p.ink2).lineLimit(2)
                                }
                            }
                            .padding(.vertical, 10)
                            .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
                            .contentShape(Rectangle())
                        }
                        Rectangle().fill(p.rule).frame(height: 0.5)
                    }
                }
                .padding(.top, 12).padding(.bottom, 16)
            }
        }
        .task(id: "\(key)|\(vault.library.shows.count)|\(vault.library.clips.count)|\(vault.lastSync?.timeIntervalSince1970 ?? 0)") {
            let refs = await RelatedCache.load(vault).items(for: key)
            let lib = vault.library
            rows = await Task.detached(priority: .userInitiated) { Self.resolve(refs, in: lib) }.value
            onCount(rows.count)
        }
        .id(Self.anchor)
    }

    @ViewBuilder
    private func link<L: View>(_ row: RelatedRow, @ViewBuilder _ label: @escaping () -> L) -> some View {
        switch row.target {
        // 不用 PlainLink：它靠 List 的行把整行变成可点的，这里在 ScrollView 里，藏起来的链接没有大小、点不到
        case .doc(let d): NavigationLink(value: d, label: label).buttonStyle(.plain)
        case .episode(let e): NavigationLink(value: e, label: label).buttonStyle(.plain)
        }
    }

    /// 推荐的路径 → 书架上的一篇。键的算法同 TagModel.collect：剪藏、论文、没有处理记录的信息文章用自己的路径，
    /// 单集用几份稿子的主文件（TagIndex.mainFile）；简报不在标签里，这里也不收
    nonisolated static func resolve(_ refs: [RelatedRef], in lib: Library) -> [RelatedRow] {
        let want = Set(refs.map(\.path))
        var found: [String: RelatedRow] = [:]
        func add(_ d: Doc) {
            let k = RelatedIndex.relative(d.path)
            guard want.contains(k), found[k] == nil else { return }
            found[k] = RelatedRow(target: .doc(d), type: d.kind.label, title: d.title, source: d.source, date: d.date, reason: "", id: k)
        }
        lib.clips.forEach(add)
        lib.papers.forEach(add)
        for s in lib.shows {
            for e in s.episodes {
                let paths = [e.notePath, e.speechPath, e.transcriptPath, e.articlePath].compactMap { $0 }.map(RelatedIndex.relative)
                guard !paths.isEmpty else { continue }
                let k = TagIndex.mainFile(paths)
                if want.contains(k), found[k] == nil {
                    found[k] = RelatedRow(target: .episode(e), type: e.kind.label, title: e.title, source: e.showName, date: e.date, reason: "", id: k)
                }
            }
            if s.kind == .track && s.name != "简报" { s.docs.forEach(add) }
        }
        // 保持电脑排好的顺序；同一篇出现两次只留第一次
        var seen = Set<String>()
        return refs.compactMap { r in
            guard var row = found[r.path], seen.insert(r.path).inserted else { return nil }
            row = RelatedRow(target: row.target, type: row.type, title: row.title, source: row.source, date: row.date, reason: r.reason, id: row.id)
            return row
        }
    }
}
