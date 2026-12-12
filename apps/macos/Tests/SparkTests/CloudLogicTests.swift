import XCTest
@testable import Spark

final class CloudLogicTests: XCTestCase {
    // MARK: 播客小结文末的相对链接

    func testTrimEpisodeFooterKeepsOnlySourceLink() {
        let md = "正文\n\n---\n[整理稿](<../speech/X.md>) · [完整文字记录](<../transcripts/X.md>) · [原链接](https://example.com/ep3)\n"
        XCTAssertEqual(CloudLogic.trimEpisodeFooter(markdown: md), "正文\n\n---\n[原链接](https://example.com/ep3)\n")
    }

    func testTrimEpisodeFooterDropsRuleWithoutSourceLink() {
        let md = "正文\n\n---\n[整理稿](<../speech/X.md>) · [完整文字记录](<../transcripts/X.md>)\n"
        XCTAssertEqual(CloudLogic.trimEpisodeFooter(markdown: md), "正文\n\n")
    }

    func testTrimEpisodeFooterNeedsRuleBeforeLastLine() {
        // 文末没有分隔线：不当成页脚，原样返回
        for md in ["正文\n\n[整理稿](<../speech/X.md>) · [原链接](https://example.com)\n", "正文\n[整理稿](<../speech/X.md>)"] {
            XCTAssertEqual(CloudLogic.trimEpisodeFooter(markdown: md), md)
        }
    }

    func testTrimEpisodeFooterLeavesOtherTextAlone() {
        for md in ["正文\n\n---\n[原链接](https://example.com)\n", "正文里有 [别的](../a.md)\n\n结尾", "", "---\n[整理稿](<../speech/X.md>)"] {
            // 最后一条：只有分隔线和相对链接也会被去掉，其余原样
            if md.hasPrefix("---") { XCTAssertEqual(CloudLogic.trimEpisodeFooter(markdown: md), ""); continue }
            XCTAssertEqual(CloudLogic.trimEpisodeFooter(markdown: md), md)
        }
    }

    // MARK: Place.cloud

    func testPlaceCloudRoundTrip() {
        let p = Place.cloud(tab: "kind:papers")
        XCTAssertEqual(p.key, "cloud:kind:papers")
        XCTAssertEqual(Place(key: p.key), p)
        for tab in [CloudKinds.starred, CloudKinds.later, CloudKinds.square, CloudKinds.mine, CloudKinds.tab("other"), CloudKinds.tab("podcast")] {
            XCTAssertEqual(Place(key: Place.cloud(tab: tab).key), .cloud(tab: tab), tab)
        }
        XCTAssertTrue(p.isWideStage)
        XCTAssertTrue(p.isCloud)
        XCTAssertFalse(p.isDirectory)
        XCTAssertFalse(p.isClipList)
        XCTAssertEqual(p.query, "cloud:kind:papers")
        XCTAssertFalse(Place.vault.isCloud)
        // 别的键不受影响
        XCTAssertEqual(Place(key: "vault"), .vault)
        XCTAssertEqual(Place(key: "latest"), .latest)
        XCTAssertEqual(Place(key: "nonsense"), .latest)
    }

    func testLegacyCloudKeyRestoresToPapers() {
        XCTAssertEqual(Place(key: "cloud"), .cloud(tab: CloudKinds.defaultTab))
        XCTAssertEqual(Place(key: "cloud"), .cloud(tab: "kind:papers"))
        XCTAssertEqual(Place(key: "cloud:"), .cloud(tab: "kind:papers"))
    }

    func testStoredTabFallsBack() {
        func item(_ kind: String) -> CloudCatalogItem { CloudCatalogItem(id: kind, name: kind, kind: kind, description: "", following: false, removed: false) }
        // 种类栏没了：没有「其他」回论文，有「其他」去「其他」
        XCTAssertEqual(CloudKinds.shown("kind:gone", catalog: []), "kind:papers")
        XCTAssertEqual(CloudKinds.shown("kind:gone", catalog: [item("weird")]), "kind:other")
        XCTAssertEqual(CloudKinds.shown("latest", catalog: []), "kind:papers")
        XCTAssertEqual(CloudKinds.shown("mine", catalog: []), "mine")
        XCTAssertEqual(CloudLogic.tabBody("kind:gone", catalog: []), .kind("papers"))
        XCTAssertEqual(CloudLogic.tabBody("kind:other", catalog: [item("weird")]), .kind("other"))
    }

    func testTabTitles() {
        XCTAssertEqual(Place.cloud(tab: "kind:papers").key, "cloud:kind:papers")
        XCTAssertEqual(CloudLogic.tabTitle("kind:papers"), "论文")
        XCTAssertEqual(CloudLogic.tabTitle("kind:other"), "其他")
        XCTAssertEqual(CloudLogic.tabTitle(CloudKinds.square), "广场")
        XCTAssertEqual(CloudLogic.tabTitle(CloudKinds.mine), "我的")
        XCTAssertEqual(CloudLogic.tabTitle("whatever"), "论文")
        XCTAssertEqual(CloudLogic.paletteTitle(CloudLogic.Row(title: "论文", tab: "kind:papers", symbol: "")), "云端 · 论文")
    }

    func testSidebarRows() {
        // 没填地址：只有一行「连接 Spark Cloud…」
        let none = CloudLogic.sidebarRows(hasEndpoint: false, catalog: [])
        XCTAssertEqual(none.map(\.title), ["连接 Spark Cloud…"])
        // 填了地址：各栏，顺序同 CloudKinds.tabs；没有「其他」
        let rows = CloudLogic.sidebarRows(hasEndpoint: true, catalog: [])
        XCTAssertEqual(rows.map(\.title), ["星标", "稍后再读", "广场", "论文", "会议", "播客", "信息", "报告", "我的"])
        XCTAssertEqual(rows.map(\.tab), CloudKinds.tabs([]).map(\.value))
        // 目录里有认不得的种类：「其他」在「我的」前面
        let weird = CloudCatalogItem(id: "x", name: "x", kind: "weird", description: "", following: false, removed: false)
        XCTAssertEqual(CloudLogic.sidebarRows(hasEndpoint: true, catalog: [weird]).map(\.title).suffix(2), ["其他", "我的"])
    }

    func testStageAndBodies() {
        XCTAssertEqual(CloudLogic.stage(hasEndpoint: false, loggedIn: false), .gate)
        XCTAssertEqual(CloudLogic.stage(hasEndpoint: true, loggedIn: false), .gate)    // 登录过期：点哪一栏都是登录卡片
        XCTAssertEqual(CloudLogic.stage(hasEndpoint: true, loggedIn: true), .content)
        XCTAssertEqual(CloudLogic.tabBody(CloudKinds.starred, catalog: []), .soon("星标还在做"))
        XCTAssertEqual(CloudLogic.tabBody(CloudKinds.later, catalog: []), .soon("稍后再读还在做"))
        XCTAssertEqual(CloudLogic.tabBody(CloudKinds.square, catalog: []), .square)
        XCTAssertEqual(CloudLogic.tabBody(CloudKinds.square, catalog: [], squareSupported: true), .square)
        XCTAssertEqual(CloudLogic.tabBody(CloudKinds.square, catalog: [], squareSupported: false), .soon("广场还在做"))
        XCTAssertEqual(CloudLogic.tabBody(CloudKinds.mine, catalog: []), .mine)
        XCTAssertEqual(CloudLogic.tabBody("kind:podcast", catalog: []), .kind("podcast"))
    }

    func testPrivateTreeOrder() {
        let tree = CloudLogic.TreeNode.build(["b.md", "z/y.md", "a.md", "z/a/c.md", "m/n.md", "A.md"])
        XCTAssertEqual(tree.map(\.name), ["m", "z", "A.md", "a.md", "b.md"])       // 文件夹在前，各按名字排
        XCTAssertEqual(tree[1].children?.map(\.name), ["a", "y.md"])
        XCTAssertEqual(tree[1].children?[0].children?.first?.path, "z/a/c.md")
        XCTAssertNil(tree[2].children)
        XCTAssertTrue(CloudLogic.TreeNode.isFile("z/a/c.md", in: tree))
        XCTAssertFalse(CloudLogic.TreeNode.isFile("z", in: tree))
        XCTAssertFalse(CloudLogic.TreeNode.isFile("nope.md", in: tree))
    }

    func testPodcastFilePathsKeepPrimaryAndIgnoreInvalidEntries() throws {
        let data = Data(#"""
        {"items":[
          {"kind":"episode","title":"完整","path":"notes/a.md","episode_files":{"transcript":"transcripts/a.md","note":"notes/a.md","speech":"speech/a.md"}},
          {"kind":"episode","title":"旧版","path":"notes/b.md"},
          {"kind":"episode","title":"缺稿","path":"notes/c.md","episode_files":{"note":"notes/c.md","speech":"../x.md","transcript":"notes/c.md"}}
        ]}
        """#.utf8)
        let items = try CloudParse.latest(data).items
        XCTAssertEqual(items.first?.path, "notes/a.md")
        XCTAssertEqual(items.first?.episodeFiles.map(\.role), [.note, .speech, .transcript])
        XCTAssertEqual(items.first?.episodeFiles.map(\.path), ["notes/a.md", "speech/a.md", "transcripts/a.md"])
        XCTAssertEqual(items[1].episodeFiles, [])
        XCTAssertEqual(items[2].episodeFiles, [])
    }

    func testPrivateTreeParsing() {
        let body = Data(#"{"files":[{"path":"a/b.md"},{"path":"../x.md"},{"path":"/abs.md"},{"nope":1},{"path":"c.PNG"}]}"#.utf8)
        XCTAssertEqual(CloudLogic.TreeNode.paths(body), ["a/b.md", "c.PNG"])
        XCTAssertEqual(CloudLogic.TreeNode.paths(Data("[]".utf8)), [])
        XCTAssertEqual(CloudLogic.TreeNode.paths(Data("junk".utf8)), [])
        XCTAssertEqual(CloudLogic.TreeNode.build([]), [])
    }

    func testFileKindByExtension() {
        typealias K = CloudLogic.FileKind
        for f in ["a.md", "a/b.MD", "x.Md", "笔记.md"] { XCTAssertEqual(K.of(f), .markdown, f) }
        for f in ["a.png", "a.PNG", "b.jpg", "b.JPEG", "c.gif", "d.WebP"] { XCTAssertEqual(K.of(f), .image, f) }
        for f in ["a.pdf", "a/b.PDF"] { XCTAssertEqual(K.of(f), .pdf, f) }
        for f in ["a", "a.txt", "a.md.bak", "md", ".md", "a.markdown", "a/b.docx"] where f != ".md" { XCTAssertEqual(K.of(f), .other, f) }
        XCTAssertEqual(K.markdown.symbol, "doc.text")
        XCTAssertEqual(K.image.symbol, "photo")
        XCTAssertEqual(K.pdf.symbol, "doc.richtext")
        XCTAssertEqual(K.other.symbol, "doc")
        // 只有 markdown 走读取和渲染
        XCTAssertEqual([K.markdown, .image, .pdf, .other].filter { $0 == .markdown }.count, 1)
    }

    func testOnlyMarkdownIsRendered() {
        for f in ["a.md", "a/b.MD", "x.Md"] { XCTAssertEqual(CloudLogic.mineOpen(f), .render, f) }
        XCTAssertEqual(CloudLogic.mineOpen("图/a.PNG"), .unsupported(name: "a.PNG"))
        XCTAssertEqual(CloudLogic.mineOpen("x.pdf"), .unsupported(name: "x.pdf"))
        XCTAssertEqual(CloudLogic.mineOpen("noext"), .unsupported(name: "noext"))
        XCTAssertEqual(CloudLogic.unsupportedFileText, "这类文件还不能在这里打开")
    }

    func testFixtureHidesEntryAndRestoreFallsBack() {
        let c = Place.cloud(tab: "kind:papers")
        XCTAssertFalse(CloudLogic.entryVisible(fixtureOn: true))
        XCTAssertTrue(CloudLogic.entryVisible(fixtureOn: false))
        XCTAssertEqual(CloudLogic.restore(c, fixtureOn: true), .latest)
        XCTAssertEqual(CloudLogic.restore(c, fixtureOn: false), c)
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
        XCTAssertEqual(CloudLogic.emptyLatest(noFollows: true), "还没有关注的订阅。到「订阅目录」里打开几个。")
        XCTAssertEqual(CloudLogic.emptyLatest(noFollows: false), "这里还没有内容")
        XCTAssertTrue(CloudSession.keychainDeleteNotice.contains("钥匙串访问"))
        XCTAssertTrue(CloudSession.tokenOnlyInMemoryNotice.contains("钥匙串访问"))
        XCTAssertTrue(CloudLogic.keychainLockedHelp.contains("钥匙串访问"))
    }

    func testKindFillStopsAndWaits() {
        XCTAssertEqual(CloudLogic.kindFill(catalogLoaded: false, failed: false, autoPages: 0), .wait)
        XCTAssertEqual(CloudLogic.kindFill(catalogLoaded: false, catalogFailed: true, failed: false, autoPages: 0), .catalogRetry)
        XCTAssertEqual(CloudLogic.kindFill(catalogLoaded: true, failed: true, autoPages: 0), .retry)
        XCTAssertEqual(CloudLogic.kindFill(catalogLoaded: true, failed: false, autoPages: 0), .fetch)
        XCTAssertEqual(CloudLogic.kindFill(catalogLoaded: true, failed: false, autoPages: CloudLogic.autoPageLimit - 1), .fetch)
        XCTAssertEqual(CloudLogic.kindFill(catalogLoaded: true, failed: false, autoPages: CloudLogic.autoPageLimit), .stop)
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

/// Spark Cloud v0.3：昵称、推荐、广场（共用的 CloudCore、CloudClient）
final class CloudV03Tests: XCTestCase {

    func testNicknameFromAccountObject() throws {
        XCTAssertEqual(CloudNickname.of(account: ["email": "a@b.c"]), .unsupported)       // 没有这个键：服务器还没有昵称
        XCTAssertEqual(CloudNickname.of(account: ["nickname": NSNull()]), .unset)
        XCTAssertEqual(CloudNickname.of(account: ["nickname": ""]), .unset)
        XCTAssertEqual(CloudNickname.of(account: ["nickname": "张三"]), .named("张三"))
        let body = Data(#"{"token":"t","expires_at":1,"account":{"id":"x","email":"a@b.c","role":"editor","nickname":null}}"#.utf8)
        XCTAssertEqual(try CloudParse.auth(body).nickname, .unset)
        let old = Data(#"{"token":"t","expires_at":1,"account":{"email":"a@b.c"}}"#.utf8)
        XCTAssertEqual(try CloudParse.auth(old).nickname, .unsupported)
        XCTAssertEqual(try CloudParse.accountNickname(Data(#"{"account":{"nickname":"李四"}}"#.utf8)), .named("李四"))
        XCTAssertEqual(try CloudParse.nickname(Data(#"{"nickname":"王五"}"#.utf8)), "王五")
        XCTAssertNil(CloudLogic.nicknameMenuTitle(.unknown))
        XCTAssertNil(CloudLogic.nicknameMenuTitle(.unsupported))
        XCTAssertEqual(CloudLogic.nicknameMenuTitle(.unset), "设置昵称…")
        XCTAssertEqual(CloudLogic.nicknameMenuTitle(.named("张三")), "修改昵称（张三）…")
    }

    func testNicknameAndNoteLimits() {
        XCTAssertNotNil(CloudLimits.nicknameProblem("张"))
        XCTAssertNil(CloudLimits.nicknameProblem(" 张三 "))
        XCTAssertNil(CloudLimits.nicknameProblem(String(repeating: "字", count: 20)))
        XCTAssertNotNil(CloudLimits.nicknameProblem(String(repeating: "字", count: 21)))
        XCTAssertNotNil(CloudLimits.nicknameProblem("张\n三"))
        // NFC 后数码点：e + 组合尖音符算 1 个
        XCTAssertNil(CloudLimits.nicknameProblem("e\u{301}x"))
        XCTAssertNil(CloudLimits.noteProblem(""))
        XCTAssertNil(CloudLimits.noteProblem(String(repeating: "a", count: 140)))
        XCTAssertNotNil(CloudLimits.noteProblem(String(repeating: "a", count: 141)))
        XCTAssertNotNil(CloudLimits.noteProblem("一行\n两行"))
        // 粘贴来的一段带结尾换行：服务端 strip() 会去掉，本地也不拦；发出去的是去掉以后的
        XCTAssertNil(CloudLimits.noteProblem("好文\n"))
        XCTAssertEqual(CloudLimits.trimmedNote(" 好文\r\n"), "好文")
        XCTAssertNotNil(CloudLimits.nicknameProblem("张三\n"))       // 昵称：服务端先拒换行
    }

    func testSquareParseAndLines() throws {
        let body = Data(#"""
        {"items":[
          {"path":"Spark/广场/2026-12/a.md","kind":"clip","title":"A","source":"https://www.example.org/x","date":"2026-12-07","sub_name":"",
           "rec_count":3,"recommenders":[{"nickname":"张三","note":"好文","at":1765000000},{"nickname":"李四","note":"","at":1764000000}],"last_at":1765000000},
          {"path":"Spark/播客/x.md","kind":"weird","title":"B","source":"","date":"","sub_name":"某播客","rec_count":1,
           "recommenders":[{"nickname":"王五","note":"","at":1}],"last_at":1}
        ],"next_cursor":"abc"}
        """#.utf8)
        let page = try CloudParse.square(body)
        XCTAssertEqual(page.nextCursor, "abc")
        XCTAssertEqual(page.items.count, 2)
        let a = page.items[0], b = page.items[1]
        XCTAssertEqual(a.origin, "example.org")
        XCTAssertEqual(a.metaLine, "example.org · 12月7日")
        XCTAssertEqual(a.recLine, "3 人推荐 · 张三：好文")
        XCTAssertEqual(b.origin, "某播客")
        XCTAssertEqual(b.metaLine, "某播客")
        XCTAssertEqual(b.recLine, "1 人推荐 · 王五")
        XCTAssertEqual(b.kind, "weird")                     // 不认得的种类照样留着
        XCTAssertEqual(a.asLatest.path, a.path)
        XCTAssertEqual(a.asLatest.recCount, 3)
        XCTAssertNil(try CloudParse.square(Data(#"{"items":[],"next_cursor":null}"#.utf8)).nextCursor)
        XCTAssertThrowsError(try CloudParse.square(Data(#"{"items":[{"title":"no path"}]}"#.utf8)))
        // 翻页时按 path 去重，留先出现的
        let d = CloudStore.dedupe(page.items + [page.items[0]])
        XCTAssertEqual(d.map(\.path), page.items.map(\.path))
    }

    func testRecommendationsAndCounts() throws {
        let r = try CloudParse.recommendations(Data(#"{"path":"p","count":2,"items":[{"nickname":"我","note":"n","at":5,"mine":true},{"nickname":"他","note":"","at":4,"mine":false}]}"#.utf8))
        XCTAssertEqual(r.count, 2)
        XCTAssertEqual(r.items.first?.mine, true)
        XCTAssertEqual(r.items.first?.note, "n")
        XCTAssertEqual(try CloudParse.recommendCount(Data(#"{"path":"p","recommended":true,"created":true,"note":"","count":7}"#.utf8)), 7)
        XCTAssertThrowsError(try CloudParse.recommendCount(Data(#"{"path":"p"}"#.utf8)))
        let latest = try CloudParse.latest(Data(#"{"items":[{"path":"a.md","title":"A","rec_count":4},{"path":"b.md","title":"B"}],"next_before":null}"#.utf8))
        XCTAssertEqual(latest.items.map(\.recCount), [4, 0])
    }

    func testV03RequestsAndErrorTexts() throws {
        guard case .success(let ep) = CloudAddress.normalize("cloud.example.com") else { return XCTFail() }
        let sq = try CloudRequest.square(ep, token: "t", cursor: "a+b")
        XCTAssertEqual(sq.method, "GET")
        XCTAssertTrue(sq.url.absoluteString.hasSuffix("/api/v1/square?cursor=a%2Bb"), sq.url.absoluteString)
        XCTAssertTrue(try CloudRequest.square(ep, token: "t", cursor: nil).url.absoluteString.hasSuffix("/api/v1/square"))
        let post = try CloudRequest.recommend(ep, path: "Spark/x.md", note: "好", token: "t")
        XCTAssertEqual(post.method, "POST")
        let json = try XCTUnwrap(JSONSerialization.jsonObject(with: post.body ?? Data()) as? [String: String])
        XCTAssertEqual(json, ["path": "Spark/x.md", "note": "好"])
        let del = try CloudRequest.unrecommend(ep, path: "Spark/x.md", token: "t")
        XCTAssertEqual(del.method, "DELETE")
        XCTAssertNil(del.body)
        XCTAssertTrue(del.url.absoluteString.contains("/api/v1/recommend?path="))
        let nick = try CloudRequest.setNickname(ep, nickname: "张三", token: "t")
        XCTAssertEqual(nick.method, "PUT")
        XCTAssertTrue(nick.url.absoluteString.hasSuffix("/api/v1/account/nickname"))
        for code in ["bad_nickname", "nickname_taken", "nickname_required", "bad_note", "recommend_hidden", "too_many_recommendations"] {
            let t = CloudText.message(status: 400, code: code, message: "", retryAfter: nil)
            XCTAssertFalse(t.contains(code), code)
            XCTAssertFalse(t.hasPrefix("服务器没接受"), code)
        }
    }
}
