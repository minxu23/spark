import XCTest
import AppKit
@testable import Spark

final class SourceIconTests: XCTestCase {
    private func png(size: Int = 256, clearCorner: Bool) -> Data {
        let ctx = CGContext(data: nil, width: size, height: size, bitsPerComponent: 8, bytesPerRow: 0,
                            space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
        ctx.setFillColor(CGColor(red: 0.2, green: 0.4, blue: 0.8, alpha: 1))
        ctx.fill(CGRect(x: 0, y: 0, width: size, height: size))
        if clearCorner { ctx.clear(CGRect(x: 0, y: size - 2, width: 2, height: 2)) }
        let rep = NSBitmapImageRep(cgImage: ctx.makeImage()!)
        return rep.representation(using: .png, properties: [:])!
    }

    func testCacheKeyChangesWithIconV() {
        XCTAssertEqual(CoverKey.cacheKey(rel: "播客/A", iconV: nil), "播客/A")
        XCTAssertNotEqual(CoverKey.cacheKey(rel: "播客/A", iconV: 1), CoverKey.cacheKey(rel: "播客/A", iconV: 2))
        XCTAssertNotEqual(CoverKey.cacheKey(rel: "播客/A", iconV: 1), CoverKey.cacheKey(rel: "播客/A", iconV: nil))
    }

    func testCoverPathCarriesV() {
        XCTAssertEqual(CoverKey.path(rel: "会议/B", iconV: nil), "api/v1/sources/cover?rel=%E4%BC%9A%E8%AE%AE%2FB")
        XCTAssertTrue(CoverKey.path(rel: "会议/B", iconV: 1760000000123).hasSuffix("&v=1760000000123"))
    }

    func testSourceInfoDecodesIconV() throws {
        let d = try JSONSerialization.data(withJSONObject: ["rel": "会议/B", "name": "B", "kind": "summit", "count": 1, "latest": 0,
            "unread": 0, "category": "", "source_type": "", "cover": true, "icon_v": 1760000000123])
        let s = try JSONDecoder().decode(SourceInfo.self, from: d)
        XCTAssertEqual(s.iconV, 1760000000123)
        XCTAssertTrue(s.hasCover)
        XCTAssertEqual(PaletteLogic.sourceEntry(s).iconV, 1760000000123)
    }

    func testSolidIconIsNotLogo() {
        XCTAssertFalse(CoverImage.looksLikeLogo(png(clearCorner: false)))
        // 带透明角的图会被当标志；自选图标不走这个判断（CoverImage.load 里 iconV 不为空就铺满）
        XCTAssertTrue(CoverImage.looksLikeLogo(png(clearCorner: true)))
    }
}
