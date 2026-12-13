import XCTest
@testable import Spark

/// 「帮公共订阅补取」的纯逻辑和运行器（v0.6 规格第六节）。不联网
final class FetchHelpTests: XCTestCase {
    private let vtt = Data("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nhello\n".utf8)

    final class Fake: FetchTransport {
        var claimResult: (status: Int, body: Data)? = (204, Data())
        var subtitle: Result<(lang: String, data: Data), FetchFailure> = .failure(.reason("没有找到字幕"))
        var putStatus: Int? = 200
        var claims = 0, puts = 0, fetches = 0
        var fails: [String] = []
        func claim() async -> (status: Int, body: Data)? { claims += 1; return claimResult }
        func fetchSubtitle(videoID: String) async -> Result<(lang: String, data: Data), FetchFailure> { fetches += 1; return subtitle }
        func put(task: FetchTask, lang: String, data: Data) async -> Int? { puts += 1; return putStatus }
        func fail(task: FetchTask, reason: String) async { fails.append(reason) }
    }

    private let taskBody = Data(#"{"id":"abc123","video_id":"dQw4w9WgXcQ","want":"subtitle","lease_until":1}"#.utf8)

    private func runner(_ f: Fake, on: Bool = true, loggedIn: Bool = true, now: @escaping () -> Date = Date.init) -> FetchRunner {
        FetchRunner(transport: f, enabled: { on }, loggedIn: { loggedIn }, now: now)
    }

    // MARK: 开关和停止

    func testOffSendsNothing() async {
        let f = Fake()
        let t = await runner(f, on: false).tick()
        XCTAssertEqual(t, .off)
        XCTAssertEqual(f.claims, 0)
    }

    func testNotLoggedInSendsNothing() async {
        let f = Fake()
        let t = await runner(f, loggedIn: false).tick()
        XCTAssertEqual(t, .notLoggedIn)
        XCTAssertEqual(f.claims, 0)
    }

    func testNotFoundStopsClaims() async {
        let f = Fake(); f.claimResult = (404, Data())
        let r = runner(f)
        let a = await r.tick(), b = await r.tick()
        XCTAssertEqual(a, .stopped); XCTAssertEqual(b, .stopped)
        XCTAssertEqual(f.claims, 1)
        r.reset()
        _ = await r.tick()
        XCTAssertEqual(f.claims, 2)
    }

    func testDailyLimitStopsUntilNextDay() async {
        let f = Fake(); f.claimResult = (429, Data())
        var clock = Date(timeIntervalSince1970: 1_000_000)
        let r = runner(f, now: { clock })
        _ = await r.tick(); _ = await r.tick()
        XCTAssertEqual(f.claims, 1)
        clock = clock.addingTimeInterval(FetchLogic.dailyPause + 1)
        f.claimResult = (204, Data())
        let t = await r.tick()
        XCTAssertEqual(t, .noTask)
        XCTAssertEqual(f.claims, 2)
    }

    func testNoTaskAndServerErrorWaitForNextRound() async {
        let f = Fake()
        let r = runner(f)
        let a = await r.tick()
        XCTAssertEqual(a, .noTask)
        f.claimResult = (503, Data())
        let b = await r.tick()
        XCTAssertEqual(b, .error)
        f.claimResult = nil
        let c = await r.tick()
        XCTAssertEqual(c, .error)
        XCTAssertEqual(f.fetches, 0)
    }

    // MARK: 一个任务

    func testPersonalFallbackOnlyForEmptyCaption() async throws {
        let vid = "R0JKCYZ8hng"
        let page = Data(#"{"captionTracks":[{"baseUrl":"https://www.youtube.com/api/timedtext","languageCode":"en"}]}"#.utf8)
        for mode in ["valid", "empty", "limited", "badLanguage", "unavailable"] {
            var calls = 0
            let transport = LiveFetchTransport { spec, limit in
                calls += 1
                switch calls {
                case 1: return CloudResponse(status: 200, body: page, headers: [:])
                case 2:
                    return CloudResponse(status: mode == "limited" ? 429 : 200,
                                         body: mode == "valid" ? self.vtt : Data(), headers: [:])
                default:
                    XCTAssertEqual(spec.url, SparkServer.baseURL.appendingPathComponent("summit/api/fetch_subtitle"))
                    XCTAssertEqual(spec.method, "POST")
                    XCTAssertNil(spec.headers["Authorization"])
                    XCTAssertNil(spec.headers["Cookie"])
                    XCTAssertEqual(try JSONDecoder().decode([String: String].self, from: XCTUnwrap(spec.body)),
                                   ["video_id": vid])
                    XCTAssertEqual(limit, FetchLogic.maxSubtitleBytes)
                    return CloudResponse(status: mode == "unavailable" ? 404 : 200, body: self.vtt,
                                         headers: ["content-language": mode == "badLanguage" ? "invalid" : "en-orig"])
                }
            }
            let result = await transport.fetchSubtitle(videoID: vid)
            XCTAssertEqual(calls, mode == "valid" || mode == "limited" ? 2 : 3)
            if mode == "valid" || mode == "empty" {
                let sub = try result.get()
                XCTAssertEqual(sub.lang, mode == "valid" ? "en" : "en-orig")
                XCTAssertEqual(sub.data, vtt)
            } else if case .success = result {
                XCTFail("不应接受字幕：\(mode)")
            }
        }
    }

    func testSuccessPutsSubtitle() async {
        let f = Fake(); f.claimResult = (200, taskBody); f.subtitle = .success(("en", vtt))
        let t = await runner(f).tick()
        XCTAssertEqual(t, .handled)
        XCTAssertEqual(f.puts, 1); XCTAssertTrue(f.fails.isEmpty)
    }

    func testFetchFailureReportsFail() async {
        let f = Fake(); f.claimResult = (200, taskBody)
        let t = await runner(f).tick()
        XCTAssertEqual(t, .handled)
        XCTAssertEqual(f.fails, ["没有找到字幕"]); XCTAssertEqual(f.puts, 0)
    }

    func testBadBodyIsNotUploaded() async {
        let f = Fake(); f.claimResult = (200, taskBody); f.subtitle = .success(("en", Data("<xml/>".utf8)))
        _ = await runner(f).tick()
        XCTAssertEqual(f.puts, 0); XCTAssertEqual(f.fails.count, 1)
    }

    func testPutStatusMapping() async {
        for (status, puts, fails) in [(409, 1, 0), (410, 1, 0), (400, 1, 1), (413, 1, 1), (500, 1, 0)] {
            let f = Fake(); f.claimResult = (200, taskBody); f.subtitle = .success(("en", vtt)); f.putStatus = status
            _ = await runner(f).tick()
            XCTAssertEqual(f.puts, puts, "\(status)"); XCTAssertEqual(f.fails.count, fails, "\(status)")
        }
        let f = Fake(); f.claimResult = (200, taskBody); f.subtitle = .success(("en", vtt)); f.putStatus = 404
        let r = runner(f)
        let t = await r.tick()
        XCTAssertEqual(t, .stopped); XCTAssertTrue(r.unsupported)
    }

    func testBadTaskBodySkipped() async {
        let f = Fake(); f.claimResult = (200, Data(#"{"id":"a/b","video_id":"dQw4w9WgXcQ","want":"subtitle"}"#.utf8))
        let t = await runner(f).tick()
        XCTAssertEqual(t, .error); XCTAssertEqual(f.fetches, 0)
    }

    // MARK: 映射、预检、选语言

    func testStatusMappings() {
        XCTAssertEqual(FetchLogic.claimAction(status: 200), .task)
        XCTAssertEqual(FetchLogic.claimAction(status: 204), .noTask)
        XCTAssertEqual(FetchLogic.claimAction(status: 404), .unsupported)
        XCTAssertEqual(FetchLogic.claimAction(status: 429), .dailyLimit)
        XCTAssertEqual(FetchLogic.claimAction(status: 401), .retryLater)
        XCTAssertEqual(FetchLogic.claimAction(status: nil), .retryLater)
        XCTAssertEqual(FetchLogic.putAction(status: 200), .done)
        XCTAssertEqual(FetchLogic.putAction(status: nil), .retryLater)
    }

    func testSubtitlePrecheck() {
        XCTAssertNil(FetchLogic.subtitleProblem(vtt))
        XCTAssertNil(FetchLogic.subtitleProblem(Data("\u{FEFF}WEBVTT\n\n00:01.000 --> 00:02.000\nhi\n".utf8)))
        XCTAssertNil(FetchLogic.subtitleProblem(Data("1\n00:00:01,000 --> 00:00:02,000\nhello\n".utf8)))
        XCTAssertNotNil(FetchLogic.subtitleProblem(Data()))
        XCTAssertNotNil(FetchLogic.subtitleProblem(Data("<transcript/>".utf8)))
        XCTAssertNotNil(FetchLogic.subtitleProblem(Data("WEBVTT\n\n".utf8)))
        XCTAssertNotNil(FetchLogic.subtitleProblem(Data("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n\n".utf8)))
        XCTAssertNotNil(FetchLogic.subtitleProblem(Data("WEBVTT\u{0}\n00:00:01.000 --> 00:00:02.000\nx\n".utf8)))
        XCTAssertNotNil(FetchLogic.subtitleProblem(Data([0xFF, 0xFE, 0x00])))
        var big = vtt; big.append(Data(repeating: 0x61, count: FetchLogic.maxSubtitleBytes))
        XCTAssertNotNil(FetchLogic.subtitleProblem(big))
    }

    private func track(_ code: String, auto: Bool) -> CaptionTrack { CaptionTrack(baseURL: "https://www.youtube.com/api/timedtext?v=x&lang=\(code)", languageCode: code, auto: auto) }

    func testLanguagePriority() {
        // 人工字幕胜过自动字幕
        XCTAssertEqual(FetchLogic.pickTrack([track("en", auto: true), track("en-US", auto: false)])?.languageCode, "en-US")
        // en 排在中文前面
        XCTAssertEqual(FetchLogic.pickTrack([track("zh-Hans", auto: false), track("en", auto: false)])?.languageCode, "en")
        // 自动字幕里 orig 先于本身
        XCTAssertEqual(FetchLogic.pickTrack([track("en", auto: true), track("en-orig", auto: true)])?.languageCode, "en-orig")
        // 简体偏好配不到繁体
        XCTAssertNil(FetchLogic.pickTrack([track("zh-TW", auto: false)], prefs: ["zh-Hans"]))
        XCTAssertEqual(FetchLogic.pickTrack([track("zh-TW", auto: false)], prefs: ["zh-Hant"])?.languageCode, "zh-TW")
        XCTAssertNil(FetchLogic.pickTrack([track("fr", auto: false), track("de", auto: true)]))
        XCTAssertNil(FetchLogic.pickTrack([]))
    }

    func testParseTracksFromPage() {
        let html = #"x"captionTracks":[{"baseUrl":"https:\/\/www.youtube.com\/api\/timedtext?v=a&lang=en","name":{"simpleText":"En ] [ x"},"languageCode":"en","kind":"asr"},{"baseUrl":"https:\/\/www.youtube.com\/api\/timedtext?v=a&lang=zh","languageCode":"zh-Hans"}],"audioTracks":[]"#
        let t = FetchLogic.parseCaptionTracks(html: html)
        XCTAssertEqual(t.count, 2)
        XCTAssertEqual(t[0].languageCode, "en"); XCTAssertTrue(t[0].auto); XCTAssertFalse(t[1].auto)
        XCTAssertEqual(t[0].baseURL, "https://www.youtube.com/api/timedtext?v=a&lang=en")
        XCTAssertTrue(FetchLogic.parseCaptionTracks(html: "<html></html>").isEmpty)
        XCTAssertTrue(FetchLogic.parseCaptionTracks(html: #""captionTracks":[{"a":"#).isEmpty)
    }

    func testSubtitleURLRules() {
        XCTAssertEqual(FetchLogic.subtitleURL(track("en", auto: false))?.absoluteString.hasSuffix("&fmt=vtt"), true)
        let other = CaptionTrack(baseURL: "https://evil.example.com/x?fmt=srv3", languageCode: "en", auto: false)
        XCTAssertNil(FetchLogic.subtitleURL(other))
        XCTAssertNil(FetchLogic.subtitleURL(CaptionTrack(baseURL: "http://www.youtube.com/x", languageCode: "en", auto: false)))
        let replaced = CaptionTrack(baseURL: "https://www.youtube.com/api/timedtext?fmt=srv3&v=a", languageCode: "en", auto: false)
        XCTAssertEqual(FetchLogic.subtitleURL(replaced)?.absoluteString, "https://www.youtube.com/api/timedtext?v=a&fmt=vtt")
        XCTAssertNil(FetchLogic.watchURL("short"))
        XCTAssertNotNil(FetchLogic.watchURL("dQw4w9WgXcQ"))
    }
}
