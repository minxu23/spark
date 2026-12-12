import JavaScriptCore
import WebKit
import XCTest
@testable import Spark

/// M6 Mac 界面：选区解析、按钮状态、分组、标记脚本的参数和转义、笔记模型（假的接口和页面）、「N 人划过」开关。
/// 不联网。页面脚本的折叠函数用 JavaScriptCore 跑，跟 Swift 的 PublicSkeleton.fold 对拍
final class CloudNotesUITests: XCTestCase {
    // MARK: 样例

    private let md = "# 标题\n\n第一句话在这里。第二句话也在这里，而且更长一些。\n\n第三段完全不一样。\n"
    private lazy var sk = PublicSkeleton.build(md)
    private func span(_ q: String) -> (Int, Int) {
        let r = PublicSkeleton.locate(quote: q, in: sk).range!
        return (r.lowerBound, r.upperBound)
    }
    private func myNote(_ id: String, _ kind: CloudNoteKind, quote: String, text: String = "", stale: Bool = false, pub: Bool = false, at: Int = 1) -> CloudMyNote {
        let s = kind == .reflection || stale ? nil : span(quote)
        return CloudMyNote(id: id, kind: kind.rawValue, quote: quote, start: s?.0, end: s?.1, text: text,
                           visibility: pub ? "public" : "private", stale: stale, updatedAt: at)
    }
    private func view(mine: [CloudMyNote] = [], others: [CloudOtherNote] = [], people: [CloudPeopleRange] = [], trustSha: Bool = true) -> CloudNotesView {
        CloudNotesView(sha: "x", skeleton: CloudNoteSkeletonInfo(length: sk.count, sha: trustSha ? sk.sha : String(repeating: "0", count: 64)),
                       people: people, mine: mine, others: others)
    }
    private func doc(_ v: CloudNotesView) -> PublicNoteDoc { v.doc(md: md) }

    // MARK: 选区

    func testParseSelection() {
        let ok = CloudNotesLogic.parseSelection(#"{"text":"  选中的字\n ","before":"前面 的，Text"}"#)
        XCTAssertEqual(ok?.text, "选中的字")
        XCTAssertEqual(ok?.before, "前面的text")                           // 折成骨架：去标点空白、小写
        XCTAssertNil(CloudNotesLogic.parseSelection("null"))
        XCTAssertNil(CloudNotesLogic.parseSelection(nil))
        XCTAssertNil(CloudNotesLogic.parseSelection(#"{"text":"   ","before":"x"}"#))
        XCTAssertNil(CloudNotesLogic.parseSelection("不是 JSON"))
        let long = String(repeating: "字", count: 100)
        let p = CloudNotesLogic.parseSelection(#"{"text":"a","before":"\#(long)"}"#)
        XCTAssertEqual(p?.before.unicodeScalars.count, 40)                  // 只留最后 40 个骨架字
    }

    // MARK: 按钮状态

    func testButtons() {
        XCTAssertEqual(CloudNotesLogic.buttons(available: true, hasSelection: true, busy: false), .init(highlight: true, note: true, reflection: true))
        XCTAssertEqual(CloudNotesLogic.buttons(available: true, hasSelection: false, busy: false), .init(highlight: false, note: false, reflection: true))
        XCTAssertEqual(CloudNotesLogic.buttons(available: true, hasSelection: true, busy: true), .init(highlight: false, note: false, reflection: false))
        XCTAssertEqual(CloudNotesLogic.buttons(available: false, hasSelection: true, busy: false), .init(highlight: false, note: false, reflection: false))
    }

    func testCounter() {
        XCTAssertEqual(CloudNotesLogic.countLabel("  你好 ", kind: .note), "2 / 2000")
        XCTAssertEqual(CloudNotesLogic.countLabel("", kind: .reflection), "0 / 10000")
        XCTAssertFalse(CloudNotesLogic.count(String(repeating: "字", count: 2000), kind: .note).over)
        XCTAssertTrue(CloudNotesLogic.count(String(repeating: "字", count: 2001), kind: .note).over)
        XCTAssertFalse(CloudNotesLogic.count(String(repeating: "字", count: 2001), kind: .reflection).over)
        XCTAssertTrue(CloudNotesLogic.count(String(repeating: "字", count: 10001), kind: .reflection).over)
        XCTAssertEqual(CloudNotesLogic.count("😀😀", kind: .note).used, 2)                     // 按码点数
        XCTAssertFalse(CloudNotesLogic.canSave("   ", kind: .note, busy: false))
        XCTAssertTrue(CloudNotesLogic.canSave("好", kind: .note, busy: false))
        XCTAssertFalse(CloudNotesLogic.canSave("好", kind: .note, busy: true))
        XCTAssertFalse(CloudNotesLogic.canSave(String(repeating: "字", count: 2001), kind: .note, busy: false))
    }

    // MARK: 错误

    func testErrorMessages() {
        func api(_ code: String) -> Error { CloudError.api(status: 400, code: code, message: "", retryAfter: nil) }
        XCTAssertEqual(CloudNotesLogic.message(api("ambiguous_quote")), "这句在文章里出现多次，请多选几个字")
        XCTAssertEqual(CloudNotesLogic.message(api("quote_not_found")), "在文章里找不到你选的这段")
        XCTAssertEqual(CloudNotesLogic.message(api("quote_too_short")), "选的字太少了")
        XCTAssertTrue(CloudNotesLogic.needsNickname(CloudFormError(CloudNoteRules.nicknameText)))
        XCTAssertFalse(CloudNotesLogic.needsNickname(CloudFormError("别的")))
        XCTAssertFalse(CloudNotesLogic.needsNickname(api("quote_not_found")))
    }

    // MARK: 分组

    func testGroupsOrderAndStale() {
        let a = myNote("a", .note, quote: "第二句话也在这里", text: "后面的")
        let b = myNote("b", .highlight, quote: "第一句话在这里")
        let gone = myNote("c", .highlight, quote: "已经不在了", stale: true)
        let refl = myNote("r", .reflection, quote: "", text: "读后感", pub: true)
        let other = CloudOtherNote(id: "o1", nickname: "小明", kind: "note", quote: "第三段完全不一样", start: nil, end: nil, text: "别人写的", publishedAt: 5)
        let otherRefl = CloudOtherNote(id: "o2", nickname: "小红", kind: "reflection", quote: "", start: nil, end: nil, text: "她的读后感", publishedAt: 9)
        let lost = CloudOtherNote(id: "o3", nickname: "小刚", kind: "note", quote: "文章里没有这句", start: nil, end: nil, text: "?", publishedAt: 7)
        let v = view(mine: [gone, a, refl, b], others: [otherRefl, lost, other])
        let g = CloudNotesLogic.groups(v, doc: doc(v))
        XCTAssertEqual(g.mine.map(\.id), ["b", "a", "c"])                    // 按正文位置；原文已变的排最后
        XCTAssertEqual(g.mine.map(\.stale), [false, false, true])
        XCTAssertEqual(g.mine.map(\.located), [true, true, false])
        XCTAssertEqual(g.reflection?.id, "r")
        XCTAssertTrue(g.reflection?.isPublic == true)
        XCTAssertEqual(g.others.map(\.id), ["o3", "o1", "o2"])   // 批注新的在前，读后感排后面
        XCTAssertEqual(g.others.first { $0.id == "o3" }?.stale, true)
        XCTAssertEqual(g.others.first { $0.id == "o1" }?.stale, false)
        XCTAssertEqual(g.others.first { $0.id == "o2" }?.stale, false)       // 读后感没有原文，不算「已变」
        XCTAssertEqual(g.count, 1 + 3 + 3)
        // 别人的行没有 account_id 这类字段：Row 里只有昵称
        XCTAssertEqual(g.others.first { $0.id == "o1" }?.nickname, "小明")
        XCTAssertEqual(g.others.first { $0.id == "o1" }?.mine, false)
    }

    // MARK: 标记参数

    func testPaintSpec() throws {
        let n = myNote("n1", .note, quote: "第二句话也在这里", text: "x")
        let h = myNote("h1", .highlight, quote: "第一句话在这里")
        let s = myNote("s1", .highlight, quote: "没有了", stale: true)
        let r = myNote("r1", .reflection, quote: "", text: "感")
        let p = span("第二句话也在这里，而且更长一些")
        let people = [CloudPeopleRange(start: p.0, end: p.1, people: 3, text: "第二句话也在这里，而且更长一些")]
        let v = view(mine: [n, h, s, r], others: [], people: people)
        let spec = CloudNotesLogic.paintSpec(v, doc: doc(v))
        let spans = try XCTUnwrap(spec["spans"] as? [[String: Any]])
        XCTAssertEqual(spans.map { $0["id"] as? String }, ["n1", "h1", "people-0"])      // 已变的、读后感不标
        XCTAssertEqual(spans.map { $0["paint"] as? String }, ["note", "highlight", "people"])
        XCTAssertEqual(spans[0]["quote"] as? String, "第二句话也在这里")
        XCTAssertEqual(spans[0]["hint"] as? Int, n.start)
        XCTAssertEqual(spans[2]["n"] as? Int, 3)
        XCTAssertEqual(spans[2]["len"] as? Int, p.1 - p.0)
        // 下标不可信（sha 对不上）：「N 人划过」不画；自己的按文字搜，不带下标提示
        let v2 = view(mine: [n], others: [], people: people, trustSha: false)
        let spec2 = CloudNotesLogic.paintSpec(v2, doc: doc(v2))
        let spans2 = try XCTUnwrap(spec2["spans"] as? [[String: Any]])
        XCTAssertEqual(spans2.map { $0["id"] as? String }, ["n1"])
        XCTAssertNil(spans2[0]["hint"])
        // 别人的批注只登记位置，不标
        let o = CloudOtherNote(id: "o1", nickname: "甲", kind: "note", quote: "第三段完全不一样", start: nil, end: nil, text: "t", publishedAt: 1)
        let v3 = view(others: [o])
        let s3 = try XCTUnwrap(CloudNotesLogic.paintSpec(v3, doc: doc(v3))["spans"] as? [[String: Any]])
        XCTAssertEqual(s3.first?["paint"] as? String, "none")
    }

    /// 前文只是消歧用：选中的字在骨架里只有一处时，前文对不上（DOM 和骨架的前文有差别）也找得到；多处才靠前文
    func testBeforeIsOnlyATieBreaker() {
        let text = "1. 第一项内容\n2. 第二项内容\n\n重复的句子在这里。另一段，重复的句子在这里。\n"
        let k = PublicSkeleton.build(text)
        XCTAssertNotNil(PublicSkeleton.locate(quote: "第二项内容", before: "完全不对的前文", in: k).range)
        XCTAssertEqual(PublicSkeleton.locate(quote: "重复的句子在这里", before: "完全不对的前文", in: k), .ambiguous)
        XCTAssertNotNil(PublicSkeleton.locate(quote: "重复的句子在这里", before: "另一段", in: k).range)
    }

    func testParseApply() {
        let r = CloudNotesLogic.parseApply(#"{"supported":true,"found":["a","b"]}"#)
        XCTAssertEqual(r?.supported, true)
        XCTAssertEqual(r?.found, ["a", "b"])
        XCTAssertNil(CloudNotesLogic.parseApply(nil))
    }

    // MARK: 脚本拼接和转义

    func testJsonLiteralEscapes() throws {
        let nasty = "引号\" 反斜杠\\ 换行\n 脚本</script><img onerror=alert(1)> \u{2028}\u{2029} 😀 ${x} `"
        let lit = try XCTUnwrap(CloudNotesScript.jsonLiteral(nasty))
        XCTAssertFalse(lit.contains("\n"))
        XCTAssertFalse(lit.contains("<"))
        XCTAssertFalse(lit.contains("\u{2028}"))
        XCTAssertFalse(lit.contains("\u{2029}"))
        // 放进脚本再算出来，必须原样回来
        let ctx = try XCTUnwrap(JSContext())
        let back = ctx.evaluateScript("(\(lit))")?.toString()
        XCTAssertEqual(back, nasty)
        // 对象、数组里的字符串同样
        let obj = try XCTUnwrap(CloudNotesScript.jsonLiteral(["spans": [["quote": nasty]]]))
        XCTAssertEqual(ctx.evaluateScript("(\(obj)).spans[0].quote")?.toString(), nasty)
    }

    func testCallOnlyKnownFunctions() throws {
        XCTAssertNil(CloudNotesScript.call("eval", "1"))
        XCTAssertNil(CloudNotesScript.call("apply); alert(1); (", ["a": 1]))
        let js = try XCTUnwrap(CloudNotesScript.call("scrollTo", "id\"; alert(1); \""))
        XCTAssertTrue(js.hasPrefix("window.__sparkNotes ? window.__sparkNotes.scrollTo(\"id"))
        let ctx = try XCTUnwrap(JSContext())
        var called: String?
        let rec: @convention(block) (String) -> Bool = { called = $0; return true }
        ctx.setObject(rec, forKeyedSubscript: "__rec" as NSString)
        ctx.evaluateScript("var window = this; window.__sparkNotes = { scrollTo: function (x) { return __rec(x); } };")
        _ = ctx.evaluateScript(js)
        XCTAssertEqual(called, "id\"; alert(1); \"")                       // 当成一个字符串参数，没有被执行
    }

    func testScriptHasNoHTMLInjection() {
        // 库里不用 innerHTML、insertAdjacentHTML、document.write、eval、new Function
        for bad in ["innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "setAttribute(\"style\""] {
            XCTAssertFalse(CloudNotesScript.library.contains(bad), bad)
        }
    }

    // MARK: 页面脚本里的折叠（JavaScriptCore），跟 Swift 的 PublicSkeleton.fold 一致

    private func jsContext() throws -> JSContext {
        let ctx = try XCTUnwrap(JSContext())
        ctx.evaluateScript("var window = this; var document = { addEventListener: function () {} };")
        ctx.evaluateScript(CloudNotesScript.library)
        XCTAssertNil(ctx.exception?.toString())
        XCTAssertTrue(ctx.evaluateScript("typeof window.__sparkNotes")?.toString() == "object")
        return ctx
    }

    private func swiftFold(_ s: String) -> String {
        var v = String.UnicodeScalarView()
        v.append(contentsOf: PublicSkeleton.fold(s))
        return String(v)
    }

    func testJSFoldMatchesSwift() throws {
        let ctx = try jsContext()
        let fold = try XCTUnwrap(ctx.evaluateScript("window.__sparkNotes.fold"))
        let samples = ["第一句话，在这里。", "Hello, World! 123", "ＡＢＣ１２３ ｆｕｌｌ", "ﬁne ﬂow", "Cafe\u{301} Éclair", "😀 emoji 😀 字", "“引号”（括号）—— 破折号", "한국어 텍스트", "x\u{200B}y", "Ⅻ ½ ² ①", "İstanbul", "a\u{3099}b"]
        for s in samples {
            let js = fold.call(withArguments: [s])?.toString()
            XCTAssertEqual(js, swiftFold(s), s)
        }
    }

    func testJSLocate() throws {
        let ctx = try jsContext()
        let loc = try XCTUnwrap(ctx.evaluateScript("window.__sparkNotes.locate"))
        func at(_ hay: String, _ q: String, hint: Int? = nil, len: Int? = nil) -> [Int]? {
            let h = swiftFold(hay)
            let args: [Any] = [h, q, hint as Any? ?? NSNull(), len as Any? ?? NSNull()]
            let r = loc.call(withArguments: args)
            return (r?.isNull ?? true) ? nil : r?.toArray() as? [Int]
        }
        XCTAssertEqual(at("第一句话。第二句话。", "第二句"), [4, 7])
        XCTAssertNil(at("第一句话。", "找不到"))
        XCTAssertNil(at("第一句话。", "，。"))                                     // 折叠后为空
        XCTAssertEqual(at("重复的句子，重复的句子", "重复的句子"), [0, 5])             // 没有提示：第一处
        XCTAssertEqual(at("重复的句子，重复的句子", "重复的句子", hint: 6), [5, 10])      // 有提示：最近的一处
        XCTAssertEqual(at("abcdef", "bc", len: 4), [1, 5])                       // 区间比文字长（「N 人划过」）
        XCTAssertEqual(at("abcdef", "ef", len: 9), [4, 6])                       // 不超出末尾
    }

    // MARK: 真实的 WKWebView（带跟服务端一样的 CSP）：标记、选区、跳转

    @MainActor
    func testWebViewPaintsUnderCSP() async throws {
        let html = """
        <!doctype html><html><head><meta charset="utf-8">
        <!-- 同服务端 /api/cloud/render 页面里的 CSP（用 web_guard.build_csp 生成） -->
        <meta http-equiv="Content-Security-Policy" content="default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src spark-cloud-img: 'self'; connect-src 'none'; object-src 'none'; base-uri 'none'; frame-src 'none'; form-action 'none'">
        </head><body><article class="doc"><h1>标题</h1><p>第一句话在这里。<strong>第二句话</strong>也在这里，而且更长一些。</p><p>第三段完全不一样。</p></article></body></html>
        """
        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .nonPersistent()
        cfg.userContentController.addUserScript(WKUserScript(source: CloudNotesScript.library, injectionTime: .atDocumentEnd, forMainFrameOnly: true))
        let web = WKWebView(frame: NSRect(x: 0, y: 0, width: 600, height: 400), configuration: cfg)
        let nav = NavWaiter()
        web.navigationDelegate = nav
        web.loadHTMLString(html, baseURL: URL(string: "http://127.0.0.1:1/"))
        let loaded = await nav.wait(seconds: 10)
        try XCTSkipUnless(loaded, "WKWebView 在这个测试环境里没加载完")
        func run(_ js: String) async -> String? { try? await web.evaluateJavaScript(js) as? String }

        let spec: [String: Any] = ["spans": [
            ["id": "a", "paint": "note", "quote": "第二句话也在这里", "hint": 5],
            ["id": "b", "paint": "highlight", "quote": "第一句话在这里"],
            ["id": "p", "paint": "people", "quote": "第三段完全不一样", "n": 4, "len": 8],
            ["id": "x", "paint": "highlight", "quote": "文里没有"],
        ]]
        let r = CloudNotesLogic.parseApply(await run(try XCTUnwrap(CloudNotesScript.call("apply", spec))))
        let res = try XCTUnwrap(r)
        XCTAssertEqual(res.found, ["a", "b", "p"])
        try XCTSkipUnless(res.supported, "这个系统的 WebKit 没有 CSS Custom Highlight API")
        let size = await run("String(CSS.highlights.size)")
        XCTAssertEqual(size, "3")                                            // spark-note、spark-hl、spark-people
        let sheets = await run("String(document.adoptedStyleSheets.length)")
        XCTAssertEqual(sheets, "1")                                          // CSP 下样式表也挂上了
        // 没选字：null
        let none = await run(try XCTUnwrap(CloudNotesScript.call("selection")))
        XCTAssertNil(CloudNotesLogic.parseSelection(none))
        // 选中一段：取到文字和前文
        _ = await run("""
        (function(){ var p = document.querySelector('article p'); var r = document.createRange();
          r.setStart(p.firstChild, 0); r.setEnd(p.firstChild, 7); var s = getSelection(); s.removeAllRanges(); s.addRange(r); return ""; })()
        """)
        let sel = CloudNotesLogic.parseSelection(await run(try XCTUnwrap(CloudNotesScript.call("selection"))))
        XCTAssertEqual(sel?.text, "第一句话在这里")
        XCTAssertEqual(sel?.before, "标题")
        // 选在正文外（<body> 里别的地方）：null
        _ = await run("(function(){ var d = document.createElement('div'); d.textContent = 'outside'; document.body.appendChild(d); var r = document.createRange(); r.selectNodeContents(d); var s = getSelection(); s.removeAllRanges(); s.addRange(r); return ''; })()")
        let outside = await run(try XCTUnwrap(CloudNotesScript.call("selection")))
        XCTAssertNil(CloudNotesLogic.parseSelection(outside))
        // 跳转：找得到 true，找不到 false
        let jumpA = await run("String(window.__sparkNotes.scrollTo(\"a\"))")
        let jumpZ = await run("String(window.__sparkNotes.scrollTo(\"zzz\"))")
        XCTAssertEqual(jumpA, "true")
        XCTAssertEqual(jumpZ, "false")
        // 文章里的文字当纯文本：提示条用 textContent
        let count = await run("String(document.querySelectorAll('article *').length)")
        XCTAssertEqual(count, "4")  // h1、p、strong、p：没有多出元素
    }

    // MARK: 笔记模型（假接口、假页面）

    @MainActor
    private final class FakePage: CloudNotesPage {
        var loaded = true
        var scripts: [String] = []
        var selection: String? = #"{"text":"第二句话也在这里","before":"第一句话在这里"}"#
        func afterLoad(_ work: @escaping @MainActor () -> Void) { if loaded { work() } }
        func run(_ script: String) async -> String? {
            scripts.append(script)
            if script.contains(".apply(") { return #"{"supported":true,"found":[]}"# }
            if script.contains(".selection(") { return selection }
            return "true"
        }
    }

    @MainActor
    private final class FakeBackend: CloudNotesBackend {
        var viewResult: Result<CloudNotesView, Error>
        var createError: Error?
        var updateErrors: [Error] = []
        var calls: [String] = []
        var social = true
        var socialError: Error?
        init(_ v: Result<CloudNotesView, Error>) { viewResult = v }
        func view(path: String) async throws -> CloudNotesView { calls.append("view"); return try viewResult.get() }
        func highlight(path: String, quote: String, before: String) async throws -> CloudMyNote {
            calls.append("highlight|\(quote)|\(before)"); if let e = createError { throw e }; return stub(.highlight)
        }
        func note(path: String, quote: String, before: String, text: String) async throws -> CloudMyNote {
            calls.append("note|\(quote)|\(before)|\(text)"); if let e = createError { throw e }; return stub(.note)
        }
        func reflection(path: String, text: String) async throws -> CloudMyNote { calls.append("reflection|\(text)"); return stub(.reflection) }
        func update(id: String, kind: CloudNoteKind, text: String?, visibility: String?) async throws -> CloudMyNote {
            calls.append("update|\(id)|\(text ?? "-")|\(visibility ?? "-")")
            if !updateErrors.isEmpty { throw updateErrors.removeFirst() }
            return stub(kind)
        }
        func delete(id: String) async throws { calls.append("delete|\(id)") }
        func countHighlights() async throws -> Bool { if let e = socialError { throw e }; return social }
        func setCountHighlights(_ on: Bool) async throws -> Bool { calls.append("social|\(on)"); if let e = socialError { throw e }; social = on; return on }
        private func stub(_ k: CloudNoteKind) -> CloudMyNote {
            CloudMyNote(id: String(repeating: "ab", count: 16), kind: k.rawValue, quote: "", start: nil, end: nil, text: "", visibility: "private", stale: false, updatedAt: 1)
        }
    }

    private let path = "Spark/信息/订阅/文章.md"

    /// 模型只弱引用页面：测试里把假页面挂在测试类上，免得一建就被释放
    private let pages = NSMutableArray()

    @MainActor
    private func model(_ b: FakeBackend, _ page: FakePage) -> CloudNotesModel {
        pages.add(page)
        return CloudNotesModel(backend: b, page: page)
    }

    @MainActor
    private func settle(_ m: CloudNotesModel) async {
        for _ in 0..<200 where m.phase == .loading || m.busy { try? await Task.sleep(nanoseconds: 5_000_000) }
    }

    @MainActor
    func testBeginLoadsAndPaints() async throws {
        let n = myNote("n1", .note, quote: "第二句话也在这里", text: "批")
        let b = FakeBackend(.success(view(mine: [n])))
        let page = FakePage()
        let m = model(b, page)
        m.begin(path: path, markdown: md)
        XCTAssertEqual(m.phase, .loading)
        await settle(m)
        XCTAssertEqual(m.phase, .ready)
        XCTAssertEqual(m.groups.mine.map(\.id), ["n1"])
        XCTAssertTrue(page.scripts.contains { $0.contains(".apply(") })
        // 笔记原文只在脚本参数里，转义过
        XCTAssertTrue(page.scripts.first { $0.contains(".apply(") }?.contains("第二句话也在这里") == true)
    }

    @MainActor
    func testUnavailableIsSilent() async {
        for e in [CloudError.api(status: 404, code: "not_found", message: "", retryAfter: nil), CloudError.network] as [Error] {
            let b = FakeBackend(.failure(e))
            let m = model(b, FakePage())
            m.begin(path: path, markdown: md)
            await settle(m)
            XCTAssertEqual(m.phase, .off)
            XCTAssertNil(m.hint)
            XCTAssertFalse(m.buttons.reflection)
        }
        // 不是 .md 的路径、「我的」里的文件：不调
        let b = FakeBackend(.success(view()))
        let m = model(b, FakePage())
        m.begin(path: "Spark/a.png", markdown: "")
        XCTAssertEqual(m.phase, .off)
        XCTAssertTrue(b.calls.isEmpty)
    }

    @MainActor
    func testStaleResponseDroppedAfterReset() async {
        let b = FakeBackend(.success(view(mine: [myNote("n1", .note, quote: "第二句话也在这里", text: "批")])))
        let m = model(b, FakePage())
        m.begin(path: path, markdown: md)
        m.reset()                                   // 换了文章：旧请求回来要丢掉
        try? await Task.sleep(nanoseconds: 50_000_000)
        XCTAssertEqual(m.phase, .off)
        XCTAssertTrue(m.groups.mine.isEmpty)
    }

    @MainActor
    func testHighlightSendsQuoteAndBefore() async {
        let b = FakeBackend(.success(view()))
        let page = FakePage()
        let m = model(b, page)
        m.begin(path: path, markdown: md)
        await settle(m)
        await m.highlightSelection()                // 没选字（selectionChanged 没来过）：按钮不可用，什么都不发
        XCTAssertFalse(b.calls.contains { $0.hasPrefix("highlight") })
        m.selectionChanged(true)
        await m.highlightSelection()
        XCTAssertTrue(b.calls.contains("highlight|第二句话也在这里|第一句话在这里"))
        XCTAssertFalse(m.hasSelection)
        XCTAssertTrue(page.scripts.contains { $0.contains("clearSelection") })
    }

    @MainActor
    func testNoteEditorFlowAndErrors() async {
        let b = FakeBackend(.success(view()))
        let m = model(b, FakePage())
        m.begin(path: path, markdown: md)
        await settle(m)
        m.selectionChanged(true)
        await m.startNote()
        XCTAssertEqual(m.editor?.kind, .note)
        m.editor?.text = "我的想法"
        b.createError = CloudError.api(status: 400, code: "ambiguous_quote", message: "", retryAfter: nil)
        await m.saveEditor()
        XCTAssertNotNil(m.editor)                   // 失败：输入框留着，提示在里面
        XCTAssertEqual(m.hint, "这句在文章里出现多次，请多选几个字")
        b.createError = nil
        await m.saveEditor()
        XCTAssertNil(m.editor)
        XCTAssertTrue(m.panelOpen)
        XCTAssertTrue(b.calls.contains("note|第二句话也在这里|第一句话在这里|我的想法"))
        // 空的、超限的不能保存
        m.startReflection()
        m.editor?.text = "  "
        await m.saveEditor()
        XCTAssertFalse(b.calls.contains { $0.hasPrefix("reflection") })
        m.editor?.text = "读后感"
        await m.saveEditor()
        XCTAssertTrue(b.calls.contains("reflection|读后感"))
    }

    @MainActor
    func testReflectionEditsExisting() async {
        let id = String(repeating: "cd", count: 16)
        let r = CloudMyNote(id: id, kind: "reflection", quote: "", start: nil, end: nil, text: "旧的", visibility: "private", stale: false, updatedAt: 1)
        let b = FakeBackend(.success(view(mine: [r])))
        let m = model(b, FakePage())
        m.begin(path: path, markdown: md)
        await settle(m)
        m.startReflection()
        XCTAssertEqual(m.editor?.text, "旧的")
        m.editor?.text = "新的"
        await m.saveEditor()
        XCTAssertTrue(b.calls.contains("update|\(id)|新的|-"))
        XCTAssertFalse(b.calls.contains { $0.hasPrefix("reflection|") })
    }

    @MainActor
    func testNicknameRequiredOpensSheetAndRetriesOnce() async {
        let n = myNote("n1", .note, quote: "第二句话也在这里", text: "批")
        let b = FakeBackend(.success(view(mine: [n])))
        let m = model(b, FakePage())
        var asked = 0
        var named = false
        m.askNickname = { asked += 1 }
        m.hasNickname = { named }
        m.begin(path: path, markdown: md)
        await settle(m)
        let row = try! XCTUnwrap(m.groups.mine.first)
        b.updateErrors = [CloudFormError(CloudNoteRules.nicknameText)]
        await m.setPublic(row, true)
        XCTAssertEqual(asked, 1)
        XCTAssertNil(m.hint)                        // 不当错误弹出来
        // 设好昵称、表单关了：自动再试一次
        named = true
        m.nicknameSheetClosed()
        await settle(m)
        try? await Task.sleep(nanoseconds: 50_000_000)
        XCTAssertEqual(b.calls.filter { $0.hasPrefix("update|") }.count, 2)
        XCTAssertEqual(asked, 1)
        m.nicknameSheetClosed()                     // 再关一次表单：不会再试
        try? await Task.sleep(nanoseconds: 30_000_000)
        XCTAssertEqual(b.calls.filter { $0.hasPrefix("update|") }.count, 2)
    }

    @MainActor
    func testNicknameNotSetDropsRetryAndSecondFailureShows() async {
        let n = myNote("n1", .note, quote: "第二句话也在这里", text: "批")
        let b = FakeBackend(.success(view(mine: [n])))
        let m = model(b, FakePage())
        var asked = 0
        m.askNickname = { asked += 1 }
        m.hasNickname = { false }
        m.begin(path: path, markdown: md)
        await settle(m)
        let row = try! XCTUnwrap(m.groups.mine.first)
        b.updateErrors = [CloudFormError(CloudNoteRules.nicknameText)]
        await m.setPublic(row, true)
        m.nicknameSheetClosed()                     // 没设昵称：放弃，不再试
        try? await Task.sleep(nanoseconds: 30_000_000)
        XCTAssertEqual(b.calls.filter { $0.hasPrefix("update|") }.count, 1)
        // 设了昵称、重试仍然 403：只试一次，之后显示提示，不再开表单
        m.hasNickname = { true }
        b.updateErrors = [CloudFormError(CloudNoteRules.nicknameText), CloudFormError(CloudNoteRules.nicknameText)]
        await m.setPublic(row, true)
        m.nicknameSheetClosed()
        await settle(m)
        try? await Task.sleep(nanoseconds: 50_000_000)
        XCTAssertEqual(asked, 2)
        XCTAssertEqual(m.hint, CloudNoteRules.nicknameText)
    }

    @MainActor
    func testHighlightHasNoPublicSwitchAndDeleteWorks() async {
        let h = myNote("h1", .highlight, quote: "第一句话在这里")
        let b = FakeBackend(.success(view(mine: [h])))
        let m = model(b, FakePage())
        m.begin(path: path, markdown: md)
        await settle(m)
        let row = try! XCTUnwrap(m.groups.mine.first)
        await m.setPublic(row, true)
        XCTAssertFalse(b.calls.contains { $0.hasPrefix("update|") })
        m.edit(row)
        XCTAssertNil(m.editor)                      // 划线没有文字可改
        await m.delete(row)
        XCTAssertTrue(b.calls.contains("delete|h1"))
    }

    // MARK: 「计入「N 人划过」」开关

    @MainActor
    func testSocialSetting() async {
        let b = FakeBackend(.success(view()))
        let s = CloudSocialSetting(backend: b)
        XCTAssertFalse(s.visible)
        XCTAssertTrue(s.isOn)                       // 默认开
        await s.load(session: 1)
        XCTAssertEqual(s.state, .known(true))
        await s.set(false)
        XCTAssertEqual(s.state, .known(false))
        XCTAssertEqual(b.calls.last, "social|false")
        // 失败回滚并提示
        b.socialError = CloudError.network
        await s.set(true)
        XCTAssertEqual(s.state, .known(false))
        XCTAssertNotNil(s.note)
        XCTAssertTrue(s.note?.contains("连不上服务器") == true)
        // 换会话：重新问
        b.socialError = nil; b.social = true
        await s.load(session: 2)
        XCTAssertEqual(s.state, .known(true))
    }

    @MainActor
    func testSocialUnsupportedHidden() async {
        let b = FakeBackend(.success(view()))
        b.socialError = CloudError.api(status: 404, code: "not_found", message: "", retryAfter: nil)
        let s = CloudSocialSetting(backend: b)
        await s.load(session: 1)
        XCTAssertEqual(s.state, .unsupported)
        XCTAssertFalse(s.visible)
        // 离线：先不显示，也不弹
        let b2 = FakeBackend(.success(view()))
        b2.socialError = CloudError.network
        let s2 = CloudSocialSetting(backend: b2)
        await s2.load(session: 1)
        XCTAssertEqual(s2.state, .unknown)
        XCTAssertNil(s2.note)
    }
}

/// 等 WKWebView 加载完
@MainActor
private final class NavWaiter: NSObject, WKNavigationDelegate {
    private var done = false
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) { done = true }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { done = true }
    func wait(seconds: Double) async -> Bool {
        let end = Date().addingTimeInterval(seconds)
        while !done && Date() < end { try? await Task.sleep(nanoseconds: 20_000_000) }
        return done
    }
}
