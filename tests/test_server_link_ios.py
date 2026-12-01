"""手机端电脑服务端客户端（apps/mobile-ios/Spark/ServerAPI.swift）：用 swiftc 单独编出来跑（tests/swift_probe.py）。

- 纯函数：指纹算法跟电脑 credentials.fingerprint() 一致、比对、连接信息解析、错误体解析、info 解析、地址先后；
- 跟真的设备入口（core/api_v1/device.make_server，只监听 127.0.0.1）对着连：
  指纹对 → health、info 通；指纹不对 → 拒绝连接；令牌不对 → 401；第一个地址连不上 → 换下一个。
SPARK_HOME 指到临时目录；证书用本机 openssl 生成。不联网，不碰笔记库和 ~/.spark。
"""

import base64
import json
import os
import shutil
import ssl
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from swift_probe import build, needs_swiftc  # noqa: E402

pytestmark = [needs_swiftc, pytest.mark.skipif(sys.platform != "darwin", reason="只在 macOS 上编 Security 框架")]
needs_openssl = pytest.mark.skipif(not shutil.which("openssl"), reason="没有 openssl")

MAIN = r'''
import Foundation

// App 里的 NetGate 在 Shared/Fixture.swift（样例库模式不联网）；单独编译时给一个放行的
enum NetGate { static func check() throws {} }

func errName(_ e: Error) -> [String: Any] {
    guard let e = e as? ServerAPIError else { return ["error": "other"] }
    switch e {
    case .unreachable: return ["error": "unreachable", "message": e.message]
    case .certMismatch: return ["error": "certMismatch", "message": e.message]
    case .clientTooOld(let m): return ["error": "clientTooOld", "message": m]
    case .unauthorized: return ["error": "unauthorized", "message": e.message]
    case .server(let s, let c, let m): return ["error": "server", "status": s, "code": c, "message": m]
    case .badResponse: return ["error": "badResponse"]
    case .badLink(let w): return ["error": "badLink", "message": w]
    }
}

let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]

if let ders = input["ders"] as? [String] {
    out["fingerprints"] = ders.map { ServerLinkCore.fingerprint(der: Data(base64Encoded: $0)!) }
}
if let m = input["matches"] as? [[String]] {
    out["matches"] = m.map { ServerLinkCore.fingerprintMatches(der: Data(base64Encoded: $0[0])!, expected: $0[1]) }
}
if let fps = input["isFingerprint"] as? [String] { out["isFingerprint"] = fps.map(ServerLinkCore.isFingerprint) }
if let links = input["links"] as? [String] {
    out["links"] = links.map { text -> [String: Any] in
        do {
            let l = try ServerLinkCore.parseLink(Data(text.utf8))
            return ["token": l.token, "fingerprint": l.fingerprint, "port": l.port, "hosts": l.hosts, "format": l.formatVersion]
        } catch { return errName(error) }
    }
}
if let errs = input["errors"] as? [[Any]] {
    out["errors"] = errs.map { errName(ServerLinkCore.parseError(status: $0[0] as! Int, body: Data(($0[1] as! String).utf8))) }
}
if let infos = input["infos"] as? [String] {
    out["infos"] = infos.map { text -> [String: Any] in
        do {
            let i = try ServerLinkCore.parseInfo(Data(text.utf8))
            return ["server_version": i.serverVersion, "format": i.formatVersion, "min": i.minClientVersion,
                    "tooOld": ServerLinkCore.tooOld(i)]
        } catch { return errName(error) }
    }
}
if let order = input["order"] as? [[String: Any]] {
    out["order"] = order.map { ServerLinkCore.orderedHosts($0["hosts"] as! [String], preferred: $0["preferred"] as? String) }
}
if let hosts = input["validHost"] as? [String] { out["validHost"] = hosts.map(ServerLinkCore.validHost) }
out["clientVersion"] = ServerLinkCore.clientFormatVersion
out["header"] = ServerLinkCore.clientVersionHeader

if let live = input["live"] as? [[String: Any]] {
    var results: [[String: Any]] = []
    for c in live {
        let link = ServerLinkInfo(token: c["token"] as! String, fingerprint: c["fingerprint"] as! String,
                                  port: c["port"] as! Int, hosts: c["hosts"] as! [String])
        // 对照测试连 127.0.0.1：App 里的 validHost 不收 127/8，这里放开 127.*
        let client = ServerClient(link, preferred: c["preferred"] as? String,
                                  hostCheck: { $0.hasPrefix("127.") || ServerLinkCore.validHost($0) })
        let started = Date()
        var r: [String: Any] = [:]
        do {
            let data = try await client.get(c["path"] as! String)
            r["body"] = String(decoding: data, as: UTF8.self)
        } catch { r = errName(error) }
        r["host"] = client.lastHost ?? ""
        r["seconds"] = Date().timeIntervalSince(started)
        results.append(r)
    }
    out["live"] = results
}

// 配对信息的收、存、忘（ServerPairingStore）：钥匙串换成内存替身，UserDefaults 用一个临时的 suite
final class MemorySecrets: ServerSecretStore {
    var data: Data?
    var failWrite = false
    func read() -> Data? { data }
    func write(_ d: Data) -> String? { if failWrite { return "替身：存不进" }; data = d; return nil }
    func delete() { data = nil }
}

if let p = input["pairing"] as? [String: Any] {
    let dir = URL(fileURLWithPath: p["dir"] as! String)
    let file = dir.appending(path: "Library/Caches/Spark/server-link/server.json")
    let suite = p["suite"] as! String
    let defaults = UserDefaults(suiteName: suite)!
    defer { defaults.removePersistentDomain(forName: suite) }
    let secrets = MemorySecrets()
    let store = ServerPairingStore(secrets: secrets, defaults: defaults, linkFile: file)
    func put(_ text: String) {
        try! FileManager.default.createDirectory(at: file.deletingLastPathComponent(), withIntermediateDirectories: true)
        try! Data(text.utf8).write(to: file)
    }
    func result(_ r: Result<Void, ServerAPIError>?) -> Any {
        guard let r else { return "none" }
        switch r { case .success: return "ok"; case .failure(let e): return errName(e) }
    }
    func snapshot() -> [String: Any] {
        let l = store.load()
        let dump = (defaults.persistentDomain(forName: suite) ?? [:]).description
        return ["exists": FileManager.default.fileExists(atPath: file.path), "pending": store.hasPending,
                "token": l?.token ?? "", "fingerprint": l?.fingerprint ?? "", "port": l?.port ?? 0, "hosts": l?.hosts ?? [],
                "secret": secrets.data.map { String(decoding: $0, as: UTF8.self) } ?? "",
                "lastHost": store.lastHost ?? "", "defaultsDump": dump]
    }
    var steps: [[String: Any]] = []
    for step in p["steps"] as! [[String: Any]] {
        var r: [String: Any] = [:]
        switch step["do"] as! String {
        case "put": put(step["text"] as! String)
        case "import": r["result"] = result(store.importPending())
        case "failWrite": secrets.failWrite = step["on"] as! Bool
        case "lastHost": store.lastHost = step["host"] as? String
        case "forget": store.forget()
        default: break
        }
        r.merge(snapshot()) { a, _ in a }
        steps.append(r)
    }
    out["pairing"] = steps
}

FileHandle.standardOutput.write(try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]))
'''


def _probe():
    return build("server_link", ["Spark/ServerAPI.swift", "Spark/ServerPairingStore.swift"], MAIN)


FP = "a" * 64


def _link(**kw):
    obj = {"version": 1, "format_version": 1, "token": "tok-123", "fingerprint": FP, "port": 8770,
           "hosts": ["mac.local", "192.168.1.20"], "generated_at": "2026-12-01T10:00:00+00:00"}
    obj.update(kw)
    return json.dumps(obj)


@needs_openssl
def test_指纹算法跟电脑一致_比对(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_HOME", str(tmp_path / "home"))
    from core.api_v1 import credentials
    cert, _key = credentials.ensure_certificate()
    with open(cert, encoding="ascii") as f:
        der = ssl.PEM_cert_to_DER_cert(f.read())
    b = base64.b64encode(der).decode()
    fp = credentials.fingerprint()
    out = _probe().run({"ders": [b], "matches": [[b, fp], [b, fp.upper()], [b, "0" * 64], [b, fp[:-1]], [b, fp + "0"],
                                                [b, ""], [base64.b64encode(der + b"x").decode(), fp]]})
    assert out["fingerprints"] == [fp]
    assert out["matches"] == [True, False, False, False, False, False, False]


def test_指纹写法():
    out = _probe().run({"isFingerprint": [FP, "0123456789abcdef" * 4, "A" * 64, "a" * 63, "a" * 65, "g" * 64,
                                          "aa:" * 21 + "a", ""]})
    assert out["isFingerprint"] == [True, True, False, False, False, False, False, False]


def test_连接信息解析():
    cases = [
        _link(),
        _link(hosts=["mac.local", "bad host", "192.168.1.20", "1.2.3.999", "x/y", "a@b", "mac.local", 5]),
        _link(version=2),
        _link(token=""),
        _link(token="有空格 的"),
        _link(fingerprint="A" * 64),
        _link(port=0),
        _link(port="8770"),
        _link(hosts=[]),
        _link(hosts=["evil.com:443/x"]),
        "不是 JSON",
        "[]",
    ]
    out = _probe().run({"links": cases})["links"]
    assert out[0] == {"token": "tok-123", "fingerprint": FP, "port": 8770, "hosts": ["mac.local", "192.168.1.20"], "format": 1}
    assert out[1]["hosts"] == ["mac.local", "192.168.1.20"]
    assert [o["error"] for o in out[2:]] == ["badLink"] * 10
    assert all("tok-123" not in json.dumps(o, ensure_ascii=False) for o in out[2:])


def test_错误体解析_409版本过低原样给服务端的话():
    too_old = json.dumps({"error": {"code": "client_too_old", "message": "手机 App 太旧了，请到 Xcode 重新安装"}},
                         ensure_ascii=False)
    out = _probe().run({"errors": [
        [409, too_old],
        [409, json.dumps({"error": {"code": "conflict", "message": "冲突"}}, ensure_ascii=False)],
        [401, json.dumps({"error": {"code": "unauthorized", "message": "需要有效的令牌"}}, ensure_ascii=False)],
        [404, json.dumps({"error": {"code": "not_found", "message": "没有这个接口"}}, ensure_ascii=False)],
        [500, "<html>坏了</html>"],
        [409, json.dumps({"error": {"code": "client_too_old"}})],
    ]})["errors"]
    assert out[0] == {"error": "clientTooOld", "message": "手机 App 太旧了，请到 Xcode 重新安装"}
    assert out[1] == {"error": "server", "status": 409, "code": "conflict", "message": "冲突"}
    assert out[2]["error"] == "unauthorized"
    assert out[3] == {"error": "server", "status": 404, "code": "not_found", "message": "没有这个接口"}
    assert out[4] == {"error": "server", "status": 500, "code": "", "message": ""}
    assert out[5]["error"] == "clientTooOld" and out[5]["message"]


def test_info解析_版本头_地址先后():
    out = _probe().run({
        "infos": [json.dumps({"server": "Spark", "server_version": "0.1.0", "format_version": 1, "min_client_version": 1,
                              "entry": "device"}),
                  json.dumps({"format_version": 2, "min_client_version": 2}),
                  "{}"],
        "order": [{"hosts": ["a.local", "1.1.1.1", "2.2.2.2"], "preferred": "2.2.2.2"},
                  {"hosts": ["a.local", "1.1.1.1"], "preferred": "9.9.9.9"},
                  {"hosts": ["a.local", "1.1.1.1"]}],
    })
    assert out["infos"][0] == {"server_version": "0.1.0", "format": 1, "min": 1, "tooOld": False}
    assert out["infos"][1]["tooOld"] is True
    assert out["infos"][2]["error"] == "badResponse"
    assert out["order"] == [["2.2.2.2", "a.local", "1.1.1.1"], ["a.local", "1.1.1.1"], ["a.local", "1.1.1.1"]]
    from core.api_v1 import app as api_app
    assert out["header"] == api_app.CLIENT_VERSION_HEADER
    assert out["clientVersion"] >= api_app.MIN_CLIENT_VERSION


VALID_HOSTS = {
    # .local 结尾的 Bonjour 名
    "mac.local": True, "Mins-MacBook.local": True, "a.b.local": True, "MAC.LOCAL": True,
    "-x.local": False, "a b.local": False, "local": False, ".local": False, "mac.local.evil.com": False,
    "evil.com": False, "mac": False, "mac.local:80": False, "u@mac.local": False, "mac.local/x": False,
    # 私网 IPv4：跟服务端 is_lan_address 的 IPv4 段一致，去掉 127/8
    "10.0.0.1": True, "10.255.255.255": True, "172.16.0.1": True, "172.31.255.255": True,
    "192.168.1.2": True, "169.254.3.4": True,
    "172.15.0.1": False, "172.32.0.1": False, "192.169.1.1": False, "169.255.1.1": False,
    "127.0.0.1": False, "127.1.2.3": False,
    "100.64.0.1": False, "100.100.100.100": False, "100.127.255.255": False,   # CGNAT / Tailscale
    "8.8.8.8": False, "1.1.1.1": False, "11.0.0.1": False,
    "256.1.1.1": False, "10.1": False, "10.0.0.1.5": False, "::1": False, "fe80::1": False, "": False,
}


def test_validHost_只收local和私网IPv4():
    hosts = list(VALID_HOSTS)
    out = _probe().run({"validHost": hosts})["validHost"]
    assert dict(zip(hosts, out)) == VALID_HOSTS


def test_validHost_IPv4跟服务端is_lan_address一致_只差127():
    from core.api_v1.device import is_lan_address
    ips = [h for h in VALID_HOSTS if h.count(".") == 3 and all(p.isdigit() for p in h.split("."))]
    out = _probe().run({"validHost": ips})["validHost"]
    for ip, ok in zip(ips, out):
        assert ok == (is_lan_address(ip) and not ip.startswith("127.")), ip


# ---------------------------------------------------------------- 配对信息的收、存、忘（钥匙串用内存替身）

def _pairing(tmp_path, steps):
    suite = f"spark.test.serverlink.{os.getpid()}.{abs(hash(str(tmp_path)))}"
    return _probe().run({"pairing": {"dir": str(tmp_path), "suite": suite, "steps": steps}})["pairing"]


def test_导入_存钥匙串和UserDefaults_删明文文件(tmp_path):
    out = _pairing(tmp_path, [
        {"do": "import"},                         # 没有文件
        {"do": "put", "text": _link()},
        {"do": "import"},
        {"do": "import"},                         # 文件已经删了
    ])
    assert out[0]["result"] == "none" and out[0]["token"] == ""
    assert out[1]["exists"] and out[1]["pending"] and out[1]["token"] == ""
    s = out[2]
    assert s["result"] == "ok" and not s["exists"] and not s["pending"]
    assert s["token"] == "tok-123" and s["fingerprint"] == FP and s["port"] == 8770
    assert s["hosts"] == ["mac.local", "192.168.1.20"]
    assert json.loads(s["secret"]) == {"token": "tok-123", "fingerprint": FP}
    assert "tok-123" not in s["defaultsDump"] and FP not in s["defaultsDump"]   # UserDefaults 里没有令牌和指纹
    assert "192.168.1.20" in s["defaultsDump"]
    assert out[3]["result"] == "none" and out[3]["token"] == "tok-123"


def test_解析失败_删文件_原来的配对不动(tmp_path):
    out = _pairing(tmp_path, [
        {"do": "put", "text": _link()},
        {"do": "import"},
        {"do": "put", "text": "不是 JSON tok-999"},
        {"do": "import"},
        {"do": "put", "text": _link(token="tok-999", fingerprint="A" * 64)},
        {"do": "import"},
        {"do": "put", "text": _link(token="tok-999", hosts=["8.8.8.8", "100.64.0.1", "127.0.0.1"])},
        {"do": "import"},
    ])
    for i in (3, 5, 7):
        assert out[i]["result"]["error"] == "badLink", out[i]
        assert not out[i]["exists"]
        assert out[i]["token"] == "tok-123"
        assert "tok-999" not in json.dumps(out[i]["result"], ensure_ascii=False)


def test_存不进钥匙串_也删文件(tmp_path):
    out = _pairing(tmp_path, [
        {"do": "failWrite", "on": True},
        {"do": "put", "text": _link()},
        {"do": "import"},
    ])
    assert out[2]["result"]["error"] == "badLink" and "存不进" in out[2]["result"]["message"]
    assert not out[2]["exists"] and out[2]["token"] == ""


def test_换了地址清掉上次连上的_没换就留着(tmp_path):
    out = _pairing(tmp_path, [
        {"do": "put", "text": _link()},
        {"do": "import"},
        {"do": "lastHost", "host": "192.168.1.20"},
        {"do": "put", "text": _link(token="tok-456")},                      # 地址和端口没变
        {"do": "import"},
        {"do": "put", "text": _link(hosts=["mac.local", "10.0.0.5"])},     # 地址变了
        {"do": "import"},
    ])
    assert out[4]["token"] == "tok-456" and out[4]["lastHost"] == "192.168.1.20"
    assert out[6]["hosts"] == ["mac.local", "10.0.0.5"] and out[6]["lastHost"] == ""


def test_忘记这台电脑_钥匙串和地址都清掉_待收的文件也删(tmp_path):
    out = _pairing(tmp_path, [
        {"do": "put", "text": _link()},
        {"do": "import"},
        {"do": "lastHost", "host": "mac.local"},
        {"do": "put", "text": _link(token="tok-456")},
        {"do": "forget"},
    ])
    s = out[4]
    assert s["token"] == "" and s["secret"] == "" and s["hosts"] == [] and s["port"] == 0 and s["lastHost"] == ""
    assert not s["exists"]
    assert "server." not in s["defaultsDump"]


# ---------------------------------------------------------------- 跟真的设备入口对着连

@pytest.fixture
def server(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("SPARK_HOME", str(home))
    monkeypatch.setenv("SPARK_SETTINGS_FILE", str(home / "settings.json"))
    from core.api_v1 import credentials, device
    token = credentials.device_token()
    srv = device.make_server("127.0.0.1", 0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield {"port": srv.server_port, "token": token, "fp": credentials.fingerprint()}
    srv.shutdown()
    srv.server_close()
    t.join(5)


@needs_openssl
def test_真连设备入口_证书校验各分支(server):
    s = server
    base = {"port": s["port"], "token": s["token"], "fingerprint": s["fp"], "hosts": ["127.0.0.1"]}
    out = _probe().run({"live": [
        base | {"path": "/api/v1/health"},
        base | {"path": "/api/v1/info"},
        base | {"path": "/api/v1/health", "fingerprint": "0" * 64},            # 指纹不对
        base | {"path": "/api/v1/health", "fingerprint": s["fp"].upper()},      # 写法不对也算不对
        base | {"path": "/api/v1/health", "token": s["token"] + "x"},           # 令牌不对
        base | {"path": "/api/v1/nope"},
        base | {"path": "/api/v1/health", "hosts": ["127.0.0.2", "127.0.0.1"]},  # 第一个连不上，换下一个
        base | {"path": "/api/v1/health", "hosts": ["127.0.0.2"]},               # 全都连不上
    ]})["live"]
    assert json.loads(out[0]["body"]) == {"ok": True} and out[0]["host"] == "127.0.0.1"
    info = json.loads(out[1]["body"])
    assert info["entry"] == "device" and info["format_version"] == 1
    assert out[2]["error"] == "certMismatch" and out[2]["host"] == ""
    assert out[3]["error"] == "certMismatch"
    assert out[4]["error"] == "unauthorized" and out[4]["host"] == "127.0.0.1"
    assert out[5] | {"seconds": 0} == {"error": "server", "status": 404, "code": "not_found", "message": "没有这个接口",
                                       "host": "127.0.0.1", "seconds": 0}
    assert json.loads(out[6]["body"]) == {"ok": True} and out[6]["host"] == "127.0.0.1"
    assert out[7]["error"] == "unreachable" and out[7]["host"] == ""
    assert out[7]["seconds"] < 8      # 连接超时 3 秒，不重试


@needs_openssl
def test_本地3xx重定向被拒_不跟过去_令牌不带到新地址(tmp_path, monkeypatch):
    """本机 TLS 服务器（同一份设备入口证书）对任何请求都回 302，指向同端口的另一个地址。客户端不该跟过去。"""
    import http.server
    monkeypatch.setenv("SPARK_HOME", str(tmp_path / "home"))
    from core.api_v1 import credentials
    ctx = credentials.server_ssl_context()
    seen = []

    class Redirect(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization") is not None))
            self.send_response(302)
            self.send_header("Location", f"https://127.0.0.1:{self.server.server_port}/api/v1/health?moved=1")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        out = _probe().run({"live": [{"path": "/api/v1/health", "port": srv.server_port, "token": "tok-redirect",
                                      "fingerprint": credentials.fingerprint(), "hosts": ["127.0.0.1"]}]})["live"]
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(5)
    assert out[0]["error"] == "server" and out[0]["status"] == 302
    assert seen == [("/api/v1/health", True)]      # 只来了一次，没有去 ?moved=1
