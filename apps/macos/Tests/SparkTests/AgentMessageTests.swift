import XCTest
@testable import Spark

final class AgentMessageTests: XCTestCase {
    func testSourcesMessageParses() {
        XCTAssertEqual(AgentLogic.parse(["type": "sources"]), .sources)
        XCTAssertEqual(AgentLogic.parse(["type": "tags"]), .tags)
        XCTAssertNil(AgentLogic.parse(["type": "nope"]))
    }
}
