"""手机、Mac 共用的账号客户端（导出我的数据、注销账号、取消注销）和 Mac 界面接线。M7，v0.7 批 7b、7c。

规格：docs/云端规格/v0.7-社交与数据主权.md 第四、五节；服务端 cloud/api/export.py、cloud/api/closing.py、cloud/accounts/closing.py、cloud/api/app.py。
- 静态：路径、方法、字段名、错误码、注销中白名单跟服务端逐个对上；服务端改名后这里先红。
- 对照：起真实服务端（夹具同 tests/test_cloud_closing.py），录下返回体交给 swiftc 编出来的探针解析；Swift 拼的请求原样打给真实服务端。
- 下载到文件：对着本机回环小服务器跑 apps/macos/Tests/SparkTests/CloudDownloadLoopbackTests.swift（没有 swift 时跳过）。
行为细节（状态机、文件名解析、界面流程）在 apps/macos/Tests/SparkTests/CloudAccountTests.swift（swift test）。
不联外网。
"""

import http.server
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time

import pytest

os.environ.setdefault("SPARK_NO_BROWSER", "1")

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from swift_probe import build, decl, needs_swiftc, swift_src  # noqa: E402
from tests.test_cloud_api_catalog import PW  # noqa: E402
from tests.test_cloud_closing import A, ADMIN, _close, _fast_hash, env  # noqa: E402,F401

MAC = ROOT / "apps" / "macos" / "Sources" / "Spark"
CORE = swift_src("Shared/CloudCore.swift")
CLIENT = swift_src("Shared/CloudClient.swift")
HTTP = swift_src("Shared/CloudHTTP.swift")
CLOSING_PY = (ROOT / "cloud" / "api" / "closing.py").read_text(encoding="utf-8")
ACCT_PY = (ROOT / "cloud" / "accounts" / "closing.py").read_text(encoding="utf-8")
EXPORT_PY = (ROOT / "cloud" / "api" / "export.py").read_text(encoding="utf-8")
APP_PY = (ROOT / "cloud" / "api" / "app.py").read_text(encoding="utf-8")


def mac(name: str) -> str:
    return (MAC / name).read_text(encoding="utf-8")


def code_only(src: str) -> str:
    """去掉整行注释和行尾注释（够用：这些文件里字符串没有 //）。"""
    return "\n".join(l.split("//")[0] for l in src.split("\n") if not l.strip().startswith("//"))


NEW_MAC = ["CloudAccountLogic.swift", "CloudAccountModel.swift", "CloudAccountView.swift"]


# ---------------------------------------------------------------- 静态

def test_静态_路径方法和请求体_跟服务端路由一致():
    routes = set(re.findall(r'@bp\.route\("([^"]+)", methods=\["([A-Z]+)"\]', CLOSING_PY + EXPORT_PY))
    assert {("/account", "GET"), ("/account/closing", "POST"), ("/account/closing/cancel", "POST"), ("/account/export", "GET")} <= routes
    assert 'method: "GET", path: "/account", token: token' in decl(CORE, "static func account(")
    close = decl(CORE, "static func closeAccount(")
    assert 'method: "POST", path: "/account/closing", token: token, json: ["password": password]' in close
    cancel = decl(CORE, "static func cancelClosing(")
    assert 'method: "POST", path: "/account/closing/cancel", token: token, json: ["password": password]' in cancel
    assert CLOSING_PY.count('_body("password")') == 2
    export = decl(CORE, "static func exportAccount(")
    assert 'method: "GET", path: "/account/export"' in export and 'accept: "application/zip"' in export
    # 密码不进网址：这几个请求都不带 query
    for d in (close, cancel, export):
        assert "query:" not in d


def test_静态_返回体字段名_跟服务端一致():
    assert '"at": ' in ACCT_PY and '"purge_at": ' in ACCT_PY and '"by": "self" if' in ACCT_PY
    parse = decl(CORE, "private static func closingObject(")
    assert 'x["purge_at"]' in parse and 'x["by"]' in parse
    assert 'case own = "self", admin' in CORE
    acct = decl(CORE, "static func account(_ data: Data)")
    for k in ("id", "email", "role", "nickname", "closing"):
        assert f'o["{k}"]' in acct, k
        assert f'"{k}": ' in CLOSING_PY or f'out["{k}"]' in CLOSING_PY, k
    assert 'o["closing"]' in decl(CORE, "static func closingState(")
    assert 'jsonify({"closing": state})' in CLOSING_PY


def test_静态_服务端会回的错误码都有中文文字():
    codes = set(re.findall(r'_err\(\d+, "(\w+)"', ACCT_PY)) | set(re.findall(r'ApiError\(\d+, "(\w+)"', EXPORT_PY))
    codes |= {"account_closing"}
    assert {"wrong_password", "last_admin", "already_closing", "not_closing", "already_purging", "export_running", "export_busy"} <= codes
    table = decl(CORE, "enum CloudAccountText")
    generic = {"not_found"}            # 通用文案
    for code in sorted(codes - generic):
        assert f'"{code}":' in table, code
    assert "24 小时内最多导出 3 次" in table
    assert 'action == .export, status == 429' in table
    # 状态码：密码不对是 403（不是 401：401 会让客户端清登录）
    assert '_err(403, "wrong_password"' in ACCT_PY
    assert 'error_response(403, "account_closing"' in APP_PY


def test_静态_注销中白名单_跟服务端一致():
    m = re.search(r"CLOSING_ALLOWED = frozenset\(\{(.*?)\}\)", APP_PY, re.S)
    allowed = set(re.findall(r'"([\w.]+)"', m.group(1)))
    assert allowed == {"closing.get_account", "export.download", "closing.cancel_closing", "auth.logout", "auth.session"}
    rules = decl(CORE, "enum CloudClosingRules")
    for pair in ('("GET", "/account")', '("GET", "/auth/session")', '("GET", "/account/export")',
                 '("POST", "/account/closing/cancel")', '("POST", "/auth/logout")'):
        assert pair in rules, pair
    # 路由表对得上：白名单里的端点各自是哪条路由
    assert '@bp.route("/account", methods=["GET"]' in CLOSING_PY and "def get_account" in CLOSING_PY
    assert '@bp.route("/account/closing/cancel", methods=["POST"]' in CLOSING_PY and "def cancel_closing" in CLOSING_PY
    assert '@bp.route("/account/export", methods=["GET"]' in EXPORT_PY and "def download" in EXPORT_PY


def test_静态_会话里的注销状态_门和下载():
    session = decl(CLIENT, "final class CloudSession")
    assert "private(set) var closingTracker = CloudClosingTracker()" in session
    assert "var closing: CloudClosing? { closingTracker.current }" in session
    # 被拒的请求不发：门在 authed 和 authedDownload 里，发之前
    for fn in ("func authed(", "func authedDownload("):
        body = decl(session, fn)
        assert "try gate(spec)" in body and body.index("try gate(spec)") < body.index("CloudHTTP.")
    assert "closingTracker.observe(e)" in decl(session, "private func failure(")
    # 下载完时会话变了（退出、换服务器）：整个账号的 zip 不留在临时目录
    ad = decl(session, "func authedDownload(")
    assert "try? FileManager.default.removeItem(at: d.file)" in ad and ad.index("removeItem") < ad.index("throw CancellationError()")
    assert "CloudRace.guarded" not in ad
    # 注销中：后台补取字幕不领任务
    assert "CloudSession.shared.closing == nil" in mac("FetchWorker.swift")
    # 白名单请求不被门拦：门只问 tracker.allows
    assert "closingTracker.allows(method: spec.method" in decl(session, "private func gate(")
    # 退出、换服务器、登录过期、新登录都清状态
    assert decl(session, "private func clearAll(").count("closingTracker.reset()") == 1
    assert "closingTracker.reset()" in decl(session, "private func finishAuth(")
    # 密码不进日志、不进错误文字、不存盘
    api = decl(CLIENT, "enum CloudAccountAPI")
    for bad in ("print(", "NSLog", "os_log", "UserDefaults", "Logger("):
        assert bad not in api, bad
    assert "CloudFormError(CloudAccountText.message(e, action: action))" in api


def test_静态_下载到文件_不进内存_不落盘缓存_不跟随重定向():
    dl = HTTP[HTTP.index("static func download("):]
    assert "session.downloadTask(with: req)" in dl and "dataTask" not in dl
    assert "URLSessionConfiguration.ephemeral" in dl and "cfg.urlCache = nil" in dl and "cfg.httpCookieStorage = nil" in dl
    assert "try NetGate.check()" in dl and dl.index("NetGate.check()") < dl.index("URLRequest(")
    assert "try requireAllowedURL(spec)" in dl and dl.index("requireAllowedURL") < dl.index("URLRequest(")      # 只许 https（回环除外），同 send
    d = decl(HTTP, "final class CloudDownloader")
    assert "completionHandler(nil)" in d                                    # 不跟随重定向
    assert "didFinishDownloadingTo" in d and "moveItem" in d and "0o600" in d
    assert "readData(ofLength: 65_536)" in d                                # 错误体只读一小段
    for bad in ("print(", "NSLog", "os_log", "Logger("):
        assert bad not in d + dl, bad
    # 服务端的文件名头
    assert 'attachment; filename="spark-export-' in EXPORT_PY
    assert "Content-Disposition" in d


def test_静态_Mac界面接线():
    side = mac("SidebarView.swift")
    assert 'Button("导出我的数据…") { cloud.accountFlow.startExport() }' in side
    assert 'Button("注销账号…") { cloud.accountFlow.openClose() }' in side
    assert 'Button("取消注销…") { cloud.accountFlow.openCancel() }' in side
    view = mac("CloudView.swift")
    assert ".modifier(CloudAccountDialogs(flow: cloud.accountFlow))" in view
    assert "case .content where session.closing != nil:" in view and "CloudClosingPage(model: model, closing: c)" in view
    # 问过 GET /account 才显示内容：注销中的账号别的请求都会被拒
    assert "case .content where model.accountCheckedGeneration != session.generation:" in view and "CloudAccountAPI.info()" in view
    assert view.index("session.closing != nil") < view.index("accountCheckedGeneration != session.generation") < view.index("CloudBrowser(model: model")
    model = mac("CloudModel.swift")
    assert "let accountFlow = CloudAccountModel(backend: LiveCloudAccountBackend(), destination: LiveExportDestination())" in model
    # 密码只走 PasswordBox
    v = code_only(mac("CloudAccountView.swift"))
    assert v.count("PasswordBox(") == 2
    for bad in ("SecureField", "NSSecureTextField", "TextField(", "AsciiSecureField"):
        assert bad not in v, bad
    # 按钮文字：同一功能一个叫法
    assert '"申请注销"' in mac("CloudAccountLogic.swift") and '"取消注销"' in mac("CloudAccountLogic.swift")
    assert 'Button("导出数据")' in v and 'Button("退出登录")' in v and "CloudAccountLogic.cancelTitle" in v
    assert "role: .destructive" in v and ".confirmationDialog(" in v        # 二次确认


def test_静态_Mac新文件_不碰令牌_不写文件_不写日志_zip只在保存位置():
    for name in NEW_MAC:
        t = code_only(mac(name))
        assert not re.search(r"\b(print|debugPrint|NSLog|os_log|dump)\(|Logger\(", t), name
        assert not re.search(r"\.write\(to:|\.write\(contentsOf|createFile|\.moveItem|\.copyItem|OutputStream|FileHandle\(forWriting", t), name
        assert not re.search(r"UserDefaults|AppStorage|SceneStorage|CloudTokenStore|CloudSession|Bearer|Authorization", t), name
        assert not re.search(r"\btoken\b", t, re.I), name
    saver = code_only(mac("ExportSaver.swift"))
    assert "NSSavePanel()" in saver and "activateFileViewerSelecting" in saver and "replaceItemAt" in saver
    assert "CloudSession" not in saver and "CloudStore" not in saver and "CloudModel" not in saver
    # 保存面板的默认名是本机按服务端同一格式起的；取消面板不请求（不占每天 3 次）
    model = code_only(mac("CloudAccountModel.swift"))
    assert "CloudDownloadName.suggested(now: Date())" in model
    assert model.index("chooseDestination") < model.index("backend.export")


# ---------------------------------------------------------------- 对照真实服务端

MAIN = r'''
import Foundation

let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]
func kind(_ e: Error) -> String {
    if let e = e as? CloudError, case .badResponse = e { return "badResponse" }
    return "other"
}
func closing(_ c: CloudClosing?) -> Any {
    guard let c else { return NSNull() }
    return ["day": c.purgeDay, "at": c.purgeAt?.timeIntervalSince1970 ?? -1, "by": c.by?.rawValue ?? ""] as [String: Any]
}
if let v = input["account"] as? String {
    do {
        let a = try CloudParse.account(Data(v.utf8))
        out["account"] = ["id": a.id, "email": a.email, "role": a.role, "nickname": a.nickname ?? "", "closing": closing(a.closing)] as [String: Any]
    } catch { out["account"] = ["error": kind(error)] }
}
if let v = input["closingState"] as? String {
    do { out["closingState"] = closing(try CloudParse.closingState(Data(v.utf8))) } catch { out["closingState"] = ["error": kind(error)] }
}
if let f = input["forbidden"] as? [String: Any] {
    let e = CloudText.parseError(status: f["status"] as! Int, body: Data((f["body"] as! String).utf8), retryAfter: nil)
    out["forbidden"] = closing(CloudClosingRules.closing(from: e))
}
if let h = input["names"] as? [String] {
    out["names"] = h.map { CloudDownloadName.parse($0) }
}
if input["requests"] as? Bool == true {
    let ep = CloudEndpoint(host: "cloud.example.com", port: nil)
    func spec(_ s: CloudRequestSpec) -> [String: Any] {
        let comps = URLComponents(url: s.url, resolvingAgainstBaseURL: false)!
        return ["method": s.method, "path": comps.path, "body": s.body.map { String(decoding: $0, as: UTF8.self) } ?? "", "accept": s.headers["Accept"] ?? ""]
    }
    let pw = input["password"] as! String
    out["requests"] = [
        spec(try! CloudRequest.account(ep, token: "T")),
        spec(try! CloudRequest.closeAccount(ep, password: pw, token: "T")),
        spec(try! CloudRequest.cancelClosing(ep, password: pw, token: "T")),
        spec(try! CloudRequest.exportAccount(ep, token: "T")),
    ] as [Any]
}
let data = try! JSONSerialization.data(withJSONObject: out)
print(String(decoding: data, as: UTF8.self))
'''


@pytest.fixture(scope="module")
def probe():
    return build("cloud_account", ["Shared/CloudCore.swift"], MAIN)


def _call(env, who, method, path, **kw):
    return env["c"].call(method, "/api/v1" + path, token=env["t"][who], **kw)


@needs_swiftc
def test_真实返回体_Swift解析对得上_清除日期和403里的日期一致(env, probe):
    normal = _call(env, A, "GET", "/account")
    assert normal.status_code == 200
    made = _close(env, A)
    assert made.status_code == 200
    state = _call(env, A, "GET", "/account")
    denied = _call(env, A, "GET", "/latest")
    assert denied.status_code == 403 and denied.get_json()["error"]["code"] == "account_closing"
    out = probe.run({"account": normal.get_data(as_text=True), "closingState": made.get_data(as_text=True), "forbidden": {"status": 403, "body": denied.get_data(as_text=True)}})
    assert out["account"]["email"] == A and out["account"]["closing"] is None and out["account"]["nickname"] == "阿甲"
    purge = made.get_json()["closing"]["purge_at"]
    day = time.strftime("%Y-%m-%d", time.gmtime(purge))
    assert out["closingState"] == {"day": day, "at": float(purge), "by": "self"}
    assert out["forbidden"]["day"] == day                                  # 403 的话里的日期，跟 GET /account 的清除日期同一天
    again = probe.run({"account": state.get_data(as_text=True)})
    assert again["account"]["closing"] == {"day": day, "at": float(purge), "by": "self"}


@needs_swiftc
def test_Swift拼的请求_真实服务端都认(env, probe):
    reqs = probe.run({"requests": True, "password": PW})["requests"]
    c = env["c"]
    tok = env["t"][A]
    r0, r1, r2, r3 = reqs
    assert c.call(r0["method"], r0["path"], token=tok).status_code == 200
    # 密码不对：403 wrong_password（不是 401）
    bad = c.call(r1["method"], r1["path"], token=tok, body={"password": "不对的密码呀呀呀呀"})
    assert bad.status_code == 403 and bad.get_json()["error"]["code"] == "wrong_password"
    assert c.call(r1["method"], r1["path"], token=tok, body=json.loads(r1["body"])).status_code == 200
    # 注销中：再申请 409，导出和取消照常
    again = c.call(r1["method"], r1["path"], token=tok, body=json.loads(r1["body"]))
    assert again.status_code == 403 and again.get_json()["error"]["code"] == "account_closing"
    exp = c.call(r3["method"], r3["path"], token=tok)
    assert exp.status_code == 200 and exp.headers["Content-Type"].startswith("application/zip")
    assert re.fullmatch(r'attachment; filename="spark-export-\d{8}\.zip"', exp.headers["Content-Disposition"])
    exp.close()
    cancel = c.call(r2["method"], r2["path"], token=tok, body=json.loads(r2["body"]))
    assert cancel.status_code == 200 and cancel.get_json() == {"ok": True}
    assert c.call(r0["method"], r0["path"], token=tok).get_json().get("closing") is None
    assert r3["accept"] == "application/zip"


@needs_swiftc
def test_Swift解析真实的文件名头(env, probe):
    exp = _call(env, A, "GET", "/account/export")
    header = exp.headers["Content-Disposition"]
    exp.close()
    out = probe.run({"names": [header]})["names"]
    assert re.fullmatch(r"spark-export-\d{8}\.zip", out[0])


# ---------------------------------------------------------------- 下载到文件（回环小服务器）

class _H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _err(self, status, code, extra=None):
        b = json.dumps({"error": {"code": code, "message": "x"}}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        p = self.path
        if p == "/api/v1/account/export":
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", "attachment; filename=\"x.zip\"; filename*=UTF-8''%E5%AF%BC%E5%87%BA%201.zip")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            chunk = b"z" * 1_000_000
            for _ in range(3):
                self.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
                time.sleep(0.05)
            self.wfile.write(b"0\r\n\r\n")
        elif p == "/409":
            self._err(409, "export_running")
        elif p == "/503":
            self._err(503, "export_busy", {"Retry-After": "60"})
        elif p == "/429":
            self._err(429, "rate_limited", {"Retry-After": "120"})
        elif p == "/403":
            self._err(403, "account_closing")
        elif p == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/x")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif p == "/slow":
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                for _ in range(100):
                    self.wfile.write(b"5\r\nhello\r\n")
                    self.wfile.flush()
                    time.sleep(0.1)
            except Exception:
                pass


def test_下载到文件_回环小服务器():
    if not shutil.which("swift"):
        pytest.skip("没有 swift")
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        env_ = dict(os.environ, SPARK_DL_BASE=f"http://127.0.0.1:{srv.server_address[1]}", SPARK_NO_BROWSER="1")
        p = subprocess.run(["swift", "test", "--filter", "CloudDownloadLoopbackTests"], cwd=ROOT / "apps" / "macos", env=env_,
                           capture_output=True, text=True, timeout=900)
    finally:
        srv.shutdown()
    out = p.stdout + p.stderr
    assert p.returncode == 0, out[-2000:]
    assert "Executed 3 tests, with 0 failures" in out and "skipped" not in out.lower().split("executed")[-1]


def test_静态_Mac符号链接没有新增_账号代码在已有的共用文件里():
    # 新代码放在 CloudCore.swift、CloudClient.swift、CloudHTTP.swift 里：分享扩展不编这几个，新文件会被它编进去而编不过
    for n in ("CloudCore.swift", "CloudClient.swift", "CloudHTTP.swift"):
        assert (MAC / n).is_symlink()
    assert not (MAC / "CloudAccount.swift").exists()
