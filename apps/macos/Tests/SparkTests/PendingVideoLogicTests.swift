import XCTest
@testable import Spark

final class PendingVideoLogicTests: XCTestCase {
    private func video(_ n: Int, size: Int = 157_286_400, seconds: Int = 1078) -> PendingVideo {
        PendingVideo(path: "Spark/剪藏/\(n).md", title: "视频\(n)", size: size, seconds: seconds)
    }

    func testBannerText() {
        XCTAssertEqual(PendingVideoLogic.bannerText([video(1)]), "1 个视频超过 100 MB，等你确认下载")
        XCTAssertEqual(PendingVideoLogic.bannerText([video(1), video(2)]), "2 个视频超过 100 MB，等你确认下载")
    }

    func testDetailWithAndWithoutDuration() {
        XCTAssertEqual(PendingVideoLogic.detail(video(1)), "约 150 MB · 时长 17:58")
        XCTAssertEqual(PendingVideoLogic.detail(video(1, seconds: 0)), "约 150 MB")
    }

    func testDecodesServerItems() throws {
        let json = #"{"items":[{"path":"Spark/剪藏/a.md","title":"某条推文","size":157286400,"seconds":1078}]}"#
        struct Wrap: Codable { let items: [PendingVideo] }
        let w = try JSONDecoder().decode(Wrap.self, from: Data(json.utf8))
        XCTAssertEqual(w.items.first?.id, "Spark/剪藏/a.md")
    }
}
