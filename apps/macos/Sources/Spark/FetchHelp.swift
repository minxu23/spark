import Foundation

/// 「帮公共订阅补取」：替公共订阅取 YouTube 字幕，传回服务器（v0.6 规格第六节，Mac 部件 M5）。
/// 这个文件只放纯逻辑和可注入的运行器；真实网络在 FetchWorker.swift。

struct FetchTask: Equatable {
    let id: String
    let videoID: String
}

struct CaptionTrack: Equatable {
    let baseURL: String
    let languageCode: String
    /// YouTube 的 kind == "asr"：自动字幕
    let auto: Bool
}

enum FetchLogic {
    static let defaultsKey = "cloud.fetchHelp"
    /// 字幕上限：和服务端一样 2 MiB
    static let maxSubtitleBytes = 2 * 1024 * 1024
    /// 视频页最多读多少（只为找字幕轨道列表）
    static let maxPageBytes = 3 * 1024 * 1024
    /// 没任务、出错时隔多久再领；做完一个后隔多久再领
    static let idleInterval: TimeInterval = 600
    static let busyInterval: TimeInterval = 120
    /// 429 以后多久不再领（服务端按 24 小时滚动算）
    static let dailyPause: TimeInterval = 24 * 3600
    /// 和 apps/summit/tracking.py 的 YOUTUBE_LANG_PREFS 一致；en 排第一，播客只认 en
    static let langPrefs = ["en", "zh-Hans", "zh-Hant", "zh"]

    // MARK: 状态码到动作

    enum ClaimAction: Equatable {
        case task, noTask
        /// 404：账号没授权。本次会话不再领，界面不提示
        case unsupported
        /// 429：今天领满了
        case dailyLimit
        case retryLater
    }

    static func claimAction(status: Int?) -> ClaimAction {
        switch status {
        case 200?: return .task
        case 204?: return .noTask
        case 404?: return .unsupported
        case 429?: return .dailyLimit
        default: return .retryLater
        }
    }

    enum PutAction: Equatable {
        case done
        /// 409 租约到期或别人先交、410 订阅已不在：放弃，不报告
        case abandon
        /// 404：没权限了，放弃并停止本次会话
        case abandonAndStop
        /// 400、413：格式不对，报告 fail
        case reportFail
        /// 网络错、5xx：放弃，租约到期服务端自己放回
        case retryLater
    }

    static func putAction(status: Int?) -> PutAction {
        switch status {
        case 200?: return .done
        case 409?, 410?: return .abandon
        case 404?: return .abandonAndStop
        case 400?, 413?: return .reportFail
        default: return .retryLater
        }
    }

    // MARK: 任务

    static func validVideoID(_ s: String) -> Bool {
        s.utf8.count == 11 && s.allSatisfy { $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "_" || $0 == "-") }
    }

    static func validTaskID(_ s: String) -> Bool {
        (1...64).contains(s.utf8.count) && s.allSatisfy { $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "_" || $0 == "-") }
    }

    /// 解析 claim 的 200 回复。只收 want == subtitle，id 和视频 id 都要合法
    static func parseTask(_ body: Data) -> FetchTask? {
        guard let o = (try? JSONSerialization.jsonObject(with: body)) as? [String: Any],
              let id = o["id"] as? String, let vid = o["video_id"] as? String,
              (o["want"] as? String) == "subtitle", validTaskID(id), validVideoID(vid) else { return nil }
        return FetchTask(id: id, videoID: vid)
    }

    // MARK: 字幕预检

    /// 传之前先自己看一遍：不空、不超 2 MiB、UTF-8、没有 NUL，VTT 以 WEBVTT 开头，或是 SRT（有时间行）
    static func subtitleProblem(_ data: Data) -> String? {
        if data.isEmpty { return "字幕是空的" }
        if data.count > maxSubtitleBytes { return "字幕太大" }
        guard var text = String(data: data, encoding: .utf8) else { return "字幕不是 UTF-8 文本" }
        if text.unicodeScalars.contains("\u{0}") { return "字幕里有不该出现的字符" }
        if text.hasPrefix("\u{FEFF}") { text.removeFirst() }
        if text.hasPrefix("WEBVTT") { return hasCue(text) ? nil : "字幕里没有字幕条" }
        return hasCue(text) ? nil : "字幕格式不对"
    }

    /// 有一行像「00:00:01.000 --> 00:00:02.000」，后面还有一行带字的
    private static func hasCue(_ text: String) -> Bool {
        let lines = text.replacingOccurrences(of: "\r\n", with: "\n").replacingOccurrences(of: "\r", with: "\n").split(separator: "\n", omittingEmptySubsequences: false)
        for (i, l) in lines.enumerated() where l.contains("-->") && l.contains(":") {
            if lines[(i + 1)...].first.map({ !$0.trimmingCharacters(in: .whitespaces).isEmpty }) == true { return true }
        }
        return false
    }

    // MARK: 语言选择（照 apps/summit/pipeline.py 的 _pick_subtitle_track）

    /// 同一种语言的地区、orig 变体归一；中文分简繁
    static func baseLang(_ code: String) -> String {
        let parts = code.lowercased().split(separator: "-").map(String.init).filter { $0 != "orig" }
        guard let first = parts.first else { return "" }
        if first == "zh" {
            return parts.dropFirst().contains { ["hant", "tw", "hk", "mo"].contains($0) } ? "zh-hant" : "zh-hans"
        }
        return first
    }

    /// 顺序：人工字幕（原样、同语言）、自动字幕的 orig、自动字幕本身
    static func pickTrack(_ tracks: [CaptionTrack], prefs: [String] = langPrefs) -> CaptionTrack? {
        let manual = tracks.filter { !$0.auto }.sorted { $0.languageCode < $1.languageCode }
        let auto = tracks.filter { $0.auto }.sorted { $0.languageCode < $1.languageCode }
        for p in prefs { if let t = manual.first(where: { $0.languageCode == p }) { return t } }
        for p in prefs { if let t = manual.first(where: { baseLang($0.languageCode) == baseLang(p) }) { return t } }
        for p in prefs {
            let orig = p.hasSuffix("-orig") ? p : p + "-orig"
            if let t = auto.first(where: { $0.languageCode == orig }) { return t }
        }
        for p in prefs { if let t = auto.first(where: { $0.languageCode.hasSuffix("-orig") && baseLang($0.languageCode) == baseLang(p) }) { return t } }
        for p in prefs { if let t = auto.first(where: { $0.languageCode == p }) { return t } }
        for p in prefs { if let t = auto.first(where: { baseLang($0.languageCode) == baseLang(p) }) { return t } }
        return nil
    }

    // MARK: 视频页里的字幕轨道

    /// 从视频页 HTML 里找 "captionTracks":[...]，解出轨道。找不到返回空
    static func parseCaptionTracks(html: String) -> [CaptionTrack] {
        guard let r = html.range(of: "\"captionTracks\":") else { return [] }
        let rest = html[r.upperBound...]
        guard rest.first == "[", let end = balancedEnd(rest) else { return [] }
        let arr = String(rest[rest.startIndex...end])
        guard let list = (try? JSONSerialization.jsonObject(with: Data(arr.utf8))) as? [[String: Any]] else { return [] }
        return list.compactMap { o in
            guard let url = o["baseUrl"] as? String, let lang = o["languageCode"] as? String, !lang.isEmpty else { return nil }
            return CaptionTrack(baseURL: url, languageCode: lang, auto: (o["kind"] as? String) == "asr")
        }
    }

    /// 以 [ 开头的文字里，配对的 ] 的位置（跳过字符串里的括号）
    private static func balancedEnd(_ s: Substring) -> String.Index? {
        var depth = 0, inString = false, escaped = false
        var i = s.startIndex
        while i < s.endIndex {
            let c = s[i]
            if inString {
                if escaped { escaped = false } else if c == "\\" { escaped = true } else if c == "\"" { inString = false }
            } else if c == "\"" { inString = true }
            else if c == "[" { depth += 1 }
            else if c == "]" { depth -= 1; if depth == 0 { return i } }
            i = s.index(after: i)
        }
        return nil
    }

    static func watchURL(_ videoID: String) -> URL? {
        guard validVideoID(videoID) else { return nil }
        return URL(string: "https://www.youtube.com/watch?v=\(videoID)&hl=en")
    }

    /// 轨道的字幕地址：只收 https 的 youtube.com，改成 fmt=vtt
    static func subtitleURL(_ track: CaptionTrack) -> URL? {
        guard var c = URLComponents(string: track.baseURL), c.scheme == "https",
              let host = c.host?.lowercased(), host == "youtube.com" || host.hasSuffix(".youtube.com") else { return nil }
        var items = (c.queryItems ?? []).filter { $0.name != "fmt" }
        items.append(URLQueryItem(name: "fmt", value: "vtt"))
        c.queryItems = items
        return c.url
    }
}

// MARK: 运行器（网络用注入的传输，测试不联网）

enum FetchFailure: Error, Equatable {
    /// 给人看的一句简短中文，直接作为 fail 的 reason
    case reason(String)
}

protocol FetchTransport {
    /// POST /fetch/claim。nil：网络错
    func claim() async -> (status: Int, body: Data)?
    /// 用本机网络取字幕：(语言, 字幕原文)
    func fetchSubtitle(videoID: String) async -> Result<(lang: String, data: Data), FetchFailure>
    /// PUT /fetch/<id>/result。nil：网络错
    func put(task: FetchTask, lang: String, data: Data) async -> Int?
    /// POST /fetch/<id>/fail
    func fail(task: FetchTask, reason: String) async
}

enum FetchTick: Equatable {
    case off, notLoggedIn, stopped, noTask, handled, error
}

final class FetchRunner {
    private let transport: FetchTransport
    private let enabled: () -> Bool
    private let loggedIn: () -> Bool
    private let now: () -> Date
    private(set) var unsupported = false
    private(set) var pausedUntil: Date?

    init(transport: FetchTransport, enabled: @escaping () -> Bool, loggedIn: @escaping () -> Bool, now: @escaping () -> Date = Date.init) {
        self.transport = transport; self.enabled = enabled; self.loggedIn = loggedIn; self.now = now
    }

    /// 换账号、换服务器后调：重新试
    func reset() { unsupported = false; pausedUntil = nil }

    /// 一轮：最多处理一个任务。开关关着或没登录时不发任何请求
    func tick() async -> FetchTick {
        guard enabled() else { return .off }
        guard loggedIn() else { return .notLoggedIn }
        if unsupported { return .stopped }
        if let p = pausedUntil { if now() < p { return .stopped }; pausedUntil = nil }
        let r = await transport.claim()
        switch FetchLogic.claimAction(status: r?.status) {
        case .unsupported: unsupported = true; return .stopped
        case .dailyLimit: pausedUntil = now().addingTimeInterval(FetchLogic.dailyPause); return .stopped
        case .noTask: return .noTask
        case .retryLater: return .error
        case .task: break
        }
        guard let body = r?.body, let task = FetchLogic.parseTask(body) else { return .error }
        guard enabled() else { return .off }       // 取之前开关被关了：不取。租约到期服务端自己放回
        switch await transport.fetchSubtitle(videoID: task.videoID) {
        case .failure(.reason(let why)):
            await transport.fail(task: task, reason: why)
            return .handled
        case .success(let s):
            if let problem = FetchLogic.subtitleProblem(s.data) {
                await transport.fail(task: task, reason: problem)
                return .handled
            }
            switch FetchLogic.putAction(status: await transport.put(task: task, lang: s.lang, data: s.data)) {
            case .done, .abandon: return .handled
            case .abandonAndStop: unsupported = true; return .stopped
            case .reportFail:
                await transport.fail(task: task, reason: "服务器说字幕格式不对")
                return .handled
            case .retryLater: return .error
            }
        }
    }

    /// 这一轮以后隔多久再来
    static func delay(after t: FetchTick) -> TimeInterval {
        switch t {
        case .handled: return FetchLogic.busyInterval
        case .stopped: return 3600
        default: return FetchLogic.idleInterval
        }
    }
}
