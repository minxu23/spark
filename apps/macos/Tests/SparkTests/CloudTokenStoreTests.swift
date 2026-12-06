import XCTest
@testable import Spark

/// CloudTokenStore 在 macOS 上的存、取、删。
/// service 在代码里是固定的 "spark.cloud.token"（不改逻辑，所以换不了）：这里只用随机的假 account，只调 delete(account:)，
/// 绝不调 deleteAll()，不碰真实服务器地址对应的条目。令牌是随机字符串。
final class CloudTokenStoreTests: XCTestCase {
    private var account = ""
    private var other = ""

    override func setUp() {
        account = "test-\(UUID().uuidString.lowercased()).invalid"
        other = "test-\(UUID().uuidString.lowercased()).invalid"
    }

    override func tearDown() {
        CloudTokenStore.delete(account: account)
        CloudTokenStore.delete(account: other)
    }

    func testWriteLookupDelete() {
        let token = UUID().uuidString + UUID().uuidString
        XCTAssertEqual(CloudTokenStore.lookup(account: account), .missing)
        XCTAssertTrue(CloudTokenStore.write(token, account: account), "SecItemAdd 失败")
        XCTAssertEqual(CloudTokenStore.lookup(account: account), .token(token))
        CloudTokenStore.delete(account: account)
        XCTAssertEqual(CloudTokenStore.lookup(account: account), .missing)
    }

    func testOverwriteAndIsolation() {
        let a = UUID().uuidString, b = UUID().uuidString, c = UUID().uuidString
        XCTAssertTrue(CloudTokenStore.write(a, account: account))
        XCTAssertTrue(CloudTokenStore.write(b, account: account))
        XCTAssertEqual(CloudTokenStore.lookup(account: account), .token(b))
        XCTAssertTrue(CloudTokenStore.write(c, account: other))
        CloudTokenStore.delete(account: account)
        XCTAssertEqual(CloudTokenStore.lookup(account: account), .missing)
        XCTAssertEqual(CloudTokenStore.lookup(account: other), .token(c))
    }
}
