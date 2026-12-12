import XCTest
@testable import Spark

/// 账号：导出我的数据、注销账号、取消注销（v0.7 批 7b、7c）。
/// 请求的路径和请求体、GET /account 的解析（有无 closing）、错误码文字、account_closing 状态机、
/// 导出文件名解析、按钮状态和确认文案、界面流程（假接口、假保存位置）。不联网。
/// 返回体形状取自 cloud/api/closing.py、cloud/accounts/closing.py 的 info()
final class CloudAccountTests: XCTestCase {
    private let ep = CloudEndpoint(host: "cloud.example.com", port: nil)
    private func json(_ s: String) -> Data { Data(s.utf8) }
    private func body(_ s: CloudRequestSpec) throws -> [String: Any] {
        try XCTUnwrap(JSONSerialization.jsonObject(with: s.body ?? Data()) as? [String: Any])
    }

    // MARK: 请求

    func testRequests() throws {
        let a = try CloudRequest.account(ep, token: "t")
        XCTAssertEqual(a.method, "GET")
        XCTAssertTrue(a.url.absoluteString.hasSuffix("/api/v1/account"))
        XCTAssertNil(a.body)
        let c = try CloudRequest.closeAccount(ep, password: "pw 密 &?", token: "t")
        XCTAssertEqual(c.method, "POST")
        XCTAssertTrue(c.url.absoluteString.hasSuffix("/api/v1/account/closing"))
        XCTAssertEqual(try body(c) as? [String: String], ["password": "pw 密 &?"])
        let x = try CloudRequest.cancelClosing(ep, password: "pw", token: "t")
        XCTAssertEqual(x.method, "POST")
        XCTAssertTrue(x.url.absoluteString.hasSuffix("/api/v1/account/closing/cancel"))
        XCTAssertEqual(try body(x) as? [String: String], ["password": "pw"])
        let e = try CloudRequest.exportAccount(ep, token: "t")
        XCTAssertEqual(e.method, "GET")
        XCTAssertTrue(e.url.absoluteString.hasSuffix("/api/v1/account/export"))
        XCTAssertEqual(e.headers["Accept"], "application/zip")
        for s in [a, c, x, e] {
            XCTAssertEqual(s.headers["Authorization"], "Bearer t")
            XCTAssertNil(s.url.query)                                           // 密码和令牌都不在网址里
            XCTAssertFalse(s.url.absoluteString.contains("pw"))
        }
    }

    // MARK: 解析

    func testAccountWithoutClosing() throws {
        let a = try CloudParse.account(json(#"{"id":"u1","email":"a@example.com","role":"user","nickname":"小明"}"#))
        XCTAssertEqual(a, CloudAccountInfo(id: "u1", email: "a@example.com", role: "user", nickname: "小明", closing: nil))
        let n = try CloudParse.account(json(#"{"id":"u1","email":"a@example.com","role":"editor","nickname":null,"closing":null}"#))
        XCTAssertNil(n.nickname)
        XCTAssertNil(n.closing)
    }

    func testAccountWithClosing() throws {
        let a = try CloudParse.account(json(#"{"id":"u1","email":"a@example.com","role":"user","nickname":null,"closing":{"at":1795996800,"purge_at":1798588800,"by":"self"}}"#))
        XCTAssertEqual(a.closing?.purgeDay, "2026-12-30")
        XCTAssertEqual(a.closing?.by, .own)
        XCTAssertEqual(a.closing?.purgeAt, Date(timeIntervalSince1970: 1798588800))
        let b = try CloudParse.account(json(#"{"id":"u1","email":"a@example.com","role":"user","nickname":"x","closing":{"at":1,"purge_at":1798675199,"by":"admin"}}"#))
        XCTAssertEqual(b.closing?.by, .admin)
        XCTAssertEqual(b.closing?.purgeDay, "2026-12-30")             // 23:59:59 UTC 仍是这一天（不按本机时区）
        let c = try CloudParse.account(json(#"{"id":"u1","email":"a@example.com","role":"user","closing":{"purge_at":1798588800,"by":"somebody"}}"#))
        XCTAssertNil(c.closing?.by)                                   // 不认识的发起人不报错
    }

    func testAccountBadShapes() {
        for bad in ["", "[]", #"{"email":"a@example.com","role":"user"}"#, #"{"id":"u","email":"a","role":"user","closing":"x"}"#,
                    #"{"id":"u","email":"a","role":"user","closing":{"by":"self"}}"#,
                    #"{"id":"u","email":"a","role":"user","closing":{"purge_at":true}}"#] {
            XCTAssertThrowsError(try CloudParse.account(json(bad)), bad) { XCTAssertEqual($0 as? CloudError, .badResponse) }
        }
    }

    func testClosingStateReply() throws {
        let c = try CloudParse.closingState(json(#"{"closing":{"at":1795996800,"purge_at":1798588800,"by":"self"}}"#))
        XCTAssertEqual(c.purgeDay, "2026-12-30")
        XCTAssertThrowsError(try CloudParse.closingState(json(#"{"ok":true}"#)))
    }

    // MARK: 错误码文字

    func testErrorTexts() {
        func api(_ status: Int, _ code: String, retry: Int? = nil) -> CloudError { .api(status: status, code: code, message: "x", retryAfter: retry) }
        XCTAssertEqual(CloudAccountText.message(api(403, "wrong_password"), action: .close), "密码不对")
        XCTAssertEqual(CloudAccountText.message(api(403, "wrong_password"), action: .cancel), "密码不对")
        XCTAssertEqual(CloudAccountText.message(api(409, "last_admin"), action: .close), "你是最后一个管理员，不能注销")
        XCTAssertEqual(CloudAccountText.message(api(409, "already_closing"), action: .close), "账号已经在注销中")
        XCTAssertEqual(CloudAccountText.message(api(409, "not_closing"), action: .cancel), "账号没有在注销")
        XCTAssertEqual(CloudAccountText.message(api(409, "already_purging"), action: .cancel), "已经开始清除，不能取消了")
        XCTAssertEqual(CloudAccountText.message(api(409, "export_running"), action: .export), "已经有一个导出在跑")
        XCTAssertEqual(CloudAccountText.message(api(503, "export_busy"), action: .export), "服务器正忙，稍后再试")
        XCTAssertEqual(CloudAccountText.message(api(429, "rate_limited", retry: 3600), action: .export), "24 小时内最多导出 3 次，请稍后再试")
        XCTAssertEqual(CloudAccountText.message(api(429, "rate_limited", retry: 30), action: .close), "密码试得太多了，请 30 秒后再试")
        XCTAssertEqual(CloudAccountText.message(api(429, "rate_limited"), action: .cancel), "密码试得太多了，请稍后再试")
        XCTAssertEqual(CloudAccountText.message(api(503, "busy"), action: .close), "服务器正忙，过一会儿再试")          // 哈希闸门满了
        XCTAssertEqual(CloudAccountText.message(CloudError.network, action: .export), CloudError.network.text)
        // 改密码那句不受影响
        XCTAssertEqual(CloudText.byCode["wrong_password"], "旧密码不对")
        for t in CloudAccountText.byCode.values { XCTAssertFalse(t.isEmpty) }
    }

    // MARK: 状态机

    func testGateAllowList() {
        for (m, p) in [("GET", "/account"), ("GET", "/auth/session"), ("GET", "/account/export"),
                       ("POST", "/account/closing/cancel"), ("POST", "/auth/logout")] {
            XCTAssertTrue(CloudClosingRules.allows(method: m, path: p), "\(m) \(p)")
        }
        for (m, p) in [("POST", "/account/closing"), ("PUT", "/account"), ("PUT", "/account/nickname"), ("GET", "/latest"), ("GET", "/catalog"),
                       ("GET", "/private/tree"), ("POST", "/fetch/claim"), ("GET", "/account/social"), ("POST", "/account/export"),
                       ("GET", "/account/closing/cancel"), ("POST", "/auth/login")] {
            XCTAssertFalse(CloudClosingRules.allows(method: m, path: p), "\(m) \(p)")
        }
        XCTAssertEqual(CloudClosingRules.apiPath(of: URL(string: "https://cloud.example.com/api/v1/account/export?x=1")!), "/account/export")
    }

    func testForbiddenMessage() {
        XCTAssertEqual(CloudClosingRules.day(inMessage: "账号将于 2026-12-30 清除，可以导出数据或取消注销"), "2026-12-30")
        XCTAssertNil(CloudClosingRules.day(inMessage: "没有日期"))
        let e = CloudError.api(status: 403, code: "account_closing", message: "账号将于 2026-12-30 清除，可以导出数据或取消注销", retryAfter: nil)
        XCTAssertEqual(CloudClosingRules.closing(from: e)?.purgeDay, "2026-12-30")
        XCTAssertNil(CloudClosingRules.closing(from: .api(status: 403, code: "nickname_required", message: "", retryAfter: nil)))
        XCTAssertNil(CloudClosingRules.closing(from: .api(status: 409, code: "account_closing", message: "", retryAfter: nil)))   // 只认 403
    }

    func testTrackerEnterAndLeave() throws {
        var t = CloudClosingTracker()
        XCTAssertTrue(t.allows(method: "GET", path: "/latest"))                   // 正常账号什么都发
        // GET /account 没有 closing：没变化
        XCTAssertEqual(t.apply(account: nil), .none)
        XCTAssertNil(t.current)
        // 有 closing：进入
        let c = CloudClosing(purgeDay: "2026-12-30", purgeAt: Date(timeIntervalSince1970: 1798588800), by: .own)
        XCTAssertEqual(t.apply(account: c), .entered)
        XCTAssertEqual(t.current, c)
        XCTAssertFalse(t.allows(method: "GET", path: "/latest"))                  // 被拒的请求不发
        XCTAssertFalse(t.allows(method: "POST", path: "/account/closing"))
        XCTAssertTrue(t.allows(method: "GET", path: "/account"))                  // 白名单里的仍能发
        XCTAssertTrue(t.allows(method: "GET", path: "/auth/session"))
        XCTAssertTrue(t.allows(method: "GET", path: "/account/export"))
        XCTAssertTrue(t.allows(method: "POST", path: "/account/closing/cancel"))
        XCTAssertTrue(t.allows(method: "POST", path: "/auth/logout"))
        XCTAssertEqual(t.apply(account: c), .none)
        // 别的设备上取消了：GET /account 不带 closing，退出
        XCTAssertEqual(t.apply(account: nil), .left)
        XCTAssertNil(t.current)
        XCTAssertTrue(t.allows(method: "GET", path: "/latest"))
    }

    func testTrackerObserve403() {
        var t = CloudClosingTracker()
        let e = CloudError.api(status: 403, code: "account_closing", message: "账号将于 2026-12-30 清除，可以导出数据或取消注销", retryAfter: nil)
        XCTAssertFalse(t.observe(.api(status: 403, code: "nickname_required", message: "", retryAfter: nil)))
        XCTAssertNil(t.current)
        XCTAssertTrue(t.observe(e))
        XCTAssertEqual(t.current?.purgeDay, "2026-12-30")
        XCTAssertFalse(t.allows(method: "GET", path: "/catalog"))
        // 已有详细信息（GET /account 给的）不被 403 里的简略信息覆盖
        let full = CloudClosing(purgeDay: "2026-12-30", purgeAt: Date(timeIntervalSince1970: 1798588800), by: .admin)
        XCTAssertEqual(t.apply(account: full), .updated)
        XCTAssertTrue(t.observe(e))
        XCTAssertEqual(t.current, full)
        // 取消成功
        t.cancelled()
        XCTAssertNil(t.current)
        XCTAssertTrue(t.allows(method: "GET", path: "/catalog"))
        // 申请成功
        t.requested(full)
        XCTAssertEqual(t.current, full)
        // 退出登录
        t.reset()
        XCTAssertNil(t.current)
    }

    // MARK: 导出文件名

    func testSuggestedName() {
        XCTAssertEqual(CloudDownloadName.suggested(now: Date(timeIntervalSince1970: 1797069600)), "spark-export-20261212.zip")
    }

    func testDownloadNameParse() {
        XCTAssertEqual(CloudDownloadName.parse(#"attachment; filename="spark-export-20261212.zip""#), "spark-export-20261212.zip")
        XCTAssertEqual(CloudDownloadName.parse("attachment; filename=spark-export-20261212.zip"), "spark-export-20261212.zip")
        XCTAssertEqual(CloudDownloadName.parse(#"Attachment ; FileName = "a b.zip" ; size=1"#), "a b.zip")
        XCTAssertEqual(CloudDownloadName.parse(#"attachment; filename="a;b.zip""#), "a;b.zip")                       // 引号里的分号
        XCTAssertEqual(CloudDownloadName.parse(#"attachment; filename="a\"b.zip""#), #"a"b.zip"#)                    // 转义的引号
        // 中文：filename* 优先，百分号编码
        XCTAssertEqual(CloudDownloadName.parse("attachment; filename=\"export.zip\"; filename*=UTF-8''%E5%AF%BC%E5%87%BA.zip"), "导出.zip")
        XCTAssertEqual(CloudDownloadName.parse("attachment; filename*=utf-8''%E5%AF%BC%E5%87%BA%2001.zip"), "导出 01.zip")
        XCTAssertEqual(CloudDownloadName.parse(#"attachment; filename="导出我的数据.zip""#), "导出我的数据.zip")
        // 缺失、空、没有 filename
        XCTAssertEqual(CloudDownloadName.parse(nil), "spark-export.zip")
        XCTAssertEqual(CloudDownloadName.parse(""), "spark-export.zip")
        XCTAssertEqual(CloudDownloadName.parse("attachment"), "spark-export.zip")
        XCTAssertEqual(CloudDownloadName.parse(#"attachment; filename="""#), "spark-export.zip")
        XCTAssertEqual(CloudDownloadName.parse("attachment; filename*=latin1''x.zip"), "spark-export.zip")             // 不认识的编码
        // 不带目录，不能跳出保存位置
        XCTAssertEqual(CloudDownloadName.parse(#"attachment; filename="../../etc/passwd""#), "passwd")
        XCTAssertEqual(CloudDownloadName.parse(#"attachment; filename=..\..\x.zip"#), "x.zip")
        XCTAssertEqual(CloudDownloadName.parse(#"attachment; filename="..""#), "spark-export.zip")
        XCTAssertEqual(CloudDownloadName.parse(#"attachment; filename="/""#), "spark-export.zip")
        XCTAssertEqual(CloudDownloadName.parse("attachment; filename=\"a\u{0}b\n.zip\""), "ab.zip")                    // 控制字符
        XCTAssertLessThanOrEqual(CloudDownloadName.parse("attachment; filename=\"" + String(repeating: "字", count: 500) + ".zip\"").utf8.count, 300)
    }

    // MARK: 文案和按钮状态

    func testCloseNoticeWords() {
        let all = CloudAccountLogic.closeNotice.joined() + CloudAccountLogic.exportAdvice
        XCTAssertTrue(all.contains("30 天"))
        XCTAssertTrue(all.contains("无法恢复"))
        XCTAssertTrue(all.contains("先导出"))
        XCTAssertTrue(CloudAccountLogic.closeNotice.joined().contains("导出"))            // 期间可导出
        XCTAssertTrue(CloudAccountLogic.closeNotice.joined().contains("取消注销"))        // 期间可取消
        XCTAssertEqual(CloudAccountLogic.closeButton, "申请注销")
        XCTAssertTrue(CloudAccountLogic.confirmMessage.contains("30 天"))
        XCTAssertTrue(CloudAccountLogic.confirmMessage.contains("无法恢复"))
        for l in CloudAccountLogic.closeNotice + [CloudAccountLogic.exportAdvice, CloudAccountLogic.confirmMessage] { XCTAssertLessThanOrEqual(l.count, 40) }
    }

    func testClosingPageLines() {
        let own = CloudAccountLogic.closingLines(CloudClosing(purgeDay: "2026-12-30", by: .own))
        XCTAssertTrue(own[0].contains("2026-12-30"))
        XCTAssertTrue(own[0].contains("无法恢复"))
        XCTAssertFalse(own.joined().contains("管理员"))
        let admin = CloudAccountLogic.closingLines(CloudClosing(purgeDay: "2026-12-30", by: .admin))
        XCTAssertTrue(admin.joined().contains("管理员"))
        XCTAssertTrue(CloudAccountLogic.closingLines(CloudClosing(purgeDay: "")).joined().contains("无法恢复"))      // 只知道在注销、不知道日期
        XCTAssertTrue(own.joined().contains("导出") && own.joined().contains("取消注销"))
    }

    func testMenuState() {
        XCTAssertEqual(CloudAccountLogic.menu(loggedIn: true, closing: false, exporting: false), .init(export: true, close: true, cancel: false, others: true))
        XCTAssertEqual(CloudAccountLogic.menu(loggedIn: true, closing: true, exporting: false), .init(export: true, close: false, cancel: true, others: false))
        XCTAssertEqual(CloudAccountLogic.menu(loggedIn: true, closing: false, exporting: true), .init(export: false, close: true, cancel: false, others: true))
        XCTAssertEqual(CloudAccountLogic.menu(loggedIn: false, closing: false, exporting: false), .init(export: false, close: false, cancel: false, others: false))
    }

    func testPasswordForm() {
        var f = CloudAccountLogic.PasswordForm()
        XCTAssertFalse(f.canSubmit)
        XCTAssertFalse(f.begin())
        f.password = "pw"
        XCTAssertTrue(f.canSubmit)
        XCTAssertTrue(f.begin())
        XCTAssertTrue(f.busy)
        XCTAssertFalse(f.canSubmit)                     // 提交中不能再点
        XCTAssertFalse(f.begin())
        f.finish(error: "密码不对")
        XCTAssertEqual(f.password, "")                  // 失败也清空
        XCTAssertEqual(f.error, "密码不对")
        XCTAssertFalse(f.busy)
    }

    func testProgressText() {
        XCTAssertEqual(CloudAccountLogic.progressText(bytes: 0), "正在向服务器要数据…")
        XCTAssertTrue(CloudAccountLogic.progressText(bytes: 5_000_000).hasPrefix("已下载 "))
        XCTAssertTrue(CloudAccountLogic.ExportState.downloading(bytes: 1).running)
        XCTAssertTrue(CloudAccountLogic.ExportState.choosing.running)
        XCTAssertFalse(CloudAccountLogic.ExportState.choosing.sheetShown)
        XCTAssertTrue(CloudAccountLogic.ExportState.failed("x").sheetShown)
        XCTAssertFalse(CloudAccountLogic.ExportState.idle.sheetShown)
    }
}

// MARK: 界面流程

@MainActor
final class CloudAccountFlowTests: XCTestCase {
    final class FakeBackend: CloudAccountBackend {
        var closeResult: Result<CloudClosing, Error> = .success(CloudClosing(purgeDay: "2026-12-30"))
        var cancelResult: Result<Void, Error> = .success(())
        var exportResult: Result<CloudDownload, Error> = .success(CloudDownload(file: URL(fileURLWithPath: "/tmp/x.zip"), filename: "x.zip"))
        var exportSteps: [Int64] = []
        var exportGate: CheckedContinuation<Void, Never>?
        var holdExport = false
        private(set) var passwords: [String] = []
        private(set) var exportCalls = 0
        func requestClosing(password: String) async throws -> CloudClosing { passwords.append(password); return try closeResult.get() }
        func cancelClosing(password: String) async throws { passwords.append(password); try cancelResult.get() }
        func export(progress: @escaping @Sendable (Int64) -> Void) async throws -> CloudDownload {
            exportCalls += 1
            for n in exportSteps { progress(n) }
            if holdExport {
                await withCheckedContinuation { exportGate = $0 }
                // 取消时下载刚好完成：文件已经返回（真实的下载取消了会抛 CancellationError）
            }
            return try exportResult.get()
        }
    }

    final class FakeDestination: ExportDestination {
        var chosen: URL? = URL(fileURLWithPath: "/tmp/save/导出.zip")
        var placeError: Error?
        private(set) var suggestions: [String] = []
        private(set) var placed: [(URL, URL)] = []
        private(set) var discarded: [URL] = []
        private(set) var revealed: [URL] = []
        func chooseDestination(suggested: String) async -> URL? { suggestions.append(suggested); return chosen }
        func place(_ temp: URL, at dest: URL) throws { if let placeError { throw placeError }; placed.append((temp, dest)) }
        func discard(_ temp: URL) { discarded.append(temp) }
        func reveal(_ dest: URL) { revealed.append(dest) }
    }

    private func make() -> (CloudAccountModel, FakeBackend, FakeDestination) {
        let b = FakeBackend(), d = FakeDestination()
        return (CloudAccountModel(backend: b, destination: d), b, d)
    }

    // 注销

    func testCloseNeedsPasswordThenConfirm() async {
        let (m, b, _) = make()
        m.openClose()
        XCTAssertTrue(m.showClose)
        m.askCloseConfirm()
        XCTAssertFalse(m.showCloseConfirm)               // 没有密码：不弹确认框
        m.closeForm.password = "secret"
        m.askCloseConfirm()
        XCTAssertTrue(m.showCloseConfirm)                // 先点按钮再弹确认框，还没提交
        XCTAssertEqual(b.passwords, [])
        await m.submitClose()
        XCTAssertEqual(b.passwords, ["secret"])
        XCTAssertFalse(m.showClose)
        XCTAssertEqual(m.closeForm.password, "")         // 密码清空
        XCTAssertNil(m.closeForm.error)
    }

    func testCloseWrongPasswordKeepsSheet() async {
        let (m, b, _) = make()
        b.closeResult = .failure(CloudFormError("密码不对"))
        m.openClose()
        m.closeForm.password = "bad"
        await m.submitClose()
        XCTAssertTrue(m.showClose)
        XCTAssertEqual(m.closeForm.error, "密码不对")
        XCTAssertEqual(m.closeForm.password, "")         // 失败也清空
        XCTAssertFalse(m.closeForm.busy)
    }

    func testCloseCancelledClosesSheetSilently() async {
        let (m, b, _) = make()
        b.closeResult = .failure(CancellationError())    // 账号已在注销中（403 account_closing 被记下）或会话变了
        m.openClose()
        m.closeForm.password = "pw"
        await m.submitClose()
        XCTAssertFalse(m.showClose)
        XCTAssertNil(m.closeForm.error)
    }

    func testOpenCloseResetsOldForm() {
        let (m, _, _) = make()
        m.closeForm.password = "old"; m.closeForm.error = "旧的错"
        m.openClose()
        XCTAssertEqual(m.closeForm, CloudAccountLogic.PasswordForm())
    }

    // 取消注销

    func testCancelFlow() async {
        let (m, b, _) = make()
        m.openCancel()
        XCTAssertTrue(m.showCancel)
        await m.submitCancel()                            // 没密码：不发
        XCTAssertEqual(b.passwords, [])
        m.cancelForm.password = "pw"
        b.cancelResult = .failure(CloudFormError("已经开始清除，不能取消了"))
        await m.submitCancel()
        XCTAssertTrue(m.showCancel)
        XCTAssertEqual(m.cancelForm.error, "已经开始清除，不能取消了")
        m.cancelForm.password = "pw2"
        b.cancelResult = .success(())
        await m.submitCancel()
        XCTAssertEqual(b.passwords, ["pw", "pw2"])
        XCTAssertFalse(m.showCancel)
        XCTAssertEqual(m.cancelForm.password, "")
    }

    // 导出

    func testExportSuccess() async {
        let (m, b, d) = make()
        b.exportSteps = [10, 20]
        await m.runExport()
        XCTAssertEqual(d.suggestions.count, 1)
        XCTAssertTrue(d.suggestions[0].hasPrefix("spark-export-") && d.suggestions[0].hasSuffix(".zip"))
        XCTAssertEqual(d.placed.count, 1)
        XCTAssertEqual(d.placed[0].0.path, "/tmp/x.zip")
        XCTAssertEqual(d.placed[0].1, d.chosen)
        XCTAssertEqual(d.revealed, [d.chosen!])           // 完成后在访达里显示
        XCTAssertEqual(m.export, .done(name: "导出.zip"))
        m.dismissExport()
        XCTAssertEqual(m.export, .idle)
    }

    func testExportPanelCancelledSendsNothing() async {
        let (m, b, d) = make()
        d.chosen = nil
        await m.runExport()
        XCTAssertEqual(b.exportCalls, 0)                  // 没选位置：不请求，不占服务端的次数
        XCTAssertEqual(m.export, .idle)
    }

    func testExportServerErrors() async {
        for text in ["已经有一个导出在跑", "服务器正忙，稍后再试", "24 小时内最多导出 3 次，请稍后再试"] {
            let (m, b, d) = make()
            b.exportResult = .failure(CloudFormError(text))
            await m.runExport()
            XCTAssertEqual(m.export, .failed(text))
            XCTAssertTrue(d.placed.isEmpty)
            XCTAssertTrue(m.export.sheetShown)
        }
    }

    func testExportPlaceFailureDiscardsTemp() async {
        let (m, _, d) = make()
        d.placeError = CocoaError(.fileWriteNoPermission)
        await m.runExport()
        XCTAssertEqual(d.discarded.map(\.path), ["/tmp/x.zip"])
        XCTAssertTrue(d.revealed.isEmpty)
        if case .failed = m.export {} else { XCTFail("应该是失败") }
    }

    func testExportCancelDuringDownload() async {
        let (m, b, d) = make()
        b.holdExport = true
        m.startExport()
        for _ in 0..<50 where b.exportGate == nil { try? await Task.sleep(nanoseconds: 20_000_000) }
        XCTAssertNotNil(b.exportGate)
        XCTAssertEqual(m.export, .downloading(bytes: 0))
        XCTAssertTrue(m.exporting)
        m.startExport()                                   // 下载中再点：不开第二个
        XCTAssertEqual(b.exportCalls, 1)
        m.cancelExport()
        XCTAssertEqual(m.export, .idle)
        b.exportGate?.resume()
        try? await Task.sleep(nanoseconds: 100_000_000)
        XCTAssertEqual(m.export, .idle)                   // 旧任务收尾不改状态
        XCTAssertTrue(d.placed.isEmpty)
        XCTAssertEqual(d.discarded.map(\.path), ["/tmp/x.zip"])      // 下载好的临时文件被删
    }

    func testSessionChangedClearsEverything() {
        let (m, _, _) = make()
        m.openClose(); m.closeForm.password = "pw"; m.showCloseConfirm = true
        m.openCancel(); m.cancelForm.password = "pw"
        m.sessionChanged()
        XCTAssertFalse(m.showClose || m.showCloseConfirm || m.showCancel)
        XCTAssertEqual(m.closeForm.password, "")
        XCTAssertEqual(m.cancelForm.password, "")
    }
}
