import XCTest
import AppKit
@testable import Spark

final class FoldLogicTests: XCTestCase {
    private func item(_ id: String, _ date: String, read: Bool = false, fold: String? = nil) -> Item {
        Item(id: id, title: "标题" + id, date: date, show: "s", files: [], read: read,
             fold: fold.map { FoldRef(id: $0, name: "组" + $0) })
    }

    func testGroupsAtLatestPosition() {
        // 列表顺序：a(无组)、b(组1,较旧)、c(组1,最新)、d(组2)
        let list = [item("a", "2026-12-04"), item("b", "2026-11-01", fold: "1"),
                    item("c", "2026-12-03", fold: "1"), item("d", "2026-12-02", fold: "2")]
        let out = FoldLogic.group(list)
        XCTAssertEqual(out.map(\.id), ["a", "fold:1", "fold:2"])
        guard case .fold(let g) = out[1] else { return XCTFail() }
        XCTAssertEqual(g.count, 2)
        XCTAssertEqual(g.latest.id, "c")
        XCTAssertEqual(g.latestLine, "最新：标题c")
        XCTAssertEqual(g.name, "组1")
    }

    func testLatestFirstWhenOlderComesFirstInList() {
        let out = FoldLogic.group([item("old", "2026-01-01", fold: "1"), item("x", "2026-05-05"), item("new", "2026-02-02", fold: "1")])
        // 最新是 new，组放在 new 的位置（x 之后）
        XCTAssertEqual(out.map(\.id), ["x", "fold:1"])
    }

    func testSameDateTakesFirstInList() {
        let out = FoldLogic.group([item("p", "2026-03-03", fold: "1"), item("q", "2026-03-03", fold: "1")])
        guard case .fold(let g) = out[0] else { return XCTFail() }
        XCTAssertEqual(g.latest.id, "p")
        XCTAssertEqual(out.count, 1)
    }

    func testNoFoldAndEmptyFoldIdStayItems() {
        let out = FoldLogic.group([item("a", "2026-01-01"), item("b", "2026-01-02", fold: "")])
        XCTAssertEqual(out.map(\.id), ["a", "b"])
        XCTAssertEqual(FoldLogic.group([]).count, 0)
    }

    func testUnreadAndSpan() {
        let list = [item("a", "2026-12-03", read: true, fold: "1"), item("b", "2026-11-28", fold: "1"), item("c", "2026-12-01", fold: "1")]
        guard case .fold(let g) = FoldLogic.group(list)[0] else { return XCTFail() }
        XCTAssertEqual(g.unread, 2)
        XCTAssertEqual(g.statusLine, "2 篇未读 · 11-28 至 12-03")
    }

    func testStatusLineEdgeCases() {
        XCTAssertEqual(FoldLogic.statusLine(unread: 0, dates: ["2026-12-03", "2026-12-03"]), "已读完 · 12-03")
        XCTAssertEqual(FoldLogic.statusLine(unread: 3, dates: ["", "bad"]), "3 篇未读")
        XCTAssertEqual(FoldLogic.dateSpan(["2025-12-31", "2026-01-02"]), "12-31 至 01-02")
        XCTAssertNil(FoldLogic.shortDate("12-03"))
        XCTAssertEqual(FoldLogic.shortDate("2026-12-03 10:00"), "12-03")
    }

    func testFoldLinks() {
        XCTAssertEqual(FoldLogic.foldID(inLink: "/read/fold/r1"), "r1")
        XCTAssertEqual(FoldLogic.foldID(inLink: "/read/fold/r%201?x=1"), "r 1")
        XCTAssertNil(FoldLogic.foldID(inLink: "/read/fold/"))
        XCTAssertNil(FoldLogic.foldID(inLink: "/read/fold/a/b"))
        XCTAssertNil(FoldLogic.foldID(inLink: "/read/f/剪藏/a.md"))
        XCTAssertEqual(FoldLogic.foldPath("r 1"), "read/fold/r%201")
        XCTAssertEqual(FoldLogic.query(ofLink: "/read/f/剪藏/a.md?fold=r1#x"), "?fold=r1")
        XCTAssertEqual(FoldLogic.query(ofLink: "/read/f/剪藏/a.md"), "")
        XCTAssertEqual(FoldLogic.query(ofLink: "/read/f/a.md?"), "")
    }

    func testDocPathIgnoresFoldQuery() {
        let url = URL(string: "http://127.0.0.1:8760/read/f/%E5%89%AA%E8%97%8F/a.md?fold=r1")
        XCTAssertEqual(InspectorLogic.docPath(fromReaderURL: url), "Spark/剪藏/a.md")
        XCTAssertNil(InspectorLogic.docPath(fromReaderURL: URL(string: "http://127.0.0.1:8760/read/fold/r1")))
    }

    func testItemDecodesFold() throws {
        let json = #"{"id":"a","title":"t","date":"2026-01-01","show":"s","files":[],"read":false,"fold":{"id":"r1","name":"组"}}"#
        let it = try JSONDecoder().decode(Item.self, from: Data(json.utf8))
        XCTAssertEqual(it.fold, FoldRef(id: "r1", name: "组"))
        let bare = try JSONDecoder().decode(Item.self, from: Data(#"{"id":"a","title":"t","date":"d","show":"s","files":[],"read":true}"#.utf8))
        XCTAssertNil(bare.fold)
    }
}

final class AgentLogicTests: XCTestCase {
    func testName() {
        XCTAssertEqual(AgentLogic.displayName(nil), "Spark")
        XCTAssertEqual(AgentLogic.displayName("  "), "Spark")
        XCTAssertEqual(AgentLogic.displayName(" 小火花 "), "小火花")
        XCTAssertEqual(AgentLogic.displayName(String(repeating: "a", count: 40)).count, 12)
    }

    func testParse() {
        XCTAssertEqual(AgentLogic.parse(["type": "name", "name": "阿星"]), .name("阿星"))
        XCTAssertEqual(AgentLogic.parse(["type": "rules"]), .rules)
        XCTAssertEqual(AgentLogic.parse(["type": "tags"]), .tags)
        XCTAssertEqual(AgentLogic.parse(["type": "close"]), .close)
        XCTAssertEqual(AgentLogic.parse(["type": "settings"]), .settings)
        XCTAssertEqual(AgentLogic.parse(["type": "open", "url": "/read/fold/r1"]), .open("/read/fold/r1"))
        XCTAssertEqual(AgentLogic.parse(["type": "open", "url": "/read/f/剪藏/a.md?fold=r1"]), .open("/read/f/剪藏/a.md?fold=r1"))
        XCTAssertNil(AgentLogic.parse(["type": "open", "url": "https://evil.com/read/x"]))
        XCTAssertNil(AgentLogic.parse(["type": "open", "url": "//evil.com/read/"]))
        XCTAssertNil(AgentLogic.parse(["type": "open", "url": "/api/v1/x"]))
        XCTAssertNil(AgentLogic.parse(["type": "open", "url": "/read/../x"]))
        XCTAssertNil(AgentLogic.parse(["type": "open"]))
        XCTAssertNil(AgentLogic.parse(["type": "zzz"]))
        XCTAssertNil(AgentLogic.parse("name"))
    }
}

final class ArticleMenuLogicTests: XCTestCase {
    func testFillTitle() {
        XCTAssertEqual(ArticleMenuLogic.fillTitle(fill: "translate", needs: true), "翻译成中文")
        XCTAssertEqual(ArticleMenuLogic.fillTitle(fill: "summary", needs: true), "补摘要")
        XCTAssertEqual(ArticleMenuLogic.fillTitle(fill: "both", needs: true), "补摘要和翻译")
        XCTAssertNil(ArticleMenuLogic.fillTitle(fill: nil, needs: false))
        XCTAssertNil(ArticleMenuLogic.fillTitle(fill: nil, needs: nil))
        XCTAssertEqual(ArticleMenuLogic.fillTitle(fill: nil, needs: true), "补摘要和翻译")   // 旧服务没有 fill
    }

    func testShowsResummarize() {
        XCTAssertTrue(ArticleMenuLogic.showsResummarize(legacy: nil, resummarize: true))
        XCTAssertTrue(ArticleMenuLogic.showsResummarize(legacy: nil, resummarize: nil))     // 旧服务没有字段
        XCTAssertFalse(ArticleMenuLogic.showsResummarize(legacy: nil, resummarize: false))  // 短文、订阅预告
        XCTAssertFalse(ArticleMenuLogic.showsResummarize(legacy: true, resummarize: nil))   // 旧写法
    }

    func testResummarizeTitleFollowsLacksSummary() {
        XCTAssertEqual(ArticleMenuLogic.resummarizeTitle(lacksSummary: true), "写摘要")
        XCTAssertEqual(ArticleMenuLogic.resummarizeTitle(lacksSummary: false), "重写摘要")
        XCTAssertEqual(ArticleMenuLogic.resummarizeTitle(lacksSummary: nil), "重写摘要")   // 旧服务没有字段：按有摘要算
        XCTAssertEqual(ArticleMenuLogic.vaultConfirmTitle(action: "resummarize", lacksSummary: true), "发送并写摘要")
        XCTAssertEqual(ArticleMenuLogic.vaultConfirmTitle(action: "resummarize", lacksSummary: nil), "发送并重写摘要")
        XCTAssertEqual(ArticleMenuLogic.vaultConfirmTitle(action: "translate", lacksSummary: true), "发送并翻译")
        // 服务端的键：条目 lacksSummary、保险箱条目 lacks_summary；没有这个键就是 nil
        let item = try? JSONDecoder().decode(Item.self, from: Data(#"{"id":"a","title":"t","date":"2026-12-01","show":"s","files":[],"read":false,"lacksSummary":true}"#.utf8))
        XCTAssertEqual(item?.lacksSummary, true)
        let entry = try? JSONDecoder().decode(VaultModel.Entry.self, from: Data(#"{"id":"a","lacks_summary":true}"#.utf8))
        XCTAssertEqual(entry?.lacks_summary, true)
        let old = try? JSONDecoder().decode(VaultModel.Entry.self, from: Data(#"{"id":"a"}"#.utf8))
        XCTAssertNil(old?.lacks_summary)
    }

    func testVideoTitle() {
        XCTAssertEqual(ArticleMenuLogic.videoTitle(video: "link"), "下载视频")
        XCTAssertEqual(ArticleMenuLogic.videoTitle(video: "pending"), "下载视频")
        XCTAssertNil(ArticleMenuLogic.videoTitle(video: "have"))   // 已下载
        XCTAssertNil(ArticleMenuLogic.videoTitle(video: nil))      // 没有视频、旧服务
    }

    func testVideoDownloadTexts() {
        XCTAssertEqual(VideoDownload.sizeText(150 * 1_048_576), "约 150 MB")
        XCTAssertEqual(VideoDownload.sizeText(1_288_490_189), "约 1.2 GB")
        XCTAssertEqual(VideoDownload.sizeText(0), "大小不明")
        XCTAssertEqual(VideoDownload.durationText(1078), "17:58")
        XCTAssertEqual(VideoDownload.durationText(3723), "1:02:03")
    }
}

final class CoverImageTests: XCTestCase {
    /// 4×4 的图：alpha(x, y) 给每个像素的透明度
    private func png(_ alpha: (Int, Int) -> CGFloat) -> Data {
        let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: 4, pixelsHigh: 4, bitsPerSample: 8, samplesPerPixel: 4,
                                   hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
        for x in 0..<4 { for y in 0..<4 { rep.setColor(NSColor(deviceRed: 0, green: 0, blue: 1, alpha: alpha(x, y)), atX: x, y: y) } }
        return rep.representation(using: .png, properties: [:])!
    }

    func testLooksLikeLogo() {
        XCTAssertTrue(CoverImage.looksLikeLogo(png { _, _ in 0 }))                       // 透明底（DeepMind）
        XCTAssertTrue(CoverImage.looksLikeLogo(png { x, _ in x == 1 || x == 2 ? 0 : 1 })) // 角上实、中间有缝（微软）
        XCTAssertTrue(CoverImage.looksLikeLogo(png { x, y in x == 0 && y == 0 ? 0.9 : 1 })) // 边缘半透明（a16z 徽章）
        XCTAssertFalse(CoverImage.looksLikeLogo(png { _, _ in 1 }))                      // 不透明的封面
        XCTAssertFalse(CoverImage.looksLikeLogo(Data("x".utf8)))                         // 不是图
    }
}
