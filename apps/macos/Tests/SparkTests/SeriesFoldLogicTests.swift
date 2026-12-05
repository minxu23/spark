import XCTest
@testable import Spark

final class SeriesFoldLogicTests: XCTestCase {
    private func notice(_ id: String, _ folder: String, kind: String = "created") -> SeriesFoldNotice {
        SeriesFoldNotice(id: id, kind: kind, folder: folder, text: "t" + id, action: kind == "created" ? "撤销" : "折叠")
    }

    func testLatestShowsAllUpToThree() {
        let list = (1...4).map { notice("\($0)", "信息/s\($0)") }
        XCTAssertEqual(SeriesFoldLogic.visible(list, place: .latest).map(\.id), ["1", "2", "3"])
    }

    func testFeedFolderShowsOnlyItsOwn() {
        let list = [notice("a", "信息/mitchellh.com"), notice("b", "信息/pluralistic.net", kind: "suggested")]
        XCTAssertEqual(SeriesFoldLogic.visible(list, place: .show("信息/pluralistic.net")).map(\.id), ["b"])
        XCTAssertTrue(SeriesFoldLogic.visible(list, place: .clips).isEmpty)
    }

    func testEndpoint() {
        XCTAssertEqual(SeriesFoldLogic.endpoint(for: notice("a", "x")), "read/api/series-fold/undo")
        XCTAssertEqual(SeriesFoldLogic.endpoint(for: notice("a", "x", kind: "suggested")), "read/api/series-fold/accept")
    }
}
