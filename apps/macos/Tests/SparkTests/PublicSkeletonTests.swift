import XCTest
@testable import Spark

/// 公共文章骨架（Shared/PublicSkeleton.swift）跟服务端 cloud/public/skeleton.py 对拍。
/// 用例在 tests/fixtures/skeleton_cases.json，两端共用；Python 侧是 tests/test_cloud_public_notes.py。
final class PublicSkeletonTests: XCTestCase {
    private struct Query: Decodable { let quote: String; let before: String; let start: Int; let end: Int; let snippet: String }
    private struct Case: Decodable { let name: String; let md: String; let queries: [Query]; let skeleton: String }

    private func cases() throws -> [Case] {
        // #filePath 往上找到仓库根（有 tests/fixtures/skeleton_cases.json 的那一层）
        var dir = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
        for _ in 0..<8 {
            let f = dir.appendingPathComponent("tests/fixtures/skeleton_cases.json")
            if FileManager.default.fileExists(atPath: f.path) { return try JSONDecoder().decode([Case].self, from: Data(contentsOf: f)) }
            dir = dir.deletingLastPathComponent()
        }
        throw XCTSkip("找不到 tests/fixtures/skeleton_cases.json")
    }

    func testFixtureCasesMatchServer() throws {
        let all = try cases()
        XCTAssertEqual(all.count, 11)
        for c in all {
            let sk = PublicSkeleton.build(c.md)
            XCTAssertEqual(sk.text, c.skeleton, c.name)
            XCTAssertEqual(PublicSkeleton.skeleton(c.md), c.skeleton, c.name)
            for q in c.queries {
                let r = PublicSkeleton.locate(quote: q.quote, before: q.before, in: sk)
                XCTAssertEqual(r, .found(start: q.start, end: q.end), "\(c.name)：\(q.quote)")
                XCTAssertEqual(sk.snippet(q.start, q.end), q.snippet, "\(c.name)：片段")
            }
        }
    }

    func testSkeletonShaIsSha256OfUTF8() {
        // 值取自服务端：hashlib.sha256("标题这是第一段含链接文字和".encode()).hexdigest()
        XCTAssertEqual(PublicSkeleton.sha(of: "标题这是第一段含链接文字和"), "77cc08cc0492b6129ecc50c423301079b11344ed7dec12f6fb459685bd26c913")
        XCTAssertEqual(PublicSkeleton.sha(of: ""), "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
        XCTAssertEqual(PublicSkeleton.build("Hello, World!").sha, PublicSkeleton.sha(of: "helloworld"))
    }

    func testLocateOutcomes() {
        let sk = PublicSkeleton.build("同样的话。中间不同。同样的话。\n")
        XCTAssertEqual(PublicSkeleton.locate(quote: "同样的话", in: sk), .ambiguous)
        XCTAssertEqual(PublicSkeleton.locate(quote: "同样的话", before: "中间不同。", in: sk), .found(start: 8, end: 12))
        XCTAssertEqual(PublicSkeleton.locate(quote: "同样的话", before: "不对的前文", in: sk), .ambiguous)
        XCTAssertEqual(PublicSkeleton.locate(quote: "不存在的话", in: sk), .notFound)
        XCTAssertEqual(PublicSkeleton.locate(quote: "同", in: sk), .tooShort)
        XCTAssertEqual(PublicSkeleton.locate(quote: "，。", in: sk), .tooShort)      // 只有标点：骨架是空的
        XCTAssertEqual(PublicSkeleton.locate(quote: "同", in: sk).errorCode, "quote_too_short")
        XCTAssertEqual(PublicSkeleton.locate(quote: "没有", in: sk).errorCode, "quote_not_found")
        XCTAssertEqual(PublicSkeleton.locate(quote: "同样的话", in: sk).errorCode, "ambiguous_quote")
    }

    func testLocateContextNearStart() {
        // 命中点离开头比前文短：前文以骨架开头那一截结尾也算（服务端 ctx.endswith(skel[:h])）
        let sk = PublicSkeleton.build("ab cd ab cd")        // abcdabcd
        XCTAssertEqual(PublicSkeleton.locate(quote: "ab", before: "xyzab", in: sk), .ambiguous)         // h=0 不算
        XCTAssertEqual(PublicSkeleton.locate(quote: "cd", before: "ab", in: sk), .ambiguous)          // 两处前面都是 ab
        let t = PublicSkeleton.build("x ab y ab")             // xabyab
        XCTAssertEqual(PublicSkeleton.locate(quote: "ab", before: "zzx", in: t), .found(start: 1, end: 3))
    }

    func testSourceRangeMapsBackThroughMarkup() {
        let md = "这是**第一段**，含[链接文字](https://example.com)和 &amp; 末尾。\n"
        let sk = PublicSkeleton.build(md)
        XCTAssertEqual(sk.text, "这是第一段含链接文字和末尾")
        let r = PublicSkeleton.locate(quote: "第一段", in: sk).range!
        let src = Array(sk.source.unicodeScalars)
        let range = sk.sourceRange(r.lowerBound, r.upperBound)!
        XCTAssertEqual(String(String.UnicodeScalarView(src[range])), "第一段")
        let all = sk.sourceRange(0, sk.count)!
        XCTAssertEqual(all.lowerBound, 0)
        XCTAssertNil(sk.sourceRange(3, 3))
        XCTAssertNil(sk.sourceRange(0, sk.count + 1))
        // 链接文字：源文本范围含到 ] 之前，不含网址
        let l = PublicSkeleton.locate(quote: "链接文字", in: sk).range!
        let lr = sk.sourceRange(l.lowerBound, l.upperBound)!
        XCTAssertEqual(String(String.UnicodeScalarView(src[lr])), "链接文字")
    }

    func testEntityKeepsWholeEntityInSourceRange() {
        let sk = PublicSkeleton.build("a &eacute; b\n")      // é 是字母
        XCTAssertEqual(sk.text, "aéb")
        let r = sk.sourceRange(1, 2)!
        XCTAssertEqual(String(String.UnicodeScalarView(Array(sk.source.unicodeScalars)[r])), "&eacute;")
    }

    func testUTF16RangeWithAstral() {
        let sk = PublicSkeleton.build("😀 你好世界\n")
        XCTAssertEqual(sk.text, "你好世界")
        let r = sk.sourceRange(0, 2)!
        let ns = sk.utf16Range(r)!
        XCTAssertEqual((sk.source as NSString).substring(with: ns), "你好")
        XCTAssertEqual(ns.location, 3)      // 😀 占 2 个 UTF-16 单位，加一个空格
    }

    // MARK: 下标可信吗、resolve

    func testTrustNeedsLengthAndSha() {
        let md = "第一段文字。第二段文字。\n"
        let sk = PublicSkeleton.build(md)
        XCTAssertTrue(PublicNoteDoc(md: md, server: (sk.count, sk.sha)).trusted)
        XCTAssertFalse(PublicNoteDoc(md: md, server: (sk.count + 1, sk.sha)).trusted)
        XCTAssertFalse(PublicNoteDoc(md: md, server: (sk.count, String(repeating: "0", count: 64))).trusted)
        XCTAssertFalse(PublicNoteDoc(md: md, server: nil).trusted)
    }

    func testResolveUsesIndexWhenTrustedElseSearchesText() {
        let md = "前言。重复句。中间。重复句。\n"          // 骨架 前言重复句中间重复句
        let sk = PublicSkeleton.build(md)
        let good = PublicNoteDoc(md: md, server: (sk.count, sk.sha))
        let src = Array(sk.source.unicodeScalars)
        func text(_ r: Range<Int>?) -> String? { r.map { String(String.UnicodeScalarView(src[$0])) } }
        // 可信：按下标取，第二处也找得到（文字搜索会是 ambiguous）
        XCTAssertEqual(good.range(quote: "重复句", start: 7, end: 10), 10..<13)
        XCTAssertEqual(text(good.range(quote: "重复句", start: 7, end: 10)), "重复句")
        // 不可信：只按文字搜。两处 → 原文已变（nil）；唯一 → 找得到
        let bad = PublicNoteDoc(md: md, server: (sk.count + 5, sk.sha))
        XCTAssertNil(bad.range(quote: "重复句", start: 7, end: 10))
        XCTAssertEqual(bad.range(quote: "前言", start: 99, end: 101), 0..<2)
        XCTAssertEqual(bad.range(quote: "重复句", start: 7, end: 10, before: "中间"), 10..<13)
        // 可信，但下标跟笔记文字对不上：不用下标，改搜文字
        XCTAssertEqual(good.range(quote: "前言", start: 7, end: 10), 0..<2)
        // 文字不见了：nil
        XCTAssertNil(good.range(quote: "不存在的话", start: nil, end: nil))
        // 读后感（没有文字、没有下标）：nil
        XCTAssertNil(good.range(quote: nil, start: nil, end: nil))
        // 人数区间：只有可信才画
        XCTAssertNotNil(good.peopleRange(start: 0, end: 2))
        XCTAssertNil(bad.peopleRange(start: 0, end: 2))
        XCTAssertNil(good.peopleRange(start: 0, end: 999))
    }

    func testRelocate() {
        let sk = PublicSkeleton.build("前言。重复句。中间。重复句。\n")
        XCTAssertEqual(PublicSkeleton.relocate(quote: "重复句", before: "", oldStart: 7, in: sk), 7..<10)       // 原位置还在
        XCTAssertEqual(PublicSkeleton.relocate(quote: "重复句", before: "中间", oldStart: 0, in: sk), 7..<10)   // 按前文
        XCTAssertNil(PublicSkeleton.relocate(quote: "重复句", before: "", oldStart: 0, in: sk))
    }

    // MARK: 边界：跟 Python 不同的地方要显式测

    func testNFKCAndCategories() {
        // 全角、上标、连字、罗马数字、带圈数字都经 NFKC 变成字母数字
        XCTAssertEqual(PublicSkeleton.skeleton("ＡＢＣ１２３"), "abc123")
        XCTAssertEqual(PublicSkeleton.skeleton("ﬁ ① Ⅳ x²"), "fi1ivx2")
        XCTAssertEqual(PublicSkeleton.skeleton("İ"), "i")        // İ 小写是 i + 组合点，组合点是 Mn，丢掉
        XCTAssertEqual(PublicSkeleton.skeleton("ß Σ"), "ßσ")
        XCTAssertEqual(PublicSkeleton.skeleton("e\u{301}"), "é")  // NFC 先合成
        XCTAssertEqual(PublicSkeleton.skeleton("a_b-c  d"), "abcd")
    }

    func testNumericEntities() {
        XCTAssertEqual(PublicSkeleton.skeleton("a&#66;c &#x44; &#150;e &#138;"), "abcdeš")   // &#150; 是 en dash，&#138; 是 Š
        XCTAssertEqual(PublicSkeleton.skeleton("a&#1;b &#99999999; &unknownthing; z"), "abz")   // 不可用码点、超界、未知实体：整段不渲染（超界给 U+FFFD，也不是字母）
    }

    func testFrontMatterOnlyAtStart() {
        XCTAssertEqual(PublicSkeleton.skeleton("---\ntitle: x\n---\n正文"), "正文")
        XCTAssertEqual(PublicSkeleton.skeleton("前文\n---\ntitle: x\n---\n正文"), "前文title" + "x" + "正文")
        XCTAssertEqual(PublicSkeleton.skeleton("---\n没有结尾"), "没有结尾")
    }
}
