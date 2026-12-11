import XCTest
@testable import Spark

final class RemarkLogicTests: XCTestCase {
    private func json(_ d: [String: Any]) -> Data { try! JSONSerialization.data(withJSONObject: d) }

    func testCanRemarkArticlesAndEpisodes() {
        XCTAssertTrue(RemarkLogic.canRemark(path: "剪藏/某篇.md"))
        XCTAssertTrue(RemarkLogic.canRemark(path: "论文/某篇.md"))
        XCTAssertTrue(RemarkLogic.canRemark(path: "信息/订阅甲/某篇.md"))
        XCTAssertTrue(RemarkLogic.canRemark(path: "播客/All-In/notes/第1期.md"))
        XCTAssertTrue(RemarkLogic.canRemark(path: "播客/All-In/transcripts/第1期.md"))
        XCTAssertTrue(RemarkLogic.canRemark(path: "会议/大会/speech/演讲.md"))
        XCTAssertTrue(RemarkLogic.canRemark(path: "会议/大会/专题/speech/演讲.md"))
        XCTAssertTrue(RemarkLogic.canRemark(path: "Spark/剪藏/某篇.md"))
    }

    func testCannotRemarkReviewVaultAndOthers() {
        XCTAssertFalse(RemarkLogic.canRemark(path: "报告/复盘/周.md"))
        XCTAssertFalse(RemarkLogic.canRemark(path: "@r/复盘/周.md"))
        XCTAssertFalse(RemarkLogic.canRemark(path: "保险箱/某篇.md"))
        XCTAssertFalse(RemarkLogic.canRemark(path: "Spark/保险箱/x/某篇.md"))
        XCTAssertFalse(RemarkLogic.canRemark(path: "播客/All-In/All-In.md"))
        XCTAssertFalse(RemarkLogic.canRemark(path: "信息/订阅甲/订阅甲.md"))
        XCTAssertFalse(RemarkLogic.canRemark(path: "剪藏/索引.md"))
        XCTAssertFalse(RemarkLogic.canRemark(path: "播客/All-In/notes/.隐藏.md"))
        XCTAssertFalse(RemarkLogic.canRemark(path: "笔记/随手记.md"))
        XCTAssertFalse(RemarkLogic.canRemark(path: "剪藏/图.png"))
    }

    func testNormalizeAndLimit() {
        XCTAssertEqual(RemarkLogic.normalize("  第一行\n第二行\r\n第三行 \n"), "第一行 第二行 第三行")
        XCTAssertFalse(RemarkLogic.isTooLong(String(repeating: "字", count: 2000)))
        XCTAssertTrue(RemarkLogic.isTooLong(String(repeating: "字", count: 2001)))
        XCTAssertEqual(RemarkLogic.counter("abc"), "3 / 2000")
        XCTAssertEqual(RemarkLogic.counter(String(repeating: "字", count: 2005)), "超出 5 字")
    }

    func testCanSaveAndClear() {
        XCTAssertFalse(RemarkLogic.canSave(text: "旧", base: "旧"))
        XCTAssertFalse(RemarkLogic.canSave(text: " 旧\n", base: "旧"))
        XCTAssertTrue(RemarkLogic.canSave(text: "新", base: "旧"))
        XCTAssertTrue(RemarkLogic.canSave(text: "新", base: ""))
        XCTAssertFalse(RemarkLogic.canSave(text: String(repeating: "字", count: 2001), base: ""))
        XCTAssertTrue(RemarkLogic.canClear(base: "旧"))
        XCTAssertFalse(RemarkLogic.canClear(base: "  "))
    }

    func testLoaded() {
        XCTAssertEqual(RemarkLogic.loaded(status: 200, data: json(["note": "嗯", "store": "file", "editable": true])), .note("嗯"))
        XCTAssertEqual(RemarkLogic.loaded(status: 200, data: json(["note": ""])), .note(""))
        XCTAssertEqual(RemarkLogic.loaded(status: 400, data: json(["error": "不支持"])), .failed("不支持"))
        XCTAssertEqual(RemarkLogic.loaded(status: 404, data: Data()), .failed("没找到这一篇"))
        XCTAssertEqual(RemarkLogic.loaded(status: 200, data: Data()), .failed("没读到备注"))
    }

    func testOutcome() {
        XCTAssertEqual(RemarkLogic.outcome(status: 200, data: json(["ok": true, "note": "存下的"]), sent: "x"), .saved(note: "存下的"))
        XCTAssertEqual(RemarkLogic.outcome(status: 200, data: Data(), sent: " a\nb "), .saved(note: "a b"))
        XCTAssertEqual(RemarkLogic.outcome(status: 409, data: json(["error": "别处改过", "cur": "电脑上的"]), sent: "x"), .conflict(cur: "电脑上的"))
        XCTAssertEqual(RemarkLogic.outcome(status: 409, data: Data(), sent: "x"), .conflict(cur: ""))
        XCTAssertEqual(RemarkLogic.outcome(status: 400, data: json(["error": "太长"]), sent: "x"), .failed("太长"))
        XCTAssertEqual(RemarkLogic.outcome(status: 400, data: Data(), sent: "x"), .failed("电脑没接受这条备注"))
        XCTAssertEqual(RemarkLogic.outcome(status: 500, data: Data(), sent: "x"), .failed("备注没存成"))
    }

    func testTexts() {
        XCTAssertTrue(RemarkLogic.conflictText(cur: "甲").contains("这篇的备注在别处改过了"))
        XCTAssertTrue(RemarkLogic.conflictText(cur: "甲").contains("甲"))
        XCTAssertTrue(RemarkLogic.conflictText(cur: "").contains("没有备注"))
        XCTAssertEqual(RemarkLogic.buttonTitle(hasNote: true), "改备注")
        XCTAssertEqual(RemarkLogic.buttonTitle(hasNote: false), "写备注")
    }

    func testNoteFlagDecoding() throws {
        let item = try JSONDecoder().decode(Item.self, from: json(["id": "剪藏/a.md", "title": "t", "date": "", "show": "", "files": [], "read": false, "note": true]))
        XCTAssertEqual(item.note, true)
        let old = try JSONDecoder().decode(Item.self, from: json(["id": "剪藏/a.md", "title": "t", "date": "", "show": "", "files": [], "read": false]))
        XCTAssertNil(old.note)
        let src = try JSONDecoder().decode(SourceInfo.self, from: json(["rel": "播客/a", "name": "a", "kind": "series", "count": 1, "latest": 0, "unread": 0, "category": "", "source_type": "", "note": true]))
        XCTAssertTrue(src.hasNote)
    }
}
