import SwiftUI

/// 「帮公共订阅补取」的真实网络和后台循环。开关在 UserDefaults（FetchLogic.defaultsKey），默认关；
/// 令牌走 CloudSession.authed；取字幕走 CloudHTTP.send（过 NetGate，临时会话：不带 Cookie 和登录，UA 写 Spark/1.0，有超时和体积上限）。
struct LiveFetchTransport: FetchTransport {
    var send: (CloudRequestSpec, Int) async throws -> CloudResponse = CloudHTTP.send

    private static func status(_ error: Error) -> Int? {
        if case CloudError.api(let s, _, _, _) = error { return s }
        return nil
    }

    func claim() async -> (status: Int, body: Data)? {
        do {
            let r = try await CloudSession.shared.authed(maxBytes: 4096) { try CloudRequest.make($0, method: "POST", path: "/fetch/claim", token: $1) }
            return (r.status, r.body)
        } catch { return Self.status(error).map { ($0, Data()) } }
    }

    func put(task: FetchTask, lang: String, data: Data) async -> Int? {
        do {
            let r = try await CloudSession.shared.authed(maxBytes: 4096) { ep, t in
                var spec = try CloudRequest.make(ep, method: "PUT", path: "/fetch/\(task.id)/result", query: [("video_id", task.videoID), ("lang", lang)], token: t)
                spec.body = data
                spec.headers["Content-Type"] = "text/plain; charset=utf-8"
                spec.timeout = 60
                return spec
            }
            return r.status
        } catch { return Self.status(error) }
    }

    func fail(task: FetchTask, reason: String) async {
        _ = try? await CloudSession.shared.authed(maxBytes: 4096) {
            try CloudRequest.make($0, method: "POST", path: "/fetch/\(task.id)/fail", token: $1, json: ["reason": String(reason.prefix(100))])
        }
    }

    private func get(_ url: URL, maxBytes: Int) async -> Result<CloudResponse, FetchFailure> {
        let spec = CloudRequestSpec(url: url, method: "GET", headers: ["User-Agent": "Spark/1.0", "Accept-Language": "en", "Accept": "*/*"], body: nil, timeout: 20)
        do {
            let r = try await send(spec, maxBytes)
            switch r.status {
            case 200..<300: return .success(r)
            case 429: return .failure(.reason("YouTube 限流了"))
            default: return .failure(.reason("YouTube 回了 \(r.status)"))
            }
        } catch is CancellationError {
            return .failure(.reason("已取消"))
        } catch CloudError.badResponse {
            return .failure(.reason("回复太大"))
        } catch CloudError.redirect {
            return .failure(.reason("被跳转到别处"))
        } catch {
            return .failure(.reason("连不上 YouTube"))
        }
    }

    /// YouTube 有时返回 200 和空字幕。让本机个人版重取一次，只发送视频 ID。
    private func personalSubtitle(videoID: String) async -> Result<(lang: String, data: Data), FetchFailure> {
        guard !Task.isCancelled else { return .failure(.reason("已取消")) }
        let url = SparkServer.baseURL.appendingPathComponent("summit/api/fetch_subtitle")
        do {
            let spec = CloudRequestSpec(url: url, method: "POST",
                headers: ["Content-Type": "application/json", "Accept": "text/vtt"],
                body: try JSONEncoder().encode(["video_id": videoID]), timeout: 180)
            let r = try await send(spec, FetchLogic.maxSubtitleBytes)
            guard r.status == 200 else { return .failure(.reason("本机补取字幕失败（\(r.status)）")) }
            guard let lang = r.headers["content-language"],
                  lang.range(of: #"^(en|zh)(-[A-Za-z0-9]{2,8})?$"#, options: .regularExpression) != nil
            else { return .failure(.reason("本机返回的字幕语言不对")) }
            // 跟直取的字幕一起交给 FetchRunner 做格式和大小检查。
            return .success((lang, r.body))
        } catch is CancellationError {
            return .failure(.reason("已取消"))
        } catch {
            return .failure(.reason("本机补取失败，请检查个人版服务"))
        }
    }

    func fetchSubtitle(videoID: String) async -> Result<(lang: String, data: Data), FetchFailure> {
        guard let page = FetchLogic.watchURL(videoID) else { return .failure(.reason("视频 id 不对")) }
        let html: String
        switch await get(page, maxBytes: FetchLogic.maxPageBytes) {
        case .failure(let f): return .failure(f)
        case .success(let r): html = String(decoding: r.body, as: UTF8.self)
        }
        let tracks = FetchLogic.parseCaptionTracks(html: html)
        guard !tracks.isEmpty else { return .failure(.reason("没有找到字幕")) }
        guard let track = FetchLogic.pickTrack(tracks) else { return .failure(.reason("没有可用语言的字幕")) }
        guard let url = FetchLogic.subtitleURL(track) else { return .failure(.reason("字幕地址不对")) }
        switch await get(url, maxBytes: FetchLogic.maxSubtitleBytes) {
        case .failure(let f): return .failure(f)
        case .success(let r):
            if r.body.isEmpty { return await personalSubtitle(videoID: videoID) }
            return .success((track.languageCode, r.body))
        }
    }
}

@MainActor
final class FetchWorker {
    static let shared = FetchWorker()

    private let runner = FetchRunner(
        transport: LiveFetchTransport(),
        enabled: { UserDefaults.standard.bool(forKey: FetchLogic.defaultsKey) },
        loggedIn: { MainActor.assumeIsolated { CloudSession.shared.loggedIn && CloudSession.shared.closing == nil } })      // 账号在注销中：不领任务（服务端会拒绝）
    private var loop: Task<Void, Never>?
    private var nextRun = Date()
    private var seenGeneration = -1

    /// Spark 启动后调一次。样例库模式不启动
    func start() {
        guard loop == nil, !Fixture.isOn else { return }
        loop = Task { [weak self] in
            while !Task.isCancelled {
                await self?.step()
                try? await Task.sleep(nanoseconds: 20_000_000_000)
            }
        }
    }

    /// 开关变了：打开时 10 秒后试一轮
    func settingChanged() { nextRun = Date().addingTimeInterval(10) }

    private func step() async {
        guard Date() >= nextRun else { return }
        let g = CloudSession.shared.generation
        if g != seenGeneration { seenGeneration = g; runner.reset() }
        let t = await runner.tick()
        nextRun = Date().addingTimeInterval(FetchRunner.delay(after: t))
    }
}

/// 云端「···」菜单里的开关
struct FetchHelpToggle: View {
    @AppStorage(FetchLogic.defaultsKey) private var on = false

    var body: some View {
        Toggle("帮公共订阅补取", isOn: $on)
            .onChange(of: on) { _, _ in FetchWorker.shared.settingChanged() }
            .help("开着时，Spark 用本机网络替公共订阅取 YouTube 字幕，不带任何登录信息")
    }
}
