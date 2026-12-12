import SwiftUI

extension Notification.Name {
    /// 下载做完、忽略之后：待确认视频列表重新取
    static let pendingVideosChanged = Notification.Name("SparkPendingVideosChanged")
}

/// 超过 100 MB、等用户确认的视频（/read/api/clips/video/confirm，core/clip_video.confirm_list）
struct PendingVideo: Codable, Identifiable, Equatable {
    let path: String
    let title: String
    let size: Int
    let seconds: Int
    var id: String { path }
}

private struct PendingVideos: Codable {
    let items: [PendingVideo]
}

/// 纯逻辑：列表上的文字
enum PendingVideoLogic {
    /// 横幅上的一句
    static func bannerText(_ items: [PendingVideo]) -> String {
        items.count == 1 ? "1 个视频超过 100 MB，等你确认下载" : "\(items.count) 个视频超过 100 MB，等你确认下载"
    }

    /// 一行的副标题：「约 150 MB · 时长 17:58」（没量到时长就只写大小）
    static func detail(_ v: PendingVideo) -> String {
        let size = VideoDownload.sizeText(v.size)
        return v.seconds > 0 ? "\(size) · 时长 \(VideoDownload.durationText(v.seconds))" : size
    }
}

@MainActor
final class PendingVideosStore: ObservableObject {
    @Published var items: [PendingVideo] = []
    @Published var error: String?

    func load() async {
        guard let url = URL(string: "read/api/clips/video/confirm", relativeTo: SparkServer.baseURL),
              let (data, response) = try? await SparkServer.session.data(from: url),
              (response as? HTTPURLResponse)?.statusCode == 200,
              let list = try? JSONDecoder().decode(PendingVideos.self, from: data) else { return }
        items = list.items
    }

    /// 忽略：服务端去掉待下载标记。成功后重新取
    func ignore(_ v: PendingVideo) async {
        var req = URLRequest(url: URL(string: "read/api/clips/video/ignore", relativeTo: SparkServer.baseURL)!)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["path": v.path])
        guard let (data, response) = try? await SparkServer.session.data(for: req) else {
            error = "连不上 Spark 服务"
            return
        }
        if (response as? HTTPURLResponse)?.statusCode != 200 {
            error = ((try? JSONSerialization.jsonObject(with: data)) as? [String: Any])?["error"] as? String ?? "没忽略成"
            return
        }
        await load()
    }
}

/// 列表顶上的一行：「N 个视频超过 100 MB，等你确认下载 · 查看」。没有待确认的就不显示
struct PendingVideosBanner: View {
    @ObservedObject var model: AppModel
    @StateObject private var store = PendingVideosStore()
    @State private var open = false

    var body: some View {
        VStack(spacing: 4) {
            if !store.items.isEmpty {
                HStack(spacing: 6) {
                    Image(systemName: "arrow.down.circle").foregroundStyle(.secondary)
                    Text(PendingVideoLogic.bannerText(store.items)).lineLimit(2).foregroundStyle(SparkTheme.inkSecondary)
                    Button("查看") { open = true }.buttonStyle(.plain).foregroundStyle(.tint)
                    Spacer(minLength: 0)
                }
                .font(.callout)
                .padding(.horizontal, 12).padding(.vertical, 6)
                .background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 7))
            }
        }
        .padding(.horizontal, 10)
        .padding(.bottom, store.items.isEmpty ? 0 : 8)
        .task { await store.load() }
        .onChange(of: model.activity.jobs) { _, jobs in
            if jobs == 0 { Task { await store.load() } }
        }
        .onReceive(NotificationCenter.default.publisher(for: .pendingVideosChanged)) { _ in
            Task { await store.load() }
        }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
            Task { await store.load() }
        }
        .sheet(isPresented: $open) { PendingVideosSheet(model: model, store: store) }
    }
}

private struct PendingVideosSheet: View {
    @ObservedObject var model: AppModel
    @ObservedObject var store: PendingVideosStore
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("待确认的视频").font(.headline)
            Text("这些视频超过 100 MB，没有自动下载。下载的会存进笔记库；忽略的不再提醒，手机上再点「待下载」会重新出现。")
                .font(.callout).foregroundStyle(.secondary)
            if store.items.isEmpty {
                Text("没有待确认的视频了").foregroundStyle(.secondary).frame(maxWidth: .infinity, minHeight: 80)
            } else {
                List(store.items) { v in
                    HStack(spacing: 10) {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(v.title).lineLimit(2)
                            Text(PendingVideoLogic.detail(v)).font(.caption).foregroundStyle(.secondary)
                        }
                        Spacer(minLength: 8)
                        Button("下载") {
                            model.downloadVideo(path: v.path, confirmed: true)
                            dismiss()
                        }
                        .disabled(model.filling)
                        Button("忽略") { Task { await store.ignore(v) } }
                    }
                    .padding(.vertical, 2)
                }
                .frame(minHeight: 160)
            }
            if let e = store.error { Text(e).font(.callout).foregroundStyle(.red) }
            HStack { Spacer(); Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction) }
        }
        .padding(20)
        .frame(width: 520)
    }
}
