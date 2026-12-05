import XCTest
@testable import Spark

final class ArticleLoginTests: XCTestCase {
    private func cookie(_ domain: String, name: String = "sid", value: String = "v", path: String = "/",
                        secure: Bool = false, expires: Date? = nil) -> HTTPCookie {
        var props: [HTTPCookiePropertyKey: Any] = [.domain: domain, .path: path, .name: name, .value: value]
        if secure { props[.secure] = "TRUE" }
        if let expires { props[.expires] = expires }
        return HTTPCookie(properties: props)!
    }

    func testDomainMatching() {
        XCTAssertTrue(ArticleLogin.domainMatches(host: "garymarcus.substack.com", cookieDomain: ".substack.com"))
        XCTAssertTrue(ArticleLogin.domainMatches(host: "garymarcus.substack.com", cookieDomain: "garymarcus.substack.com"))
        XCTAssertTrue(ArticleLogin.domainMatches(host: "substack.com", cookieDomain: ".substack.com"))
        XCTAssertTrue(ArticleLogin.domainMatches(host: "GaryMarcus.Substack.com", cookieDomain: ".SUBSTACK.com"))
        XCTAssertFalse(ArticleLogin.domainMatches(host: "evil-substack.com", cookieDomain: ".substack.com"))
        XCTAssertFalse(ArticleLogin.domainMatches(host: "substack.com.evil.com", cookieDomain: ".substack.com"))
        XCTAssertFalse(ArticleLogin.domainMatches(host: "other.substack.com", cookieDomain: "garymarcus.substack.com"))
        XCTAssertFalse(ArticleLogin.domainMatches(host: "garymarcus.substack.com", cookieDomain: "substack.com"), "不带点的只管同一个主机")
        XCTAssertFalse(ArticleLogin.domainMatches(host: "", cookieDomain: ".substack.com"))
    }

    func testCookiesPickedForUrl() {
        let url = URL(string: "https://garymarcus.substack.com/p/breaking")!
        let all = [cookie(".substack.com", name: "a"), cookie("garymarcus.substack.com", name: "b"),
                   cookie("evil-substack.com", name: "c"), cookie(".example.com", name: "d"),
                   cookie(".substack.com", name: "old", expires: Date(timeIntervalSinceNow: -60)),
                   cookie(".substack.com", name: "sec", secure: true),
                   cookie(".substack.com", name: "other-path", path: "/api")]
        XCTAssertEqual(Set(ArticleLogin.cookies(all, for: url).map(\.name)), ["a", "b", "sec"])
        let http = URL(string: "http://garymarcus.substack.com/p/breaking")!
        XCTAssertFalse(ArticleLogin.cookies(all, for: http).contains { $0.name == "sec" }, "Secure 的 Cookie 不给 http")
    }

    func testHeadersEmptyWithoutMatchingCookies() {
        let url = URL(string: "https://garymarcus.substack.com/p/x")!
        XCTAssertTrue(ArticleLogin.headers(for: url, cookies: []).isEmpty)
        XCTAssertTrue(ArticleLogin.headers(for: url, cookies: [cookie("evil-substack.com")]).isEmpty)
        let h = ArticleLogin.headers(for: url, cookies: [cookie(".substack.com", name: "sid", value: "abc")])
        XCTAssertEqual(h["Cookie"], "sid=abc")
    }

    func testOffersLoginDecision() {
        XCTAssertTrue(ArticleLogin.offersLogin(afterError: "只抓到订阅源里的节选，没抓到全文"))
        XCTAssertTrue(ArticleLogin.offersLogin(afterError: "新抓的正文比原来短很多（新 300 字 / 原 2500 字），没覆盖"))
        XCTAssertTrue(ArticleLogin.offersLogin(afterError: "没抓到正文（可能需要登录、付费，或者正文是视频）"))
        XCTAssertTrue(ArticleLogin.offersLogin(afterError: "只抓到订阅源里的节选，没抓到全文（Medium 会员文章的预告）"))
        XCTAssertFalse(ArticleLogin.offersLogin(afterError: "连不上 Spark 服务"))
        XCTAssertFalse(ArticleLogin.offersLogin(afterError: "这篇的「## 正文」或文末「阅读原文」那一行找不到，没覆盖"))
        XCTAssertFalse(ArticleLogin.offersLogin(afterError: "这个链接是一份 PDF，不是网页文章"))
    }

    func testPayloadCarriesOptionalFieldsOnlyWhenSet() {
        var a = Clipper.Article(url: "https://e.com/a", title: "T", source: "s", published: "2026-11-24",
                                markdown: "![](attachments/0123456789abcdef.jpg)", images: ["attachments/0123456789abcdef.jpg": "https://e.com/i.jpg"])
        var p = ArticleLogin.payload(a)
        XCTAssertEqual(p["url"] as? String, "https://e.com/a")
        XCTAssertEqual((p["images"] as? [String: String])?["attachments/0123456789abcdef.jpg"], "https://e.com/i.jpg")
        XCTAssertNil(p["titleGuessed"]); XCTAssertNil(p["imagesOnly"]); XCTAssertNil(p["publishedAt"])
        a.titleGuessed = true; a.publishedAt = "2026-11-24T10:00:00Z"
        p = ArticleLogin.payload(a)
        XCTAssertEqual(p["titleGuessed"] as? Bool, true)
        XCTAssertEqual(p["publishedAt"] as? String, "2026-11-24T10:00:00Z")
    }

    func testRedirectGuardDropsCookieOnOtherHost() {
        let guardian = Clipper.SameHostRedirect(host: "a.substack.com", headerNames: ["Cookie"])
        let session = URLSession(configuration: .ephemeral)
        let task = session.dataTask(with: URL(string: "https://a.substack.com/")!)
        let resp = HTTPURLResponse(url: URL(string: "https://a.substack.com/")!, statusCode: 302, httpVersion: nil, headerFields: nil)!
        func run(_ to: String) -> URLRequest? {
            var req = URLRequest(url: URL(string: to)!)
            req.setValue("sid=abc", forHTTPHeaderField: "Cookie")
            req.setValue("x", forHTTPHeaderField: "Accept-Language")
            var out: URLRequest?
            guardian.urlSession(session, task: task, willPerformHTTPRedirection: resp, newRequest: req) { out = $0 }
            return out
        }
        XCTAssertEqual(run("https://a.substack.com/next")?.value(forHTTPHeaderField: "Cookie"), "sid=abc")
        XCTAssertNil(run("https://evil.example.com/")?.value(forHTTPHeaderField: "Cookie"))
        XCTAssertNil(run("http://a.substack.com/next")?.value(forHTTPHeaderField: "Cookie"), "同主机 https 降到 http 也不带")
        XCTAssertEqual(run("http://a.substack.com/next")?.value(forHTTPHeaderField: "Accept-Language"), "x")
        XCTAssertEqual(run("https://evil.example.com/")?.value(forHTTPHeaderField: "Accept-Language"), "x")
    }

    func testSecureCookieUsedForHttpArticleAfterUpgrade() {
        let http = URL(string: "http://garymarcus.substack.com/p/x")!
        let all = [cookie(".substack.com", name: "sec", value: "abc", secure: true)]
        XCTAssertTrue(ArticleLogin.headers(for: http, cookies: all).isEmpty, "按 http 挑会滤掉 Secure 的 Cookie")
        XCTAssertEqual(ArticleLogin.headers(for: ClipLink.secure(http), cookies: all)["Cookie"], "sec=abc")
    }

    func testPastedLoginLink() {
        XCTAssertEqual(ArticleLogin.pastedURL("  https://substack.com/account/login?token=abc \n")?.host, "substack.com")
        XCTAssertNotNil(ArticleLogin.pastedURL("http://example.com/x"))
        XCTAssertNil(ArticleLogin.pastedURL("javascript:alert(1)"))
        XCTAssertNil(ArticleLogin.pastedURL("file:///etc/passwd"))
        XCTAssertNil(ArticleLogin.pastedURL("https://"))
        XCTAssertNil(ArticleLogin.pastedURL("substack.com/login"))
        XCTAssertNil(ArticleLogin.pastedURL(""))
    }
}
