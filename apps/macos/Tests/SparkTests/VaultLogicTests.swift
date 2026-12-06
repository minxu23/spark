import XCTest
@testable import Spark

final class VaultLogicTests: XCTestCase {
    func testCheckNewPassword() {
        XCTAssertEqual(VaultLogic.checkNewPassword("", again: ""), "密码不能为空")
        XCTAssertEqual(VaultLogic.checkNewPassword("abc", again: "abd"), "两次输入的密码不一样")
        XCTAssertEqual(VaultLogic.checkNewPassword(String(repeating: "x", count: 1025), again: ""), "密码太长")
        // 按码点数：1024 个「é」（e + 组合重音，NFC 后 1024 个码点、原文 2048 个）超长
        let decomposed = String(repeating: "e\u{0301}", count: 1024)
        XCTAssertEqual(VaultLogic.checkNewPassword(decomposed, again: decomposed), "密码太长")
        // 只有 NFC 那一半能挡住：U+0958 原文 600 个码点，NFC 后拆成 2 个（1200）
        let grows = String(repeating: "\u{0958}", count: 600)
        XCTAssertLessThanOrEqual(grows.unicodeScalars.count, 1024)
        XCTAssertGreaterThan(grows.precomposedStringWithCanonicalMapping.unicodeScalars.count, 1024)
        XCTAssertEqual(VaultLogic.checkNewPassword(grows, again: grows), "密码太长")
        let ok = String(repeating: "密", count: 1024)
        XCTAssertNil(VaultLogic.checkNewPassword(ok, again: ok))
        XCTAssertNil(VaultLogic.checkNewPassword("对的密码", again: "对的密码"))
    }

    private func reply(_ json: String, _ status: Int?) -> VaultLogic.Reply {
        VaultLogic.reply(data: status == nil ? nil : Data(json.utf8), status: status).0
    }

    func testReply() {
        XCTAssertEqual(reply(#"{"ok": true, "locked": false}"#, 200), VaultLogic.Reply(ok: true))
        // 锁着：带 locked，界面弹解锁框；文案照原样，不显示状态码
        let locked = reply(#"{"error": "保险箱已锁，先解锁", "locked": true}"#, 423)
        XCTAssertEqual(locked.error, "保险箱已锁，先解锁")
        XCTAssertTrue(locked.locked)
        XCTAssertFalse(locked.ok)
        let retry = reply(#"{"error": "密码输错次数太多，30 秒后再试", "retry_after": 30}"#, 429)
        XCTAssertEqual(retry.retryAfter, 30)
        XCTAssertTrue(reply(#"{"error": "x", "need_confirm": true}"#, 400).needConfirm)
        // 没有 error 字段、不是 JSON：给一句说下一步的话，不带状态码
        let bare = reply("<html>", 500)
        XCTAssertFalse(bare.ok)
        XCTAssertFalse(bare.error!.contains("500"))
        XCTAssertTrue(reply("", nil).error!.hasPrefix("连不上 Spark 服务"))
        // 回包是 2xx 但带 error：也算出错
        XCTAssertFalse(reply(#"{"error": "这篇不用翻译"}"#, 200).ok)
    }

    func testHints() {
        XCTAssertEqual(VaultLogic.kindTitle("clip"), "剪藏")
        XCTAssertEqual(VaultLogic.kindTitle("paper"), "论文")
        XCTAssertEqual(VaultLogic.kindTitle("feed"), "信息文章")
        XCTAssertNil(VaultLogic.lockHint(nil))
        XCTAssertEqual(VaultLogic.lockHint(30), "不到 1 分钟后自动锁")
        XCTAssertEqual(VaultLogic.lockHint(600), "约 10 分钟后自动锁")
        XCTAssertEqual(VaultLogic.lockHint(61), "约 2 分钟后自动锁")
        XCTAssertEqual(VaultLogic.retryHint(45), "45 秒后再试")
        XCTAssertEqual(VaultLogic.retryHint(125), "2 分 5 秒后再试")
    }

    func testVaultPlaceRoundTrips() {
        XCTAssertEqual(Place(key: Place.vault.key), .vault)
        XCTAssertTrue(Place.vault.isWideStage)
        XCTAssertFalse(Place.vault.isDirectory)
        XCTAssertFalse(Place.latest.isWideStage)
        XCTAssertTrue(Place.directory(.track).isWideStage)
    }

    func testFieldDiagnosisNoSecrets() {
        let d = VaultLogic.fieldDiagnosis("abc12345", bulkMax: 1)
        XCTAssertTrue(d.contains("8 个字符"))
        XCTAssertFalse(d.contains("abc12345"))
        XCTAssertFalse(d.contains("一下子"))
        XCTAssertTrue(VaultLogic.fieldDiagnosis("xx", bulkMax: 12).contains("一下子多了 12 个字符"))
        XCTAssertTrue(VaultLogic.fieldDiagnosis(" ab", bulkMax: 1).contains("开头或结尾有空格"))
        XCTAssertTrue(VaultLogic.fieldDiagnosis("ab，", bulkMax: 1).contains("有 1 个不是英文键盘的字符"))
        XCTAssertTrue(VaultLogic.fieldDiagnosis("é", bulkMax: 1).contains("1 个字符"))
    }

    func testPasswordInputAcceptsOnlyEnglishKeyboard() {
        XCTAssertTrue(PasswordInput.accepts(""))
        XCTAssertTrue(PasswordInput.accepts("abcXYZ019 !@#$%^&*()_+-=[]{};':\",./<>?`~|\\"))
        XCTAssertFalse(PasswordInput.accepts("，"))       // 全角逗号
        XCTAssertFalse(PasswordInput.accepts("ｂ"))       // 全角字母
        XCTAssertFalse(PasswordInput.accepts("ab中"))     // 粘贴里混一个也整段不收
        XCTAssertFalse(PasswordInput.accepts("é"))
        XCTAssertFalse(PasswordInput.accepts("a\tb"))     // 控制字符
        XCTAssertFalse(PasswordInput.accepts("a\nb"))
        XCTAssertFalse(PasswordInput.accepts("\u{3000}")) // 全角空格
        XCTAssertFalse(PasswordInput.rejectedHint.isEmpty)
    }
}
