import SwiftUI

/// 原生转写队列的数据：队列明细（/api/v1/transcribe-queue?detail=1）和正在跑的那一批（/api/v1/tasks/transcribe/<id>）
@MainActor
final class TranscribeQueueModel: ObservableObject {
    @Published var queue: TranscribeQueue?
    @Published var task: TranscribeTask?
    @Published var loading = false
    @Published var error: String?
    private var polling: Task<Void, Never>?

    /// 读一次队列（接口说明：每次现扫处理记录，别轮询；只在打开页面、开始、停止、批次结束时读）
    func reload(app: AppModel) async {
        guard app.state == .running else { return }
        loading = true
        defer { loading = false }
        guard let url = URL(string: "api/v1/transcribe-queue?detail=1", relativeTo: SparkServer.baseURL),
              let (data, response) = try? await SparkServer.session.data(from: url),
              (response as? HTTPURLResponse)?.statusCode == 200,
              let q = try? JSONDecoder().decode(TranscribeQueue.self, from: data) else {
            error = "读不到转写队列"
            return
        }
        error = nil
        queue = q
        app.transcribeQueueCount = q.count
        if let id = q.job_id, task?.id != id || task?.done == true {
            task = TranscribeTask(id: id, done: false, progress: nil)
        }
        if let t = task, !t.done { startPolling(app: app) }
    }

    func start(app: AppModel) async {
        let r = await send("POST", "api/v1/tasks", body: ["kind": "transcribe", "params": [String: Any]()])
        if let id = r.body?["id"] as? String {
            error = nil
            task = TranscribeTask(id: id, done: false, progress: nil)
            startPolling(app: app)
        } else {
            error = r.message ?? "没开始成"
        }
        await reload(app: app)
    }

    func stop(app: AppModel) async {
        await control("cancel", failed: "没停成")
    }

    /// 暂停：当前这一条做完后停下；续跑：接着做（第 6a 批）
    func pause(app: AppModel) async {
        await control("pause", failed: "没暂停成")
    }

    func resume(app: AppModel) async {
        await control("resume", failed: "没续跑成")
    }

    private func control(_ action: String, failed: String) async {
        guard let id = task?.id else { return }
        let r = await send("POST", "api/v1/tasks/transcribe/\(id)/\(action)", body: nil)
        if r.status != 200 { error = r.message ?? failed } else { error = nil }
        await poll()
    }

    func stopPolling() {
        polling?.cancel()
        polling = nil
    }

    private func startPolling(app: AppModel) {
        guard polling == nil else { return }
        polling = Task { [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                await self.poll()
                if self.task?.done != false {
                    self.polling = nil
                    await self.reload(app: app)
                    return
                }
                try? await Task.sleep(for: .seconds(2))
            }
        }
    }

    private func poll() async {
        guard let id = task?.id,
              let url = URL(string: "api/v1/tasks/transcribe/\(id)", relativeTo: SparkServer.baseURL),
              let (data, response) = try? await SparkServer.session.data(from: url) else { return }
        if (response as? HTTPURLResponse)?.statusCode == 404 {
            task = nil   // 服务重启过、记录清掉了
            return
        }
        if let t = try? JSONDecoder().decode(TranscribeTask.self, from: data) { task = t }
    }

    /// /api/v1/ 的写请求：带版本号和幂等键（每次新的操作一个新键）
    private func send(_ method: String, _ path: String, body: [String: Any]?) async -> (status: Int, body: [String: Any]?, message: String?) {
        guard let url = URL(string: path, relativeTo: SparkServer.baseURL) else { return (0, nil, nil) }
        var req = URLRequest(url: url)
        req.httpMethod = method
        req.setValue("1", forHTTPHeaderField: "X-Spark-Client-Version")
        req.setValue(UUID().uuidString, forHTTPHeaderField: "Idempotency-Key")
        if let body {
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        }
        guard let (data, response) = try? await SparkServer.session.data(for: req) else {
            return (0, nil, "连不上 Spark 服务")
        }
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        let message = (obj?["error"] as? [String: Any])?["message"] as? String
        return (status, obj, message)
    }
}

/// 工作台「转写队列」（设计文档 4.7，第 5 批）
struct TranscribeQueueView: View {
    @ObservedObject var model: AppModel
    @StateObject private var data = TranscribeQueueModel()

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            header
            metrics
            if let asr = data.queue?.asr, !asr.ready {
                asrNotice(asr.problem)
            }
            if let line = TranscribeLogic.taskLine(data.task) {
                taskBar(line)
            }
            if let e = data.error {
                Text(e)
                    .font(.system(size: 12.5))
                    .foregroundStyle(SparkTheme.statusWarn)
                    .padding(.horizontal, 24)
                    .padding(.bottom, 8)
            }
            Divider()
            list
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .background(SparkTheme.bgWindow)
        .task { await data.reload(app: model) }
        .onChange(of: model.state) { Task { await data.reload(app: model) } }
        .onDisappear { data.stopPolling() }
    }

    private var header: some View {
        HStack(alignment: .center, spacing: 12) {
            VStack(alignment: .leading, spacing: 2) {
                Text("转写队列")
                    .font(.system(size: 18, weight: .semibold))
                    .foregroundStyle(SparkTheme.inkPrimary)
                Text("没有字幕或字幕不完整的节目攒在这里，点了才开始转写。")
                    .font(.system(size: 12.5))
                    .foregroundStyle(SparkTheme.inkSecondary)
            }
            Spacer()
            Button { Task { await data.reload(app: model) } } label: { Image(systemName: "arrow.clockwise") }
                .buttonStyle(.borderless)
                .help("重新读取队列")
                .accessibilityLabel("重新读取队列")
                .disabled(data.loading)
            actionButton
        }
        .padding(.horizontal, 24)
        .padding(.top, 16)
        .padding(.bottom, 12)
    }

    @ViewBuilder private var actionButton: some View {
        switch TranscribeLogic.action(queue: data.queue, task: data.task, serverRunning: model.state == .running) {
        case .start:
            Button("开始转写") { Task { await data.start(app: model) } }
                .buttonStyle(.borderedProminent)
        case .running:
            HStack(spacing: 8) {
                Button("暂停") { Task { await data.pause(app: model) } }
                    .buttonStyle(.borderedProminent)
                    .help("当前这一条做完后停下，之后点「续跑」接着做")
                Button("停止这一批") { Task { await data.stop(app: model) } }
                    .buttonStyle(.bordered)
                    .help("当前这一条做完后停；没做的留在队列里，下次再开始")
            }
        case .paused:
            HStack(spacing: 8) {
                Button("续跑") { Task { await data.resume(app: model) } }
                    .buttonStyle(.borderedProminent)
                    .help("接着做这一批")
                Button("停止这一批") { Task { await data.stop(app: model) } }
                    .buttonStyle(.bordered)
                    .help("不再做这一批；没做的留在队列里，下次再开始")
            }
        case .stopping:
            Button("正在停止…") {}
                .buttonStyle(.bordered)
                .disabled(true)
        case .disabled(let why):
            Button("开始转写") {}
                .buttonStyle(.borderedProminent)
                .disabled(true)
                .help(why)
        }
    }

    private var metrics: some View {
        HStack(spacing: 12) {
            metric("待转写", data.queue.map { "\($0.count) 条" } ?? "—")
            metric("总时长", data.queue.map { TranscribeLogic.totalDuration(seconds: $0.seconds, unknown: $0.unknown) } ?? "—")
            metric("识别服务", data.queue?.asr.map { $0.label.isEmpty ? "未配置" : $0.label } ?? "—")
        }
        .padding(.horizontal, 24)
        .padding(.bottom, 12)
    }

    private func metric(_ title: String, _ value: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title)
                .font(.system(size: 12))
                .foregroundStyle(SparkTheme.inkMuted)
            Text(value)
                .font(.system(size: 15, weight: .semibold))
                .foregroundStyle(SparkTheme.inkPrimary)
                .monospacedDigit()
                .lineLimit(1)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(SparkTheme.bgList, in: RoundedRectangle(cornerRadius: 10))
        .overlay(RoundedRectangle(cornerRadius: 10).stroke(SparkTheme.borderHairline, lineWidth: 0.5))
        .accessibilityElement(children: .combine)
    }

    private func asrNotice(_ problem: String) -> some View {
        HStack(alignment: .top, spacing: 10) {
            Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(SparkTheme.statusWarn)
            VStack(alignment: .leading, spacing: 4) {
                Text("语音识别还没有配置好，转写开始不了。")
                    .font(.system(size: 13, weight: .medium))
                    .foregroundStyle(SparkTheme.inkPrimary)
                if !problem.isEmpty {
                    Text(problem)
                        .font(.system(size: 12))
                        .foregroundStyle(SparkTheme.inkSecondary)
                        .textSelection(.enabled)
                }
            }
            Spacer()
            Button("去设置") { model.openSettings("h-asr") }
        }
        .padding(12)
        .background(SparkTheme.bgList, in: RoundedRectangle(cornerRadius: 10))
        .padding(.horizontal, 24)
        .padding(.bottom, 12)
    }

    private func taskBar(_ line: String) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(line)
                .font(.system(size: 12.5))
                .foregroundStyle(SparkTheme.inkSecondary)
            if data.task?.done == false {
                if let f = TranscribeLogic.fraction(data.task) {
                    ProgressView(value: f)
                } else {
                    ProgressView().progressViewStyle(.linear)
                }
            }
        }
        .padding(.horizontal, 24)
        .padding(.bottom, 12)
    }

    @ViewBuilder private var list: some View {
        let items = data.queue?.items ?? []
        if data.queue == nil {
            VStack(spacing: 8) {
                if model.state == .running { ProgressView() }
                Text(model.state == .running ? "正在读取转写队列…" : "本机服务还没有启动")
                    .foregroundStyle(SparkTheme.inkMuted)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else if items.isEmpty {
            Text(data.queue?.count == 0 ? "没有等转写的条目。没有字幕的新节目会自动排到这里。" : "这个版本的本机服务不给逐条明细，重启服务后再看。")
                .foregroundStyle(SparkTheme.inkMuted)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else {
            Table(items) {
                TableColumn("节目") { e in
                    Text(e.title).lineLimit(2).help(e.title)
                }
                .width(min: 220, ideal: 360)
                TableColumn("所属") { e in
                    Text("\(TranscribeLogic.kindTitle(e.kind)) · \(e.source)")
                        .foregroundStyle(SparkTheme.inkSecondary)
                        .lineLimit(1)
                }
                .width(min: 140, ideal: 200)
                TableColumn("产出") { e in
                    Text(TranscribeLogic.spec(e)).foregroundStyle(SparkTheme.inkSecondary)
                }
                .width(min: 90, ideal: 110)
                TableColumn("时长") { e in
                    Text(TranscribeLogic.duration(e.seconds)).monospacedDigit().foregroundStyle(SparkTheme.inkSecondary)
                }
                .width(min: 70, ideal: 90)
            }
            if data.queue?.truncated == true {
                Text("只列出前 \(items.count) 条，一共 \(data.queue?.count ?? items.count) 条。")
                    .font(.system(size: 12))
                    .foregroundStyle(SparkTheme.inkMuted)
                    .padding(.horizontal, 24)
                    .padding(.vertical, 8)
            }
        }
    }
}
