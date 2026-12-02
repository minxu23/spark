import SwiftUI

/// 阅读区右侧检视栏：目录 / 批注 / 相关（设计文档 4.4，第 4 批）。宽 268，可折叠，开关记在 reader.inspectorOpen
struct InspectorView: View {
    @ObservedObject var model: AppModel
    @ObservedObject var pane: WebPane
    @State private var related: [RelatedEntry] = []
    @State private var relatedFor: String?
    @State private var loadingRelated = false

    var body: some View {
        VStack(spacing: 0) {
            Picker("检视栏", selection: $model.inspectorTab) {
                ForEach(InspectorTab.allCases) { tab in
                    if tab == .marks, !pane.marks.isEmpty {
                        Text("\(tab.title) \(pane.marks.count)").tag(tab)
                    } else {
                        Text(tab.title).tag(tab)
                    }
                }
            }
            .pickerStyle(.segmented)
            .labelsHidden()
            .padding(.horizontal, 12)
            .padding(.vertical, 10)
            Divider()
            Group {
                switch model.inspectorTab {
                case .toc: tocList
                case .marks: marksList
                case .related: relatedList
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        }
        .frame(width: 268)
        .background(SparkTheme.bgList)
        .onAppear { loadRelatedIfNeeded() }
        .onChange(of: pane.docPath) { loadRelatedIfNeeded() }
        .onChange(of: model.inspectorTab) { loadRelatedIfNeeded() }
    }

    private func empty(_ text: String) -> some View {
        Text(text)
            .font(.system(size: 12.5))
            .foregroundStyle(SparkTheme.inkMuted)
            .multilineTextAlignment(.leading)
            .padding(16)
            .frame(maxWidth: .infinity, alignment: .leading)
    }

    @ViewBuilder private var tocList: some View {
        if pane.toc.isEmpty {
            empty("这一篇没有分节标题。")
        } else {
            List(pane.toc) { entry in
                Button { pane.scroll(to: entry.id) } label: {
                    Text(entry.text)
                        .font(.system(size: 13))
                        .foregroundStyle(entry.sub ? SparkTheme.inkSecondary : SparkTheme.inkPrimary)
                        .lineLimit(2)
                        .padding(.leading, entry.sub ? 12 : 0)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
            }
            .listStyle(.plain)
            .scrollContentBackground(.hidden)
        }
    }

    @ViewBuilder private var marksList: some View {
        if pane.marks.isEmpty {
            empty("选中正文中的任意句子即可添加划线与批注。")
        } else {
            List(pane.marks) { mark in
                Button { pane.scrollToMark(mark.index) } label: {
                    HStack(alignment: .top, spacing: 8) {
                        RoundedRectangle(cornerRadius: 1)
                            .fill(SparkTheme.statusStar)
                            .frame(width: 3)
                        VStack(alignment: .leading, spacing: 4) {
                            Text(mark.quote)
                                .font(.system(size: 12.5))
                                .foregroundStyle(SparkTheme.inkPrimary)
                                .lineLimit(4)
                            if !mark.note.isEmpty {
                                Text(mark.note)
                                    .font(.system(size: 12))
                                    .foregroundStyle(SparkTheme.inkSecondary)
                                    .lineLimit(4)
                            }
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .padding(.vertical, 2)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
            }
            .listStyle(.plain)
            .scrollContentBackground(.hidden)
        }
    }

    @ViewBuilder private var relatedList: some View {
        if pane.docPath == nil {
            empty("节目总结这类汇总页没有相关推荐。")
        } else if loadingRelated && related.isEmpty {
            ProgressView().frame(maxWidth: .infinity).padding(20)
        } else if related.isEmpty {
            empty("还没有和这一篇相关的文章。")
        } else {
            List(related) { item in
                Button { model.openRelated(item.path) } label: {
                    VStack(alignment: .leading, spacing: 3) {
                        Text(item.title)
                            .font(.system(size: 13))
                            .foregroundStyle(SparkTheme.inkPrimary)
                            .lineLimit(2)
                        if !item.reason.isEmpty {
                            Text(item.reason)
                                .font(.system(size: 11.5))
                                .foregroundStyle(SparkTheme.inkMuted)
                                .lineLimit(2)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
            }
            .listStyle(.plain)
            .scrollContentBackground(.hidden)
        }
    }

    private func loadRelatedIfNeeded() {
        guard model.inspectorTab == .related, let path = pane.docPath, path != relatedFor else {
            if pane.docPath == nil { related = []; relatedFor = nil }
            return
        }
        relatedFor = path
        loadingRelated = true
        related = []
        Task {
            let got = await model.related(path)
            // 期间换了文章就丢掉
            if pane.docPath == path { related = got }
            loadingRelated = false
        }
    }
}
