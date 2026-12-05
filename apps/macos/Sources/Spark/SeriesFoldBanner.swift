import SwiftUI

/// 订阅里定期发布的系列自动折叠（core/series_fold.py）的提示：/read/api/series-fold 的一条
struct SeriesFoldNotice: Codable, Identifiable, Equatable {
    let id: String
    /// created：已经自动建了规则（可撤销）；suggested：只建议（可折叠）
    let kind: String
    /// 订阅文件夹，相对 Spark/（信息/<订阅>）
    let folder: String
    let text: String
    /// 按钮上的字：「撤销」「折叠」
    let action: String
}

private struct SeriesFoldNotices: Codable {
    let notices: [SeriesFoldNotice]
}

/// 纯逻辑：哪个位置显示哪几条
enum SeriesFoldLogic {
    /// 「最新」显示全部；订阅文件夹只显示这个订阅的；别的位置不显示。最多 3 条
    static func visible(_ notices: [SeriesFoldNotice], place: Place) -> [SeriesFoldNotice] {
        let shown: [SeriesFoldNotice]
        switch place {
        case .latest: shown = notices
        case .show(let rel): shown = notices.filter { $0.folder == rel }
        default: shown = []
        }
        return Array(shown.prefix(3))
    }

    /// 点按钮发到哪个接口
    static func endpoint(for notice: SeriesFoldNotice) -> String {
        notice.kind == "suggested" ? "read/api/series-fold/accept" : "read/api/series-fold/undo"
    }
}

/// 取提示、点按钮。AppModel 的取数函数是私有的，这里直接用 SparkServer.session
@MainActor
final class SeriesFoldStore: ObservableObject {
    @Published var notices: [SeriesFoldNotice] = []
    @Published var error: String?

    func load() async {
        guard let url = URL(string: "read/api/series-fold", relativeTo: SparkServer.baseURL),
              let (data, _) = try? await SparkServer.session.data(from: url),
              let list = try? JSONDecoder().decode(SeriesFoldNotices.self, from: data) else { return }
        notices = list.notices
    }

    /// 发 {id}；成功返回 true。服务回的新提示直接用上
    func send(_ path: String, _ id: String) async -> Bool {
        var req = URLRequest(url: URL(string: path, relativeTo: SparkServer.baseURL)!)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["id": id])
        guard let (data, response) = try? await SparkServer.session.data(for: req) else {
            error = "连不上 Spark 服务"
            return false
        }
        if (response as? HTTPURLResponse)?.statusCode != 200 {
            let body = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
            error = body?["error"] as? String ?? "没改成"
            return false
        }
        if let list = try? JSONDecoder().decode(SeriesFoldNotices.self, from: data) { notices = list.notices }
        return true
    }
}

/// 列表顶上的一行：「新订阅 X：已把 N 篇「组名」收成一组 · 撤销」或「X 里大部分是「组名」，要折起来吗 · 折叠」，右边 × 关掉
struct SeriesFoldBanner: View {
    @ObservedObject var model: AppModel
    @StateObject private var store = SeriesFoldStore()

    private var shown: [SeriesFoldNotice] {
        model.search.isEmpty ? SeriesFoldLogic.visible(store.notices, place: model.readPlace) : []
    }

    var body: some View {
        VStack(spacing: 4) {
            ForEach(shown) { n in
                HStack(spacing: 6) {
                    Image(systemName: "rectangle.stack").foregroundStyle(.secondary)
                    Text(n.text).lineLimit(2).foregroundStyle(SparkTheme.inkSecondary)
                    Button(n.action) { act(SeriesFoldLogic.endpoint(for: n), n.id, reload: true) }
                        .buttonStyle(.plain).foregroundStyle(.tint)
                    Spacer(minLength: 0)
                    Button { act("read/api/series-fold/dismiss", n.id, reload: false) } label: {
                        Image(systemName: "xmark")
                    }
                    .buttonStyle(.plain).foregroundStyle(.secondary)
                    .help(n.kind == "suggested" ? "不折叠，以后不再提" : "知道了")
                    .accessibilityLabel("关掉这条提示")
                }
                .font(.callout)
                .padding(.horizontal, 12).padding(.vertical, 6)
                .background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 7))
            }
        }
        .padding(.horizontal, 10)
        .padding(.bottom, shown.isEmpty ? 0 : 8)
        .task(id: model.readPlace) { await store.load() }
        .onChange(of: model.activity.jobs) { _, jobs in
            if jobs == 0 { Task { await store.load() } }   // 信息批次跑完：可能多了提示
        }
        .alert("没改成", isPresented: Binding(get: { store.error != nil }, set: { if !$0 { store.error = nil } })) {
            Button("好", role: .cancel) {}
        } message: {
            Text(store.error ?? "")
        }
    }

    private func act(_ path: String, _ id: String, reload: Bool) {
        Task {
            if await store.send(path, id), reload { model.refresh() }   // 规则变了：重取列表，折叠行跟着变
        }
    }
}
