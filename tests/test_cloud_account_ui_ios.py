"""手机云端账号界面：导出我的数据、注销账号、取消注销、注销中页（apps/mobile-ios/Spark/CloudAccountRules.swift、CloudAccountViews.swift、CloudViews.swift）。

- 纯逻辑（CloudAccountRules）：swiftc 编出探针，对着 Shared/CloudCore.swift 跑：日期显示、注销中页的话、设置里哪些行显示、
  密码表单（空密码不能点、成败都清空）、导出状态对应的按钮。
- 静态：云端页进页先问 GET /account、注销中整页换掉、设置里有三行入口、密码框只收英文字符、临时文件放临时目录并删、
  日志和存盘里没有密码、按钮不小于 44 pt。
界面本身未在模拟器里看过。不联网。
"""

import re
import sys
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

from swift_probe import build, needs_swiftc, swift_src  # noqa: E402

RULES = swift_src("Spark/CloudAccountRules.swift")
VIEWS = swift_src("Spark/CloudAccountViews.swift")
CLOUD = swift_src("Spark/CloudViews.swift")

MAIN = r'''
import Foundation
struct Req: Decodable {
    var days: [String]
    var closings: [C]
    struct C: Decodable { var day: String; var by: String? }
}
let req = try! JSONDecoder().decode(Req.self, from: FileHandle.standardInput.readDataToEndOfFile())
typealias R = CloudAccountRules
var out: [String: Any] = [:]
out["days"] = req.days.map { R.dayText($0) }
out["lines"] = req.closings.map { c in
    R.closingLines(CloudClosing(purgeDay: c.day, purgeAt: nil, by: c.by.flatMap(CloudClosing.Starter.init(rawValue:))))
}
func rows(_ r: R.Rows) -> [Bool] { [r.export, r.close, r.cancel, r.others] }
out["rowsNormal"] = rows(R.rows(loggedIn: true, closing: false, exporting: false))
out["rowsClosing"] = rows(R.rows(loggedIn: true, closing: true, exporting: false))
out["rowsOut"] = rows(R.rows(loggedIn: false, closing: false, exporting: false))
var f = R.PasswordForm()
var form: [String: Any] = [:]
form["emptyCan"] = f.canSubmit
form["emptyBegin"] = f.begin()
f.password = "pw"
form["can"] = f.canSubmit
form["begin"] = f.begin()
form["busyCan"] = f.canSubmit
form["busyBegin2"] = f.begin()
f.finish(error: "密码不对")
form["afterPw"] = f.password
form["afterErr"] = f.error ?? ""
form["afterBusy"] = f.busy
f.password = "x"
_ = f.begin()
f.finish(error: nil)
form["okPw"] = f.password
form["okErr"] = f.error == nil
out["form"] = form
func names(_ s: R.ExportState) -> [String] { R.exportButtons(s).map { "\($0)" } }
out["btnIdle"] = names(.idle)
out["btnDown"] = names(.downloading(bytes: 5))
out["btnDone"] = names(.done(name: "a.zip"))
out["btnFail"] = names(.failed("x"))
out["running"] = [R.ExportState.idle.running, R.ExportState.downloading(bytes: 0).running, R.ExportState.done(name: "a").running]
out["p0"] = R.progressText(bytes: 0)
out["p1"] = R.progressText(bytes: 1_500_000)
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
'''


def probe():
    return build("cloud_account_ui", ["Shared/CloudCore.swift", "Spark/CloudAccountRules.swift"], MAIN)


def run(days=(), closings=()):
    return probe().run({"days": list(days), "closings": list(closings)})


def code_only(src):
    return "\n".join(re.sub(r"//.*$", "", ln) for ln in src.splitlines())


# ---------------------------------------------------------------- 纯逻辑

@needs_swiftc
def test_清除日显示_格式不对原样给():
    r = run(days=["2027-01-11", "2026-12-31", "", "2027-1-1", "abc", "2027-13-01"])
    assert r["days"] == ["2027年1月11日", "2026年12月31日", "", "2027-1-1", "abc", "2027-13-01"]


@needs_swiftc
def test_注销中页的话_有日期_没日期_管理员发起():
    r = run(closings=[{"day": "2027-01-11"}, {"day": ""}, {"day": "2027-01-11", "by": "admin"}, {"day": "2027-01-11", "by": "self"}])
    own, nodate, admin, self_ = r["lines"]
    assert own[0] == "账号将于 2027年1月11日 清除，清除后无法恢复。" and len(own) == 2
    assert "清除后无法恢复" in nodate[0] and "年" not in nodate[0]
    assert "这次注销由管理员发起。" in admin and len(admin) == 3
    assert self_ == own
    assert all("导出我的数据" in x[-1] and "取消注销" in x[-1] for x in r["lines"])


@needs_swiftc
def test_设置里的行_注销中不显示会发请求的行():
    r = run()
    assert r["rowsNormal"] == [True, True, False, True]
    assert r["rowsClosing"] == [True, False, True, False]
    assert r["rowsOut"] == [False, False, False, False]


@needs_swiftc
def test_密码表单_空密码不能点_成败都清空_忙时不能再点():
    f = run()["form"]
    assert f["emptyCan"] is False and f["emptyBegin"] is False
    assert f["can"] is True and f["begin"] is True
    assert f["busyCan"] is False and f["busyBegin2"] is False
    assert f["afterPw"] == "" and f["afterErr"] == "密码不对" and f["afterBusy"] is False
    assert f["okPw"] == "" and f["okErr"] is True


@needs_swiftc
def test_导出状态对应的按钮():
    r = run()
    assert r["btnIdle"] == []
    assert r["btnDown"] == ["cancel"]
    assert r["btnDone"] == ["share", "done"]
    assert r["btnFail"] == ["retry", "close"]
    assert r["running"] == [False, True, False]
    assert r["p0"] == "正在向服务器要数据…" and r["p1"].startswith("已下载 ")


def test_三点说明_和规格一致():
    for need in ("30 天后", "导出我的数据", "取消注销", "无法恢复"):
        assert need in "".join(re.findall(r'"([^"]*)"', RULES[RULES.index("static let closeNotice"):RULES.index("static let exportAdvice")])), need
    assert "确定注销账号？" in RULES and "申请注销" in RULES and "确认注销" in RULES


# ---------------------------------------------------------------- 静态

def test_设置里有三行入口_叫法统一():
    assert "action(CloudAccountRules.exportTitle)" in CLOUD
    assert "action(CloudAccountRules.closeTitle, destructive: true)" in CLOUD
    assert "action(CloudAccountRules.cancelTitle)" in CLOUD
    assert 'exportTitle = "导出我的数据"' in RULES and 'closeTitle = "注销账号"' in RULES and 'cancelTitle = "取消注销"' in RULES
    # 注销中：昵称和「计入 N 人划过」不显示
    assert "rows.others && session.nickname" in CLOUD and "rows.others && session.nickname != .unsupported { CloudSocialRow() }" in CLOUD


def test_云端页_注销中整页换掉_进页先问一次():
    body = CLOUD[CLOUD.index("struct CloudView: View"):CLOUD.index("private var content: some View")]
    assert "session.closing != nil" in body and "CloudClosingPage()" in body
    assert "CloudAccountGate.shared.pending" in body and "CloudAccountGate.shared.check()" in body
    # 门：问 GET /account，失败也放行，取消的任务不记已问
    gate = VIEWS[VIEWS.index("final class CloudAccountGate"):VIEWS.index("// MARK: 导出")]
    assert "CloudAccountAPI.info()" in gate and "try?" in gate and "Task.isCancelled" in gate


def test_注销中页_三个按钮_取消要密码():
    page = VIEWS[VIEWS.index("struct CloudClosingPage"):]
    assert "CloudAccountRules.exportTitle" in page and "CloudAccountRules.cancelTitle" in page and "退出登录" in page
    assert "CloudExportSheet()" in page and "CloudPasswordSheet(mode: .cancel)" in page
    assert "readableColumn()" in page
    assert "session.logout()" in page
    # 注销中页自己不发别的请求
    assert "CloudStore" not in page and "CloudMine" not in page


def test_注销表单_两次确认_密码框只收英文字符():
    sheet = VIEWS[VIEWS.index("struct CloudPasswordSheet"):VIEWS.index("struct CloudClosingPage")]
    assert "SecureField" in sheet and "asciiCapable" in sheet and "PasswordGuard" in sheet and "PasswordInput.rejectMessage" in sheet
    assert "confirmationDialog(CloudAccountRules.confirmTitle" in sheet and "CloudAccountRules.confirmButton" in sheet
    assert "requestClosing(password:" in sheet and "cancelClosing(password:" in sheet
    # 申请注销那个按钮只是打开确认框，发请求在确认框里
    assert "if mode == .close { confirm = true } else { Task { await submit() } }" in sheet
    # 成败都清空密码
    assert sheet.count("form.finish(") >= 3


def test_导出_只放临时目录_分享完删_关页取消():
    assert "temporaryDirectory" in VIEWS
    assert "removeItem" in VIEWS
    assert "completionWithItemsHandler" in VIEWS
    sheet = VIEWS[VIEWS.index("struct CloudExportSheet"):VIEWS.index("// MARK: 注销账号、取消注销")]
    assert ".onDisappear { model.cancel() }" in sheet
    assert "model.shared()" in sheet
    assert "CloudAccountAPI.export" in VIEWS
    # 不写进笔记库、不进缓存目录
    code = code_only(VIEWS)
    for bad in ("cachesDirectory", "documentDirectory", "applicationSupportDirectory", "Vault", "UserDefaults", "Keychain"):
        assert bad not in code, bad


def test_不写日志_不存密码():
    code = code_only(RULES) + code_only(VIEWS)
    for bad in ("print(", "NSLog", "os_log", "Logger", "UserDefaults", "AppStorage", "Keychain"):
        assert bad not in code, bad


def test_触控和读屏_按钮不小于44_没有只有图标的按钮():
    code = code_only(VIEWS)
    assert "minHeight: 44" in code
    # 每个 Button 的标题都是文字；这里没有 Image 当按钮内容
    assert "Image(" not in code
    assert "minHeight: 44" in code.split("struct CloudPasswordSheet")[1]


def test_没有改共用层和旧测试用的文件():
    # 新文件只在 Spark/ 下，不新增 Shared 文件
    assert not (ROOT / "apps/mobile-ios/Shared/CloudAccountViews.swift").exists()
    assert "CloudAccountAPI" in swift_src("Shared/CloudClient.swift")
