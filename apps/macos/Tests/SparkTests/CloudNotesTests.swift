import XCTest
@testable import Spark

/// 公共文章上的批注和「N 人划过」的接口：请求的路径和请求体、返回体解析、错误码文字、分页游标（v0.7 批 7a 的服务端）。
/// 不联网。返回体的形状取自 cloud/accounts/public_notes.py 的 view、mine_page、_mine_dict
final class CloudNotesTests: XCTestCase {
    private let ep = CloudEndpoint(host: "cloud.example.com", port: nil)
    private let id = String(repeating: "ab", count: 16)
    private func json(_ s: String) -> Data { Data(s.utf8) }
    private func body(_ s: CloudRequestSpec) throws -> [String: Any] {
        try XCTUnwrap(JSONSerialization.jsonObject(with: s.body ?? Data()) as? [String: Any])
    }

    // MARK: 请求

    func testViewRequest() throws {
        let s = try CloudRequest.publicNotes(ep, path: "Spark/信息/订阅一/文章一.md", token: "t")
        XCTAssertEqual(s.method, "GET")
        XCTAssertTrue(s.url.absoluteString.hasSuffix("/api/v1/public-notes?path=Spark%2F%E4%BF%A1%E6%81%AF%2F%E8%AE%A2%E9%98%85%E4%B8%80%2F%E6%96%87%E7%AB%A0%E4%B8%80.md"))
        XCTAssertEqual(s.headers["Authorization"], "Bearer t")
        XCTAssertNil(s.body)
        for bad in ["", "a.txt", "Spark/../a.md", "/Spark/a.md", "Spark/.a.md", "Spark/a.png"] {
            XCTAssertThrowsError(try CloudRequest.publicNotes(ep, path: bad, token: "t"), bad)
        }
        XCTAssertNoThrow(try CloudRequest.publicNotes(ep, path: "Spark/信息/A.MD", token: "t"))     // 扩展名不分大小写（服务端 .lower()）
    }

    func testCreateRequests() throws {
        let path = "Spark/信息/a.md"
        let h = try CloudRequest.publicNoteCreate(ep, path: path, kind: .highlight, quote: "选中的字", before: "前文", text: nil, token: "t")
        XCTAssertEqual(h.method, "POST")
        XCTAssertTrue(h.url.absoluteString.hasSuffix("/api/v1/public-notes"))
        XCTAssertEqual(try body(h) as? [String: String], ["path": path, "kind": "highlight", "quote": "选中的字", "before": "前文"])
        let n = try CloudRequest.publicNoteCreate(ep, path: path, kind: .note, quote: "选中的字", before: nil, text: "一句话", token: "t")
        XCTAssertEqual(try body(n) as? [String: String], ["path": path, "kind": "note", "quote": "选中的字", "text": "一句话"])
        let r = try CloudRequest.publicNoteCreate(ep, path: path, kind: .reflection, quote: nil, before: nil, text: "读后感", token: "t")
        XCTAssertEqual(try body(r) as? [String: String], ["path": path, "kind": "reflection", "text": "读后感"])
        // 种类和参数对不上、空的、超限的：不发
        XCTAssertThrowsError(try CloudRequest.publicNoteCreate(ep, path: path, kind: .highlight, quote: nil, before: nil, text: nil, token: "t"))
        XCTAssertThrowsError(try CloudRequest.publicNoteCreate(ep, path: path, kind: .highlight, quote: "字字", before: nil, text: "不该有", token: "t"))
        XCTAssertThrowsError(try CloudRequest.publicNoteCreate(ep, path: path, kind: .note, quote: "字字", before: nil, text: " \n", token: "t"))
        XCTAssertThrowsError(try CloudRequest.publicNoteCreate(ep, path: path, kind: .note, quote: "字字", before: nil, text: nil, token: "t"))
        XCTAssertThrowsError(try CloudRequest.publicNoteCreate(ep, path: path, kind: .reflection, quote: "字字", before: nil, text: "x", token: "t"))
        XCTAssertThrowsError(try CloudRequest.publicNoteCreate(ep, path: path, kind: .note, quote: String(repeating: "字", count: 501), before: nil, text: "x", token: "t"))
        XCTAssertNoThrow(try CloudRequest.publicNoteCreate(ep, path: path, kind: .note, quote: String(repeating: "字", count: 500), before: nil, text: String(repeating: "字", count: 2000), token: "t"))
        XCTAssertThrowsError(try CloudRequest.publicNoteCreate(ep, path: path, kind: .note, quote: "字字", before: nil, text: String(repeating: "字", count: 2001), token: "t"))
        XCTAssertNoThrow(try CloudRequest.publicNoteCreate(ep, path: path, kind: .reflection, quote: nil, before: nil, text: String(repeating: "字", count: 10000), token: "t"))
        XCTAssertThrowsError(try CloudRequest.publicNoteCreate(ep, path: path, kind: .reflection, quote: nil, before: nil, text: String(repeating: "字", count: 10001), token: "t"))
        XCTAssertThrowsError(try CloudRequest.publicNoteCreate(ep, path: "a.txt", kind: .highlight, quote: "字字", before: nil, text: nil, token: "t"))
    }

    func testUpdateAndDeleteRequests() throws {
        let u = try CloudRequest.publicNoteUpdate(ep, id: id, text: "改过", visibility: "public", token: "t")
        XCTAssertEqual(u.method, "PUT")
        XCTAssertTrue(u.url.absoluteString.hasSuffix("/api/v1/public-notes/" + id))
        XCTAssertEqual(try body(u) as? [String: String], ["text": "改过", "visibility": "public"])
        let v = try CloudRequest.publicNoteUpdate(ep, id: id, text: nil, visibility: "private", token: "t")
        XCTAssertEqual(try body(v) as? [String: String], ["visibility": "private"])
        XCTAssertThrowsError(try CloudRequest.publicNoteUpdate(ep, id: id, text: nil, visibility: nil, token: "t"))          // 什么都不改
        XCTAssertThrowsError(try CloudRequest.publicNoteUpdate(ep, id: id, text: nil, visibility: "friends", token: "t"))
        for bad in ["", "..", "../x", id.uppercased(), id + "0", String(id.dropLast()), "a/b"] {
            XCTAssertThrowsError(try CloudRequest.publicNoteUpdate(ep, id: bad, text: "x", visibility: nil, token: "t"), bad)
            XCTAssertThrowsError(try CloudRequest.publicNoteDelete(ep, id: bad, token: "t"), bad)
        }
        let d = try CloudRequest.publicNoteDelete(ep, id: id, token: "t")
        XCTAssertEqual(d.method, "DELETE")
        XCTAssertTrue(d.url.absoluteString.hasSuffix("/api/v1/public-notes/" + id))
        XCTAssertNil(d.body)
    }

    func testMineAndSocialRequests() throws {
        let first = try CloudRequest.publicNotesMine(ep, before: nil, token: "t")
        XCTAssertEqual(first.method, "GET")
        XCTAssertTrue(first.url.absoluteString.hasSuffix("/api/v1/public-notes/mine"))
        let next = try CloudRequest.publicNotesMine(ep, before: "1700000000:\(id)", token: "t")
        XCTAssertTrue(next.url.absoluteString.hasSuffix("/api/v1/public-notes/mine?before=1700000000%3A" + id))   // 冒号编码
        XCTAssertEqual(try CloudRequest.socialGet(ep, token: "t").method, "GET")
        XCTAssertTrue(try CloudRequest.socialGet(ep, token: "t").url.absoluteString.hasSuffix("/api/v1/account/social"))
        let s = try CloudRequest.socialSet(ep, countHighlights: false, token: "t")
        XCTAssertEqual(s.method, "PUT")
        XCTAssertEqual(try body(s) as? [String: Bool], ["count_highlights": false])
        // 令牌只在请求头，不在网址、请求体
        for spec in [first, next, s] {
            XCTAssertFalse(spec.url.absoluteString.contains("t="))
            XCTAssertFalse(String(decoding: spec.body ?? Data(), as: UTF8.self).contains("Bearer"))
        }
    }

    func testNoHighlightsUploadEndpointInThisLayer() {
        // PUT /public-notes/highlights 是批 8 的个人版上行，这一层不做
        let sources = ["CloudCore", "CloudClient"].compactMap { name -> String? in
            var dir = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
            for _ in 0..<8 {
                let f = dir.appendingPathComponent("apps/mobile-ios/Shared/\(name).swift")
                if let s = try? String(contentsOf: f, encoding: .utf8) { return s }
                dir = dir.deletingLastPathComponent()
            }
            return nil
        }
        XCTAssertEqual(sources.count, 2)
        for s in sources { XCTAssertFalse(s.contains(#"path: "/public-notes/highlights""#)) }
    }

    // MARK: 返回体

    func testParseView() throws {
        let v = try CloudParse.notesView(json("""
        {"sha": "9f", "skeleton": {"length": 120, "sha": "ab12"},
         "people": [{"start": 4, "end": 13, "people": 3, "text": "第一段，含链接"}],
         "mine": [{"id": "\(id)", "kind": "note", "quote": "选中", "start": 4, "end": 6, "text": "我的批注", "visibility": "private", "stale": false, "updated_at": 1700000100},
                  {"id": "\(id)", "kind": "highlight", "quote": "旧的话", "start": null, "end": null, "text": "", "visibility": "private", "stale": true, "updated_at": 1700000050},
                  {"id": "\(id)", "kind": "reflection", "quote": null, "start": null, "end": null, "text": "读后感", "visibility": "public", "stale": false, "updated_at": 1700000001}],
         "others": [{"id": "\(id)", "nickname": "阿乙", "kind": "note", "quote": "某段", "start": 8, "end": 10, "text": "他的批注", "published_at": 1700000200},
                    {"id": "\(id)", "nickname": "阿丙", "kind": "reflection", "quote": "", "start": null, "end": null, "text": "他的读后感", "published_at": 1700000100}]}
        """))
        XCTAssertEqual(v.sha, "9f")
        XCTAssertEqual(v.skeleton, CloudNoteSkeletonInfo(length: 120, sha: "ab12"))
        XCTAssertEqual(v.people, [CloudPeopleRange(start: 4, end: 13, people: 3, text: "第一段，含链接")])
        XCTAssertEqual(v.mine.count, 3)
        XCTAssertEqual(v.mine[0].start, 4)
        XCTAssertFalse(v.mine[0].isPublic)
        XCTAssertTrue(v.mine[1].stale)
        XCTAssertNil(v.mine[1].start)
        XCTAssertEqual(v.mine[2].quote, "")           // null → ""
        XCTAssertNil(v.mine[2].end)
        XCTAssertTrue(v.mine[2].isPublic)
        XCTAssertEqual(v.others.map(\.nickname), ["阿乙", "阿丙"])
        XCTAssertNil(v.others[1].start)
        XCTAssertEqual(v.others[0].publishedAt, 1700000200)
    }

    func testParseViewMissingFields() {
        XCTAssertThrowsError(try CloudParse.notesView(json("[]")))
        XCTAssertThrowsError(try CloudParse.notesView(json(#"{"sha": "x"}"#)))
        XCTAssertThrowsError(try CloudParse.notesView(json(#"{"sha": "x", "skeleton": {"length": true, "sha": "y"}}"#)))   // 布尔不当整数
        XCTAssertThrowsError(try CloudParse.notesView(json(#"{"sha": "x", "skeleton": {"length": 1, "sha": "y"}, "people": [{"start": 1}]}"#)))
        XCTAssertThrowsError(try CloudParse.notesView(json(#"{"sha": "x", "skeleton": {"length": 1, "sha": "y"}, "mine": [{"kind": "note"}]}"#)))
        XCTAssertNoThrow(try CloudParse.notesView(json(#"{"sha": "x", "skeleton": {"length": 1, "sha": "y"}}"#)))
    }

    func testParseSingleNote() throws {
        let n = try CloudParse.myNote(json("""
        {"id": "\(id)", "kind": "highlight", "quote": "字字", "start": 0, "end": 2, "text": "", "visibility": "private", "stale": false, "updated_at": 5}
        """))
        XCTAssertEqual(n.id, id)
        XCTAssertEqual(n.kind, "highlight")
        XCTAssertEqual(n.updatedAt, 5)
        XCTAssertThrowsError(try CloudParse.myNote(json(#"{"id": 1}"#)))
    }

    func testMinePagesFollowCursor() throws {
        func entry(_ i: Int) -> String {
            #"{"id": "\#(id)", "path": "Spark/信息/a.md", "kind": "note", "quote": "字\#(i)", "text": "批注\#(i)", "visibility": "public", "updated_at": \#(100 - i)}"#
        }
        let p1 = try CloudParse.notesMine(json(#"{"entries": [\#(entry(0)), \#(entry(1))], "next": "99:\#(id)"}"#))
        XCTAssertEqual(p1.entries.count, 2)
        XCTAssertEqual(p1.next, "99:" + id)
        // 下一页的请求带着上一页的 next
        let spec = try CloudRequest.publicNotesMine(ep, before: p1.next, token: "t")
        XCTAssertTrue(spec.url.absoluteString.contains("before=99%3A" + id))
        let p2 = try CloudParse.notesMine(json(#"{"entries": [{"id": "\#(id)", "path": "Spark/信息/b.md", "kind": "reflection", "quote": null, "text": "读后感", "visibility": "private", "updated_at": 1}], "next": null}"#))
        XCTAssertNil(p2.next)
        XCTAssertEqual(p2.entries[0].quote, "")
        XCTAssertNil(try CloudParse.notesMine(json(#"{"entries": [], "next": ""}"#)).next)
        XCTAssertThrowsError(try CloudParse.notesMine(json(#"{"next": null}"#)))
    }

    func testParseSocial() throws {
        XCTAssertTrue(try CloudParse.social(json(#"{"count_highlights": true}"#)))
        XCTAssertFalse(try CloudParse.social(json(#"{"count_highlights": false}"#)))
        XCTAssertThrowsError(try CloudParse.social(json(#"{"count_highlights": 1}"#)))
        XCTAssertThrowsError(try CloudParse.social(json("{}")))
    }

    // MARK: 错误码

    func testErrorTexts() {
        func text(_ status: Int, _ code: String, _ message: String = "", retry: Int? = nil) -> String {
            CloudError.api(status: status, code: code, message: message, retryAfter: retry).text
        }
        XCTAssertEqual(text(400, "quote_not_found"), "在文章里找不到你选的这段")
        XCTAssertEqual(text(400, "ambiguous_quote"), "这句在文章里出现多次，请多选几个字")
        XCTAssertEqual(text(400, "quote_too_short"), "选的字太少了")
        XCTAssertEqual(text(400, "quote_too_long"), "一次最多选 500 个字")
        XCTAssertEqual(text(409, "highlight_stays_private"), "划线不能公开，它只会以人数出现")
        XCTAssertEqual(text(409, "reflection_exists"), "这篇已经有你的读后感了，请直接修改")
        XCTAssertEqual(text(409, "too_many_notes"), "划线、批注太多了，先删一些")
        XCTAssertEqual(text(409, "document_too_large"), "这篇文章太大，不能划线")
        XCTAssertEqual(text(403, "nickname_required"), CloudText.byCode["nickname_required"])
        XCTAssertEqual(text(400, "text_too_long", "批注最多 2000 个字"), "批注最多 2000 个字")
        XCTAssertEqual(text(400, "text_too_long"), "文字太长了")
        XCTAssertEqual(text(429, "rate_limited", retry: 12), "试得太频繁了，请 12 秒后再试")
        XCTAssertEqual(text(429, "rate_limited"), "试得太频繁了，请稍后再试")
        for code in ["quote_not_found", "ambiguous_quote", "quote_too_short", "quote_too_long", "highlight_stays_private", "reflection_exists",
                     "too_many_notes", "document_too_large", "bad_text_encoding", "nickname_required"] {
            XCTAssertFalse(text(400, code).contains(code), code)
            XCTAssertFalse(text(400, code).hasPrefix("服务器没接受"), code)
        }
    }

    func testLocateOutcomeCodesMatchServerCodes() {
        // 本地先定位时给用户看的话，跟服务端同一个错误码同一句文字
        let sk = PublicSkeleton.build("重复的一句。中间。重复的一句。\n")
        for (q, code) in [("字", "quote_too_short"), ("没有这句", "quote_not_found"), ("重复的一句", "ambiguous_quote")] {
            let c = PublicSkeleton.locate(quote: q, in: sk).errorCode
            XCTAssertEqual(c, code)
            XCTAssertNotNil(CloudText.byCode[c ?? ""])
        }
    }

    // MARK: 本地检查、前文

    func testRules() {
        XCTAssertTrue(CloudNoteRules.validID(id))
        XCTAssertFalse(CloudNoteRules.validID("x"))
        XCTAssertTrue(CloudNoteRules.validDocument("Spark/信息/a.md"))
        XCTAssertFalse(CloudNoteRules.validDocument("Spark/信息/a.pdf"))
        XCTAssertNil(CloudNoteRules.textProblem(kind: .note, text: "ok"))
        XCTAssertEqual(CloudNoteRules.textProblem(kind: .note, text: "  "), "批注不能是空的")
        XCTAssertEqual(CloudNoteRules.textProblem(kind: .reflection, text: String(repeating: "a", count: 10001)), "读后感最多 10000 个字")
        XCTAssertEqual(CloudNoteRules.quoteProblem(" "), "请选中一段原文")
        XCTAssertEqual(CloudNoteRules.quoteProblem(String(repeating: "a", count: 501)), "一次最多选 500 个字")
        XCTAssertNil(CloudNoteRules.quoteProblem(" " + String(repeating: "a", count: 500) + " "))      // 首尾空白不算
    }

    func testBeforeContextKeepsLast40SkeletonChars() {
        let raw = "前面很多很多的话，" + String(repeating: "字", count: 50) + "，最后。"
        let b = PublicNoteRules.before(raw)
        XCTAssertEqual(b.unicodeScalars.count, 40)
        XCTAssertTrue(b.hasSuffix("最后"))
        XCTAssertEqual(PublicNoteRules.before(""), "")
        XCTAssertEqual(PublicNoteRules.before("，。"), "")
        // 服务端 fold 过的前文再 fold 不变
        XCTAssertEqual(PublicSkeleton.fold(b), PublicSkeleton.fold(PublicNoteRules.before(b)))
    }

    // MARK: 模型 + 文章 → 范围

    func testNoteRangeThroughDoc() throws {
        let md = "# 标题\n\n这是**第一段**，含链接。\n"
        let sk = PublicSkeleton.build(md)
        let view = try CloudParse.notesView(json("""
        {"sha": "x", "skeleton": {"length": \(sk.count), "sha": "\(sk.sha)"}, "people": [{"start": 4, "end": 7, "people": 2, "text": "第一段"}],
         "mine": [{"id": "\(id)", "kind": "note", "quote": "第一段", "start": 4, "end": 7, "text": "", "visibility": "private", "stale": false, "updated_at": 1},
                  {"id": "\(id)", "kind": "reflection", "quote": null, "start": null, "end": null, "text": "r", "visibility": "private", "stale": false, "updated_at": 1}],
         "others": []}
        """))
        let doc = view.doc(md: md)
        XCTAssertTrue(doc.trusted)
        let src = Array(doc.skeleton.source.unicodeScalars)
        func text(_ r: Range<Int>?) -> String? { r.map { String(String.UnicodeScalarView(src[$0])) } }
        XCTAssertEqual(text(view.mine[0].range(in: doc)), "第一段")
        XCTAssertNil(view.mine[1].range(in: doc))          // 读后感没有范围
        XCTAssertEqual(text(view.people[0].range(in: doc)), "第一段")
        // 文章在两次请求之间变了：骨架 sha 对不上，不用服务端的下标，按文字找
        let changed = view.doc(md: md + "新增的一段。\n")
        XCTAssertFalse(changed.trusted)
        XCTAssertNil(view.people[0].range(in: changed))
        XCTAssertNotNil(view.mine[0].range(in: changed))
        let gone = view.doc(md: "完全不同的文章。\n")
        XCTAssertNil(view.mine[0].range(in: gone))
    }
}
