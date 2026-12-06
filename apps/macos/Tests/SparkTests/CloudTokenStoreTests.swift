import XCTest
import Security
@testable import Spark

/// CloudTokenStore 在 macOS 上的存、取、删。
/// 一律用测试 service "spark.cloud.token.test"（只在 DEBUG 下可换），绝不碰正式 service "spark.cloud.token"。
/// 只用随机的假 account。令牌是随机字符串。
final class CloudTokenStoreTests: XCTestCase {
    private static let testService = "spark.cloud.token.test"
    private var account = ""
    private var other = ""

    override func setUp() {
        CloudTokenStore.setServiceForTesting(Self.testService)
        guard CloudTokenStore.service == Self.testService else { return }   // 不是测试 service 就不删
        CloudTokenStore.deleteAll()
        account = "test-\(UUID().uuidString.lowercased()).invalid"
        other = "test-\(UUID().uuidString.lowercased()).invalid"
    }

    override func tearDown() {
        guard CloudTokenStore.service == Self.testService else { return }   // 不是测试 service 就不删
        CloudTokenStore.deleteAll()
        CloudTokenStore.setServiceForTesting(nil)
    }

    private func countAll() -> OSStatus {
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword,
                                kSecAttrService as String: Self.testService,
                                kSecMatchLimit as String: kSecMatchLimitAll,
                                kSecReturnAttributes as String: true,
                                kSecUseAuthenticationUI as String: kSecUseAuthenticationUIFail]
        var out: CFTypeRef?
        return SecItemCopyMatching(q as CFDictionary, &out)
    }

    func testWriteLookupDelete() {
        let token = UUID().uuidString + UUID().uuidString
        XCTAssertEqual(CloudTokenStore.lookup(account: account), .missing)
        XCTAssertTrue(CloudTokenStore.write(token, account: account), "SecItemAdd 失败")
        XCTAssertEqual(CloudTokenStore.lookup(account: account), .token(token))
        XCTAssertEqual(CloudTokenStore.delete(account: account), errSecSuccess)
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

    func testOverwriteSameAccountGivesNewValue() {
        let old = UUID().uuidString, new = UUID().uuidString
        XCTAssertTrue(CloudTokenStore.write(old, account: account))
        XCTAssertTrue(CloudTokenStore.write(new, account: account))
        XCTAssertEqual(CloudTokenStore.lookup(account: account), .token(new))
    }

    func testLookupMissingAccount() {
        XCTAssertEqual(CloudTokenStore.lookup(account: "test-\(UUID().uuidString.lowercased()).invalid"), .missing)
    }

    func testDeleteMissingIsNotFound() {
        XCTAssertEqual(CloudTokenStore.delete(account: account), errSecItemNotFound)
        XCTAssertFalse(CloudTokenStore.deleteFailed(errSecItemNotFound))
        XCTAssertFalse(CloudTokenStore.deleteFailed(errSecSuccess))
        XCTAssertTrue(CloudTokenStore.deleteFailed(errSecAuthFailed))
    }

    func testDeleteAllRemovesEveryItem() {
        let accounts = (0..<3).map { _ in "test-\(UUID().uuidString.lowercased()).invalid" }
        for a in accounts { XCTAssertTrue(CloudTokenStore.write(UUID().uuidString, account: a)) }
        XCTAssertEqual(countAll(), errSecSuccess)
        CloudTokenStore.deleteAll()
        XCTAssertEqual(countAll(), errSecItemNotFound)   // -25300
        for a in accounts { XCTAssertEqual(CloudTokenStore.lookup(account: a), .missing) }
    }
}
