import XCTest
@testable import Spark

final class CloudLogicTests: XCTestCase {
    // MARK: Place.cloud

    func testPlaceCloudRoundTrip() {
        XCTAssertEqual(Place.cloud.key, "cloud")
        XCTAssertEqual(Place(key: "cloud"), .cloud)
        XCTAssertEqual(Place(key: Place.cloud.key), Place.cloud)
        XCTAssertTrue(Place.cloud.isWideStage)
        XCTAssertFalse(Place.cloud.isDirectory)
        XCTAssertFalse(Place.cloud.isClipList)
        XCTAssertEqual(Place.cloud.query, "cloud")
        // 别的键不受影响
        XCTAssertEqual(Place(key: "vault"), .vault)
        XCTAssertEqual(Place(key: "latest"), .latest)
        XCTAssertEqual(Place(key: "nonsense"), .latest)
    }

    func testFixtureHidesEntryAndRestoreFallsBack() {
        XCTAssertFalse(CloudLogic.entryVisible(fixtureOn: true))
        XCTAssertTrue(CloudLogic.entryVisible(fixtureOn: false))
        XCTAssertEqual(CloudLogic.restore(.cloud, fixtureOn: true), .latest)
        XCTAssertEqual(CloudLogic.restore(.cloud, fixtureOn: false), .cloud)
        XCTAssertEqual(CloudLogic.restore(.vault, fixtureOn: true), .vault)
    }

    // MARK: 本机地址

    func testLocalHosts() {
        for h in ["localhost", "LOCALHOST", "localhost.", "a.localhost", "127.0.0.1", "127.9.9.9", "0.0.0.0", "[::1]", "::1", "::",
                  "::ffff:127.0.0.1", "::ffff:0.0.0.0", "0:0:0:0:0:0:0:1", "127.1", "2130706433", "0x7f.1", "0177.0.0.1", "", "fe80::1%en0", "::127.0.0.1"] {
            XCTAssertTrue(CloudLogic.isLocalHost(h), h)
        }
        XCTAssertTrue(CloudLogic.isLocalHost(nil))
        for h in ["example.com", "www.example.org", "a.b.c.example.com", "localhost.example.com", "2001:db8::1", "::ffff:8.8.8.8", "xn--fiq228c.com"] {
            XCTAssertFalse(CloudLogic.isLocalHost(h), h)
        }
    }

    // MARK: 导航策略

    private let base = URL(string: "http://127.0.0.1:8760/")!

    private func gate(armed: Bool = true) -> CloudLogic.NavGate {
        var g = CloudLogic.NavGate(base: base)
        if armed { g.arm() }
        return g
    }

    private func link(_ g: inout CloudLogic.NavGate, _ s: String, current: URL? = nil) -> CloudLogic.NavAction {
        g.decide(url: URL(string: s), mainFrame: true, linkActivated: true, current: current ?? base)
    }

    func testFirstLoadAllowedOnce() {
        var g = gate()
        XCTAssertEqual(g.decide(url: base, mainFrame: true, linkActivated: false, current: nil), .allow)
        // 第二次同样的加载（脚本跳转、重新载入）不放行
        XCTAssertEqual(g.decide(url: base, mainFrame: true, linkActivated: false, current: base), .drop)
        // 没 arm 过：不放行
        var h = gate(armed: false)
        XCTAssertEqual(h.decide(url: base, mainFrame: true, linkActivated: false, current: nil), .drop)
        // 别的地址的非点击加载：不放行
        var i = gate()
        XCTAssertEqual(i.decide(url: URL(string: "https://example.com/")!, mainFrame: true, linkActivated: false, current: nil), .drop)
        // about:blank 放行
        XCTAssertEqual(i.decide(url: URL(string: "about:blank")!, mainFrame: true, linkActivated: false, current: nil), .allow)
        // 子框架一律丢
        var j = gate()
        XCTAssertEqual(j.decide(url: base, mainFrame: false, linkActivated: false, current: nil), .drop)
        XCTAssertEqual(j.decide(url: nil, mainFrame: true, linkActivated: false, current: nil), .drop)
    }

    func testLinkClassification() {
        var g = gate(armed: false)
        XCTAssertEqual(link(&g, "http://127.0.0.1:8760/#sec"), .allow)                    // 页内跳转
        XCTAssertEqual(link(&g, "http://127.0.0.1:8760/other#sec"), .drop)                // 本机别的页：丢
        XCTAssertEqual(link(&g, "https://example.com/a"), .openExternally)
        XCTAssertEqual(link(&g, "http://example.com/a"), .openExternally)
        XCTAssertEqual(link(&g, "mailto:a@example.com"), .openExternally)
        XCTAssertEqual(link(&g, "http://localhost:8760/read/f/x"), .drop)
        XCTAssertEqual(link(&g, "http://127.0.0.1:9999/"), .drop)
        XCTAssertEqual(link(&g, "http://[::1]:8760/"), .drop)
        XCTAssertEqual(link(&g, "http://0.0.0.0/"), .drop)
        XCTAssertEqual(link(&g, "http://foo.localhost/"), .drop)
        XCTAssertEqual(link(&g, "http://2130706433/"), .drop)
        XCTAssertEqual(link(&g, "javascript:alert(1)"), .drop)
        XCTAssertEqual(link(&g, "file:///etc/passwd"), .drop)
        XCTAssertEqual(link(&g, "obsidian://open?vault=x"), .drop)
        XCTAssertEqual(link(&g, "spark-cloud-img:///a.png"), .drop)
        XCTAssertEqual(link(&g, "data:text/html,hi"), .drop)
        // 页内跳转的页面不是当前页：丢
        XCTAssertEqual(link(&g, "http://127.0.0.1:8760/#x", current: URL(string: "https://example.com/")!), .drop)
    }

    // MARK: 图片协议

    func testImageRequest() {
        let ok = CloudLogic.imageRequest(URL(string: "spark-cloud-img:///Spark/%E4%BF%A1%E6%81%AF/a/attachments/x%20y.PNG")!)
        XCTAssertEqual(ok, CloudLogic.ImageRequest(path: "Spark/信息/a/attachments/x y.PNG", mime: "image/png"))
        XCTAssertEqual(CloudLogic.imageRequest(URL(string: "spark-cloud-img:///a/b.jpg")!)?.mime, "image/jpeg")
        XCTAssertEqual(CloudLogic.imageRequest(URL(string: "spark-cloud-img:///a/b.jpeg")!)?.mime, "image/jpeg")
        XCTAssertEqual(CloudLogic.imageRequest(URL(string: "spark-cloud-img:///a/b.gif")!)?.mime, "image/gif")
        XCTAssertEqual(CloudLogic.imageRequest(URL(string: "spark-cloud-img:///a/b.webp")!)?.mime, "image/webp")
        for bad in ["spark-cloud-img:///a/b.svg", "spark-cloud-img:///a/b.md", "spark-cloud-img:///a/b", "spark-cloud-img:///",
                    "spark-cloud-img:///../a.png", "spark-cloud-img:///a/../b.png", "spark-cloud-img:///a/%2e%2e/b.png",
                    "spark-cloud-img:///a/.hidden/b.png", "spark-cloud-img:///a//b.png", "spark-cloud-img:///a%5Cb.png",
                    "spark-cloud-img://host/a.png", "spark-cloud-img:///a.png?x=1", "spark-cloud-img:///a.png#f",
                    "spark-cloud-img:///%2Fetc/a.png", "https:///a.png", "spark-cloud-img:a.png", "spark-cloud-img:///C:/a.png",
                    "spark-cloud-img:///a/%00.png"] {
            XCTAssertNil(CloudLogic.imageRequest(URL(string: bad)!), bad)
        }
    }

    // MARK: 渲染请求、原文网址

    func testRenderBodyLimit() {
        XCTAssertNotNil(CloudLogic.renderBody(markdown: "# 标题", path: "a/b.md"))
        let big = String(repeating: "x", count: CloudLogic.renderMaxBytes)
        XCTAssertNil(CloudLogic.renderBody(markdown: big, path: "a/b.md"))
        let json = try! JSONSerialization.jsonObject(with: CloudLogic.renderBody(markdown: "m", path: "p")!) as! [String: String]
        XCTAssertEqual(json, ["markdown": "m", "path": "p"])
    }

    func testSourceURL() {
        XCTAssertEqual(CloudLogic.sourceURL(markdown: "---\ntitle: x\nurl: https://example.com/a\n---\n# t")?.absoluteString, "https://example.com/a")
        XCTAssertEqual(CloudLogic.sourceURL(markdown: "---\nurl: \"https://example.com/a\"\n---\n")?.absoluteString, "https://example.com/a")
        XCTAssertNil(CloudLogic.sourceURL(markdown: "# t\nurl: https://example.com/a"))
        XCTAssertNil(CloudLogic.sourceURL(markdown: "---\ntitle: x\n---\nurl: https://example.com/a"))
        XCTAssertNil(CloudLogic.sourceURL(markdown: "---\nurl: http://127.0.0.1:8760/x\n---\n"))
        XCTAssertNil(CloudLogic.sourceURL(markdown: "---\nurl: javascript:alert(1)\n---\n"))
        XCTAssertNil(CloudLogic.sourceURL(markdown: "---\nurl:\n---\n"))
    }

    // MARK: 登录表单

    func testPasswordClearedWhateverTheOutcome() {
        var f = CloudLogic.AuthForm()
        f.email = "a@example.com"; f.password = "wrong-password"
        XCTAssertTrue(f.begin())
        XCTAssertTrue(f.busy)
        XCTAssertFalse(f.begin())                 // 进行中不能再点
        f.finish(error: "邮箱或密码不对")
        XCTAssertEqual(f.password, "")
        XCTAssertFalse(f.busy)
        XCTAssertEqual(f.error, "邮箱或密码不对")
        f.password = "right-password"
        XCTAssertTrue(f.begin())
        XCTAssertNil(f.error)
        f.finish(error: nil)
        XCTAssertEqual(f.password, "")
        // 取消（换了服务器等）也清
        f.password = "abc"; XCTAssertTrue(f.begin()); f.finish(error: nil)
        XCTAssertEqual(f.password, "")
    }

    func testRegisterNeedsInviteAndLongPassword() {
        var f = CloudLogic.AuthForm()
        f.switchMode(.register)
        f.email = "a@example.com"; f.password = "短短短"
        XCTAssertFalse(f.canSubmit)               // 没邀请码
        f.invite = "code"
        XCTAssertTrue(f.canSubmit)
        XCTAssertFalse(f.begin())                 // 太短：本地拦下，不进入进行中，错误显示出来
        XCTAssertEqual(f.error, CloudPassword.problem("短短短"))
        XCTAssertEqual(f.password, "")            // 本地拦下也清空密码
        XCTAssertFalse(f.busy)
        f.password = String(repeating: "密", count: 10)
        XCTAssertTrue(f.begin())
        f.finish(error: nil)
        // 切换方式：清密码和错误；进行中不能切
        f.password = "x"; f.error = "e"
        f.switchMode(.login)
        XCTAssertEqual(f.mode, .login); XCTAssertEqual(f.password, ""); XCTAssertNil(f.error)
        f.email = "a"; f.password = "p"; XCTAssertTrue(f.begin())
        f.switchMode(.register)
        XCTAssertEqual(f.mode, .login)
        // 登录不查长度
        var g = CloudLogic.AuthForm(); g.email = "a"; g.password = "p"
        XCTAssertTrue(g.begin())
    }

    @MainActor func testEmptyLatestText() {
        XCTAssertEqual(CloudLogic.emptyLatest(noFollows: true), "还没有关注的订阅。到「关注」里打开几个。")
        XCTAssertEqual(CloudLogic.emptyLatest(noFollows: false), "关注的订阅还没有新内容")
        XCTAssertTrue(CloudSession.keychainDeleteNotice.contains("钥匙串访问"))
        XCTAssertTrue(CloudSession.keychainWriteError.contains("钥匙串访问"))
        XCTAssertTrue(CloudLogic.keychainLockedHelp.contains("钥匙串访问"))
    }
}

/// 本机渲染接口生成的页面（tests/test_cloud_mac_ui.py 用 server.py 的测试客户端生成，路径经环境变量传进来）：
/// 页里的图片地址必须是 spark-cloud-img:///<公共库路径>，交给协议处理器的检查后路径同 CloudPath.imagePath 的结果。
/// 没设环境变量时跳过。
final class CloudRenderPageTests: XCTestCase {
    func testRenderedPageImagesGoThroughSchemeCheck() throws {
        guard let file = ProcessInfo.processInfo.environment["SPARK_CLOUD_RENDER_HTML"] else { throw XCTSkip("没有渲染好的页面") }
        let article = ProcessInfo.processInfo.environment["SPARK_CLOUD_RENDER_PATH"] ?? ""
        let html = try String(contentsOfFile: file, encoding: .utf8)
        let rx = try NSRegularExpression(pattern: "<img [^>]*src=\"([^\"]*)\"")
        let whole = NSRange(html.startIndex..., in: html)
        let srcs = rx.matches(in: html, range: whole).compactMap { Range($0.range(at: 1), in: html).map { String(html[$0]) } }
        XCTAssertEqual(srcs.count, 2, "\(srcs)")
        let rels = ["attachments/a%20b.png", "sub/c.jpg"]
        for src in srcs {
            XCTAssertTrue(src.hasPrefix("spark-cloud-img:///"), src)
            let req = try XCTUnwrap(CloudLogic.imageRequest(URL(string: src)!), src)
            XCTAssertTrue(req.path.hasPrefix((article as NSString).deletingLastPathComponent + "/"), req.path)
        }
        for (src, rel) in zip(srcs, rels) {
            XCTAssertEqual(CloudLogic.imageRequest(URL(string: src)!)?.path, CloudPath.imagePath(article: article, src: rel))
        }
        XCTAssertFalse(html.contains("<script>"), "文章里的 script 不该进页面")
        XCTAssertFalse(html.contains("src=\"https://"))    // 外链图不加载
    }
}
