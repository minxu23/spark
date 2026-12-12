import XCTest
@testable import Spark

/// 下载到临时文件：对着本机回环地址上的小服务器（tests/test_cloud_account_client.py 起的）跑一遍。
/// 没有 SPARK_DL_BASE 环境变量时跳过。不联外网
final class CloudDownloadLoopbackTests: XCTestCase {
    private func base() throws -> String { try XCTUnwrap(ProcessInfo.processInfo.environment["SPARK_DL_BASE"], "没有 SPARK_DL_BASE：跳过") }
    private func spec(_ path: String) throws -> CloudRequestSpec {
        let b = try base()
        return CloudRequestSpec(url: URL(string: b + path)!, method: "GET", headers: ["Authorization": "Bearer t", "Accept": "application/zip"], body: nil)
    }

    func testDownloadsToFileWithProgressAndName() async throws {
        try XCTSkipIf(ProcessInfo.processInfo.environment["SPARK_DL_BASE"] == nil)
        let seen = LockedMax()
        let d = try await CloudHTTP.download(try spec("/api/v1/account/export")) { seen.note($0) }
        defer { try? FileManager.default.removeItem(at: d.file) }
        XCTAssertEqual(d.filename, "导出 1.zip")                                      // filename* 里的中文
        let attrs = try FileManager.default.attributesOfItem(atPath: d.file.path)
        XCTAssertEqual((attrs[.size] as? NSNumber)?.intValue, 3_000_000)
        XCTAssertEqual((attrs[.posixPermissions] as? NSNumber)?.intValue, 0o600)
        XCTAssertGreaterThan(seen.value, 0)
        XCTAssertTrue(d.file.lastPathComponent.hasPrefix("spark-export-"))
    }

    func testErrorStatusesBecomeCloudErrors() async throws {
        try XCTSkipIf(ProcessInfo.processInfo.environment["SPARK_DL_BASE"] == nil)
        for (path, status, code) in [("/409", 409, "export_running"), ("/503", 503, "export_busy"), ("/429", 429, "rate_limited"), ("/403", 403, "account_closing")] {
            do {
                _ = try await CloudHTTP.download(try spec(path))
                XCTFail(path)
            } catch let e as CloudError {
                guard case .api(let s, let c, _, let retry) = e else { return XCTFail("\(e)") }
                XCTAssertEqual(s, status); XCTAssertEqual(c, code)
                if status == 429 { XCTAssertEqual(retry, 120) }
            }
        }
    }

    func testRedirectRefusedAndCancel() async throws {
        try XCTSkipIf(ProcessInfo.processInfo.environment["SPARK_DL_BASE"] == nil)
        do { _ = try await CloudHTTP.download(try spec("/redirect")); XCTFail("redirect") }
        catch let e as CloudError { XCTAssertEqual(e, .redirect) }
        let t = Task { try await CloudHTTP.download(try spec("/slow")) }
        try await Task.sleep(nanoseconds: 300_000_000)
        t.cancel()
        do { _ = try await t.value; XCTFail("cancel") } catch is CancellationError {}
    }
}

private final class LockedMax: @unchecked Sendable {
    private let lock = NSLock()
    private var v: Int64 = 0
    var value: Int64 { lock.lock(); defer { lock.unlock() }; return v }
    func note(_ n: Int64) { lock.lock(); v = max(v, n); lock.unlock() }
}
