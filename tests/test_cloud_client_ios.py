"""手机端 Spark Cloud 客户端（apps/mobile-ios/Shared/CloudCore.swift、CloudClient.swift（Spark/CloudViews.swift））：公共这一侧。

- 对照测试：在测试里起 cloud/api 的 Flask 测试客户端（夹具同 tests/test_cloud_api_catalog.py），录下真实返回体
  （register、login、session、catalog、follows、latest 含翻页、各错误码），交给 swiftc 编出来的探针解析，字段逐个对上；
  再把 Swift 拼出来的请求（网址、Authorization 头）原样打给真实服务端，确认 200。
- Swift 纯函数的边界：地址规范化、密码长度（NFC 后数码点）、请求里没有 token、错误码 → 中文、路径和图片路径。
- 静态检查：令牌只经钥匙串；新代码不把令牌写进 UserDefaults、文件、日志；没有 http:// 字面量；URLSession 配置拒绝重定向。
不联网、不碰 ~/.spark 和真实笔记库。测试里的假密码、令牌不打印。
"""

import json
import os
import pathlib
import re
import sys
from urllib.parse import urlsplit

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from swift_probe import build, needs_swiftc  # noqa: E402
from tests.test_cloud_api_catalog import (DOMAIN, EMAIL_A, PW, Client, _fast_hash, _follow_all, _show,  # noqa: E402,F401
                                          _reconcile, _row, _write_subs, world)
from cloud import db  # noqa: E402
from cloud.accounts import invites  # noqa: E402

pytestmark = [needs_swiftc]
SPARK = ROOT / "apps" / "mobile-ios" / "Spark"
SHARED = ROOT / "apps" / "mobile-ios" / "Shared"
MOVED = {"CloudCore.swift", "CloudClient.swift", "CloudHTTP.swift", "CloudFixtureStub.swift", "CloudClipFlow.swift", "CloudShare.swift"}


def _path(name):
    return (SHARED if name in MOVED else SPARK) / name
NEW_FILES = ["CloudCore.swift", "CloudClient.swift", "CloudViews.swift", "CloudFixtureStub.swift"]

MAIN = r'''
import Foundation

let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]

func errKind(_ e: Error) -> String {
    guard let e = e as? CloudError else { return "other" }
    switch e {
    case .unauthorized: return "unauthorized"
    case .api(let s, let c, _, let r): return "api:\(s):\(c):\(r ?? -1)"
    case .network: return "network"
    case .tls: return "tls"
    case .redirect: return "redirect"
    case .badResponse: return "badResponse"
    case .offlineFixture: return "offlineFixture"
    }
}

if let xs = input["normalize"] as? [String] {
    out["normalize"] = xs.map { x -> [String: Any] in
        switch CloudAddress.normalize(x) {
        case .success(let e): return ["host": e.host, "port": e.port ?? -1, "id": e.id, "scheme": e.scheme, "base": e.base?.absoluteString ?? "", "loopback": e.isLoopback]
        case .failure(let p): return ["problem": "\(p)", "message": p.message]
        }
    }
}
if let xs = input["passwords"] as? [String] {
    out["passwords"] = xs.map { ["length": CloudPassword.length($0), "problem": CloudPassword.problem($0) ?? ""] as [String: Any] }
}
func parsed(_ key: String, _ f: (Data) throws -> Any) {
    guard let xs = input[key] as? [String] else { return }
    out[key] = xs.map { x -> Any in
        do { return try f(Data(x.utf8)) } catch { return ["error": errKind(error)] }
    }
}
parsed("auth") { d in let a = try CloudParse.auth(d); return ["token": a.token, "expires": a.expiresAt.timeIntervalSince1970, "email": a.email] as [String: Any] }
parsed("session") { d in let s = try CloudParse.session(d); return ["email": s.email, "expires": s.expiresAt.timeIntervalSince1970] as [String: Any] }
parsed("catalog") { d in
    try CloudParse.catalog(d).map { ["id": $0.id, "name": $0.name, "kind": $0.kind, "description": $0.description, "following": $0.following, "removed": $0.removed] as [String: Any] }
}
parsed("latest") { d in
    let p = try CloudParse.latest(d)
    let items = p.items.map { item -> [String: Any] in
        var result: [String: Any] = ["sub_id": item.subID, "sub_name": item.subName, "kind": item.kind,
                                     "title": item.title, "date": item.date, "path": item.path]
        if !item.episodeFiles.isEmpty {
            result["episode_files"] = Dictionary(uniqueKeysWithValues: item.episodeFiles.map { ($0.role.rawValue, $0.path) })
        }
        return result
    }
    return ["items": items, "next": p.nextBefore as Any] as [String: Any]
}
parsed("following") { d in try CloudParse.following(d) }
if let xs = input["errors"] as? [[Any]] {
    out["errors"] = xs.map { x -> [String: Any] in
        let e = CloudText.parseError(status: x[0] as! Int, body: Data((x[1] as! String).utf8), retryAfter: x[2] as? String)
        return ["text": e.text, "kind": errKind(e), "unauthorized": e.isUnauthorized]
    }
}
if let xs = input["codes"] as? [String] {
    out["codes"] = xs.map { CloudText.message(status: 400, code: $0, message: "", retryAfter: nil) }
}
if let xs = input["days"] as? [String] { out["days"] = xs.map { CloudParse.dayLabel($0) } }

// 请求
if let cases = input["requests"] as? [[String: Any]] {
    out["requests"] = cases.map { c -> [String: Any] in
        guard case .success(let ep) = CloudAddress.normalize(c["address"] as! String) else { return ["error": "address"] }
        let token = c["token"] as? String ?? "T0KEN"
        do {
            let spec: CloudRequestSpec
            switch c["kind"] as! String {
            case "login": spec = try CloudRequest.make(ep, method: "POST", path: "/auth/login", json: ["email": c["email"] as? String ?? "a@b.c", "password": c["password"] as? String ?? "pw", "device_name": "iPhone"])
            case "session": spec = try CloudRequest.make(ep, method: "GET", path: "/auth/session", token: token)
            case "logout": spec = try CloudRequest.make(ep, method: "POST", path: "/auth/logout", token: token)
            case "catalog": spec = try CloudRequest.make(ep, method: "GET", path: "/catalog", token: token)
            case "latest": spec = try CloudRequest.latest(ep, token: token, before: c["before"] as? String, limit: c["limit"] as? Int ?? 50)
            case "follow": spec = try CloudRequest.follow(ep, id: c["id"] as! String, on: c["on"] as! Bool, token: token)
            case "file": spec = try CloudRequest.publicFile(ep, path: c["path"] as! String, token: token)
            case "image": spec = try CloudRequest.publicFile(ep, path: c["path"] as! String, token: token, image: true)
            case "tokenQuery": spec = try CloudRequest.make(ep, method: "GET", path: "/latest", query: [(c["name"] as! String, "x")], token: token)
            default: return ["error": "kind"]
            }
            return ["url": spec.url.absoluteString, "method": spec.method, "headers": spec.headers, "body": spec.body.map { String(decoding: $0, as: UTF8.self) } ?? ""]
        } catch { return ["error": "\(error)"] }
    }
}
if let xs = input["valid"] as? [String] { out["valid"] = xs.map { CloudPath.valid($0) } }
if let xs = input["images"] as? [[String]] { out["images"] = xs.map { CloudPath.imagePath(article: $0[0], src: $0[1]) ?? "" } }
if let xs = input["encode"] as? [String] { out["encode"] = xs.map { CloudPath.encode($0) } }
if let xs = input["cacheNames"] as? [String] { out["cacheNames"] = xs.map { CloudPath.cacheName($0) } }

if let cases = input["race"] as? [[String: Any]] {
    var res: [String] = []
    for c in cases {
        let current = c["current"] as! Bool
        do {
            _ = try await CloudRace.guarded(isCurrent: { current }) { () async throws -> Int in
                switch c["op"] as! String {
                case "ok": return 1
                case "network": throw CloudError.network
                case "tls": throw CloudError.tls
                case "redirect": throw CloudError.redirect
                case "badResponse": throw CloudError.badResponse
                case "unauthorized": throw CloudError.unauthorized
                case "api": throw CloudError.api(status: 503, code: "busy", message: "", retryAfter: nil)
                default: throw CancellationError()
                }
            }
            res.append("ok")
        } catch is CancellationError { res.append("cancelled") }
        catch { res.append(errKind(error)) }
    }
    out["race"] = res
}
if let cases = input["thumbs"] as? [[String: Any]] {
    out["thumbs"] = cases.map { c -> [String: Any] in
        guard let g = CloudImage.thumbnail(Data(base64Encoded: c["b64"] as! String)!, width: c["width"] as! Int) else { return ["nil": true] }
        return ["w": g.width, "h": g.height]
    }
}
if let xs = input["pixels"] as? [[Int]] { out["pixels"] = xs.map { CloudImage.allowed(width: $0[0], height: $0[1]) } }

let data = try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys])
print(String(decoding: data, as: UTF8.self))
'''


@pytest.fixture(scope="module")
def probe():
    return build("cloud_core", ["Shared/CloudCore.swift"], MAIN)


# ---------------------------------------------------------------- 录真实服务端的返回体

def _png() -> bytes:
    import struct
    import zlib

    def ch(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    raw = b"".join(b"\x00" + b"\x10\x80\xc0" * 4 for _ in range(4))
    return b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0)) + ch(b"IDAT", zlib.compress(raw)) + ch(b"IEND", b"")


@pytest.fixture
def rec(world):
    """真实服务端的返回体。world 是 test_cloud_api_catalog 的夹具（有 5 个订阅、两个普通账号；管理员不能用接口登录，这里全是普通账号）"""
    c: Client = world["c"]
    data = world["data"]
    r = {"world": world}

    def call(method, path, **kw):
        resp = c.call(method, path, **kw)
        return resp.status_code, resp.get_data(as_text=True), resp

    conn = db.open_db(str(data))
    try:
        code = invites.create(conn, "new@example.com").code
    finally:
        conn.close()
    st, body, _ = call("POST", "/api/v1/auth/register", body={"invite_code": code, "email": "new@example.com", "password": PW,
                                                               "device_name": "iPhone"})
    assert st == 201
    r["register"] = body
    r["register_token"] = json.loads(body)["token"]
    st, body, _ = call("POST", "/api/v1/auth/login", body={"email": EMAIL_A, "password": PW, "device_name": "iPhone"})
    assert st == 200
    r["login"], r["token"] = body, json.loads(body)["token"]
    tok = r["token"]
    r["session"] = call("GET", "/api/v1/auth/session", token=tok)[1]
    r["catalog0"] = call("GET", "/api/v1/catalog", token=tok)[1]
    _follow_all(world, tok)
    subs = [x for x in world["subs"] if x["id"] != "out"]                 # 「外面」被拿掉：关注着的人仍看得到它（removed）
    _write_subs(data, subs)
    _reconcile(data)
    r["put"] = call("PUT", "/api/v1/follows/p1", token=tok)[1]
    r["delete"] = call("DELETE", "/api/v1/follows/p2", token=tok)[1]
    r["catalog"] = call("GET", "/api/v1/catalog", token=tok)[1]
    pages, before = [], None
    while True:
        q = {"limit": "1"}
        if before:
            q["before"] = before
        st, body, _ = call("GET", "/api/v1/latest", token=tok, query=q)
        assert st == 200
        pages.append(body)
        before = json.loads(body)["next_before"]
        if before is None:
            break
    r["latest_pages"] = pages
    assert len(pages) == 4      # p2 取消了关注：p1 三条加 t1 一条
    # 一张图放进公共库，文章里用相对地址引用
    img_dir = pathlib.Path(world["spark"]) / "信息" / "订阅一" / "attachments"
    img_dir.mkdir(parents=True, exist_ok=True)
    (img_dir / "x 图.png").write_bytes(_png())
    (pathlib.Path(world["spark"]) / "信息" / "订阅一" / "20261105_文章一.md").write_text("# 文章一\n\n![图](attachments/x%20图.png)\n", encoding="utf-8")
    errs = {}
    errs["login_failed"] = call("POST", "/api/v1/auth/login", body={"email": EMAIL_A, "password": "wrong password!!"})[:2]
    errs["login_failed_admin_like"] = call("POST", "/api/v1/auth/login", body={"email": "nobody@example.com", "password": PW})[:2]
    errs["invite_invalid"] = call("POST", "/api/v1/auth/register", body={"invite_code": "nope", "email": "x@example.com", "password": PW})[:2]
    code2 = None
    conn = db.open_db(str(data))
    try:
        code2 = invites.create(conn, "w@example.com").code
        code3 = code2
    finally:
        conn.close()
    errs["weak_password"] = call("POST", "/api/v1/auth/register", body={"invite_code": code2, "email": "w@example.com", "password": "short"})[:2]
    errs["bad_email"] = call("POST", "/api/v1/auth/register", body={"invite_code": code3, "email": "not-an-email", "password": PW})[:2]
    errs["unauthorized"] = call("GET", "/api/v1/latest", token="x" * 43)[:2]
    errs["bad_cursor"] = call("GET", "/api/v1/latest", token=tok, query={"before": "garbage"})[:2]
    errs["bad_path"] = call("GET", "/api/v1/public/file", token=tok, query={"path": "../etc/passwd"})[:2]
    errs["not_found"] = call("PUT", "/api/v1/follows/no-such-sub", token=tok)[:2]
    errs["token_in_url"] = call("GET", "/api/v1/latest", token=tok, query={"token": "abc"})[:2]
    errs["bad_host"] = call("GET", "/api/v1/latest", token=tok, headers={"Host": "evil.example.com"})[:2]
    errs["method_not_allowed"] = call("DELETE", "/api/v1/latest", token=tok)[:2]
    errs["bad_request"] = call("POST", "/api/v1/auth/login", body=[1])[:2]
    # 限速：同一来源加邮箱登录错到上限
    for _ in range(12):
        st, body, resp = call("POST", "/api/v1/auth/login", body={"email": "limit@example.com", "password": "wrong password!!"})
        if st == 429:
            errs["rate_limited"] = (st, body, resp.headers.get("Retry-After"))
            break
    assert "rate_limited" in errs
    r["errors"] = errs
    return r


# ---------------------------------------------------------------- 解析：字段逐个对上

def test_解析真实返回体_字段逐个对上(probe, rec):
    out = probe.run({"auth": [rec["register"], rec["login"]], "session": [rec["session"]],
                     "catalog": [rec["catalog0"], rec["catalog"]], "following": [rec["put"], rec["delete"]],
                     "latest": rec["latest_pages"], "days": ["2026-11-05", "", "2026-1", "x-y-z"]})
    for got, raw in zip(out["auth"], [rec["register"], rec["login"]]):
        want = json.loads(raw)
        assert got["token"] == want["token"] and got["email"] == want["account"]["email"] and got["expires"] == want["expires_at"]
    assert out["auth"][0]["email"] == "new@example.com"
    want = json.loads(rec["session"])
    assert out["session"][0] == {"email": want["account"]["email"], "expires": want["expires_at"]}
    for got, raw in zip(out["catalog"], [rec["catalog0"], rec["catalog"]]):
        want = json.loads(raw)["subscriptions"]
        assert [x["id"] for x in got] == [x["id"] for x in want]
        for g, w in zip(got, want):
            assert (g["name"], g["kind"], g["description"], g["following"], g["removed"]) == \
                   (w["name"], w["kind"], w.get("description", ""), w["following"], w["removed"])
    assert any(x["following"] for x in out["catalog"][1]) and any(x["removed"] for x in out["catalog"][1])
    assert [bool(json.loads(x)["following"]) for x in (rec["put"], rec["delete"])] == out["following"] == [True, False]
    items, nexts = [], []
    for got, raw in zip(out["latest"], rec["latest_pages"]):
        want = json.loads(raw)
        assert got["next"] == want["next_before"]
        assert len(got["items"]) == len(want["items"])
        for g, w in zip(got["items"], want["items"]):
            assert g == {k: w[k] for k in ("sub_id", "sub_name", "kind", "title", "date", "path", "episode_files") if k in w}
        items += got["items"]
        nexts.append(got["next"])
    assert nexts[-1] is None and all(n for n in nexts[:-1])
    assert len({x["path"] for x in items}) == len(items) == 4      # 翻页不重不漏
    assert any(set(x.get("episode_files", {})) == {"note", "speech", "transcript"} for x in items)
    assert any(x["date"] == "" for x in items)                       # date 为空的照样解析
    assert out["days"] == ["11月5日", "", "", ""]


def test_解析_缺字段或不是JSON_报看不懂(probe):
    out = probe.run({"auth": ['{"token": "t"}', "not json", '{"token": "", "expires_at": 1, "account": {"email": "a@b.c"}}'],
                     "catalog": ['{"subscriptions": [{"name": "x"}]}', "[]"], "latest": ['{"items": [{"title": "t"}]}']})
    for k in ("auth", "catalog", "latest"):
        assert all(x == {"error": "badResponse"} for x in out[k]), k


# ---------------------------------------------------------------- 请求：打给真实服务端

def _call_real(world, spec, host=DOMAIN):
    u = urlsplit(spec["url"])
    assert u.hostname == host and u.scheme == "https"
    path = u.path + (("?" + u.query) if u.query else "")
    h = {"Host": host, **{k: v for k, v in spec["headers"].items() if k in ("Authorization", "Accept")}}
    kw = {"headers": h, "environ_base": {"REMOTE_ADDR": "127.0.0.1"}}
    if spec["body"]:
        kw["data"], kw["content_type"] = spec["body"], spec["headers"]["Content-Type"]
    return world["c"].c.open(path, method=spec["method"], **kw)


def test_Swift拼的请求_真实服务端都认(probe, rec):
    world, tok = rec["world"], rec["token"]
    items = []
    for raw in rec["latest_pages"]:
        items += json.loads(raw)["items"]
    article = next(x for x in items if x["path"].endswith("20261105_文章一.md"))["path"]
    img = "Spark/信息/订阅一/attachments/x 图.png"
    assert probe.run({"images": [[article, "attachments/x%20图.png"]]})["images"][0] == img
    cases = [{"address": DOMAIN, "kind": "session", "token": tok}, {"address": DOMAIN, "kind": "catalog", "token": tok},
             {"address": DOMAIN, "kind": "latest", "token": tok, "limit": 1},
             {"address": DOMAIN, "kind": "latest", "token": tok, "limit": 1, "before": json.loads(rec["latest_pages"][0])["next_before"]},
             {"address": DOMAIN, "kind": "follow", "token": tok, "id": "t1", "on": True},
             {"address": DOMAIN, "kind": "follow", "token": tok, "id": "t1", "on": False},
             {"address": DOMAIN, "kind": "file", "token": tok, "path": article},
             {"address": DOMAIN, "kind": "image", "token": tok, "path": img},
             {"address": DOMAIN, "kind": "login", "email": EMAIL_A, "password": PW}]
    specs = probe.run({"requests": cases})["requests"]
    for case, spec in zip(cases, specs):
        r = _call_real(world, spec)
        assert r.status_code == 200, (case["kind"], r.status_code, r.get_data(as_text=True)[:100])
    assert specs[0]["headers"]["Authorization"] == f"Bearer {tok}"
    assert specs[1]["headers"].get("Accept") == "application/json"
    # 翻页：第二页的 before 原样放进网址，拿到的跟录的第二页一样
    assert json.loads(_call_real(world, specs[3]).get_data(as_text=True)) == json.loads(rec["latest_pages"][1])
    assert _call_real(world, specs[6]).get_data(as_text=True).startswith("# 文章一")
    ri = _call_real(world, specs[7])
    assert ri.headers["Content-Type"].startswith("image/png") and ri.get_data() == _png()


def test_请求里绝不出现token_Authorization格式(probe):
    tok = "SeCr3t-T0ken_abc.def~"
    cases = [{"address": "cloud.example.com", "kind": k, "token": tok} for k in ("session", "logout", "catalog", "latest")]
    cases += [{"address": "cloud.example.com", "kind": "latest", "token": tok, "before": "a b&c=d+e/中", "limit": 200},
              {"address": "cloud.example.com", "kind": "follow", "token": tok, "id": "a/b c?d", "on": True},
              {"address": "cloud.example.com", "kind": "file", "token": tok, "path": "Spark/播客/x y&z=1+2.md"},
              {"address": "127.0.0.1:8123", "kind": "catalog", "token": tok}, {"address": "cloud.example.com", "kind": "login"}]
    specs = probe.run({"requests": cases})["requests"]
    for case, s in zip(cases, specs):
        u = urlsplit(s["url"])
        assert tok not in s["url"] and "token" not in u.query.lower() and "token" not in u.path.lower(), s["url"]
        if case["kind"] == "login":
            assert "Authorization" not in s["headers"]
        else:
            assert s["headers"]["Authorization"] == f"Bearer {tok}"
            assert tok not in s["body"]
    assert specs[0]["url"] == "https://cloud.example.com/api/v1/auth/session"
    assert specs[4]["url"] == "https://cloud.example.com/api/v1/latest?limit=200&before=a%20b%26c%3Dd%2Be%2F%E4%B8%AD"
    assert specs[5]["url"] == "https://cloud.example.com/api/v1/follows/a%2Fb%20c%3Fd" and specs[5]["method"] == "PUT"
    assert specs[6]["url"].endswith("/public/file?path=Spark%2F%E6%92%AD%E5%AE%A2%2Fx%20y%26z%3D1%2B2.md")
    assert specs[7]["url"].startswith("http://127.0.0.1:8123/api/v1/")           # 回环：http，可带端口
    assert all(s["url"].startswith("https://") for i, s in enumerate(specs) if i != 7)
    login = json.loads(specs[8]["body"])
    assert login == {"device_name": "iPhone", "email": "a@b.c", "password": "pw"}


def test_网址参数叫token或access_token_一律拒绝(probe):
    out = probe.run({"requests": [{"address": "cloud.example.com", "kind": "tokenQuery", "name": n} for n in ("token", "access_token", "TOKEN", "Access_Token")]
                     + [{"address": "cloud.example.com", "kind": "tokenQuery", "name": "tokens"}]})["requests"]
    assert all(x.get("error") == "forbiddenQuery" for x in out[:4])
    assert "url" in out[4]


# ---------------------------------------------------------------- 地址

ADDR = [
    ("cloud.example.com", "cloud.example.com"), ("https://cloud.example.com", "cloud.example.com"),
    ("HTTPS://Cloud.Example.COM/", "cloud.example.com"), ("  https://cloud.example.com///  ", "cloud.example.com"),
    ("cloud.example.com.", "cloud.example.com"), ("a-b.c1.example.org", "a-b.c1.example.org"),
    ("127.0.0.1", "127.0.0.1"), ("localhost", "localhost"), ("http://localhost", "localhost"), ("http://127.0.0.1:8123/", "127.0.0.1:8123"),
    ("[::1]", "[::1]"), ("http://[::1]:9000", "[::1]:9000"), ("LOCALHOST:80", "localhost:80"),
]
ADDR_BAD = [
    ("", "empty"), ("   ", "empty"), ("https://", "empty"), ("///", "empty"),
    ("http://cloud.example.com", "notHTTPS"), ("ftp://cloud.example.com", "notHTTPS"), ("ssh://x.y", "notHTTPS"),
    ("cloud.example.com:8443", "hasPort"), ("https://cloud.example.com:443", "hasPort"), ("cloud.example.com:abc", "hasPort"),
    ("cloud.example.com/api", "hasPath"), ("https://cloud.example.com/a/b", "hasPath"),
    ("8.8.8.8", "isIP"), ("192.168.1.5", "isIP"), ("[2001:db8::1]", "isIP"),
    ("user@cloud.example.com", "badChars"), ("cloud.example.com?x=1", "badChars"), ("cloud.example.com#a", "badChars"),
    ("cloud example.com", "badChars"), ("云端.example.com", "badChars"), ("cloud.example.com\\x", "badChars"),
    ("-a.example.com", "badChars"), ("a-.example.com", "badChars"), ("a..example.com", "badChars"), (".example.com", "badChars"),
    ("localdomain", "badChars"), ("example.123", "badChars"), ("a%2eb.com", "badChars"), ("[::1", "badChars"), ("::1", "badChars"),
    ("0x7f.1", "isIP"), ("0x7f000001", "isIP"), ("2130706433", "isIP"), ("1.2.3", "isIP"), ("01.02.03.04", "isIP"), ("a.0x1", "isIP"),
    ("0177.0.0.1", "isIP"), ("1.2.3.4.5", "isIP"), ("10.0.0.0x1", "isIP"), ("017700000001", "isIP"), ("203.0.113.7", "isIP"),
    ("999.1.1.1", "isIP"), ("[::2]", "isIP"), ("[fe80::1]", "isIP"), ("[2001:db8::1]:443", "isIP"),
    ("127.0.0.1:0", "hasPort"), ("127.0.0.1:99999", "hasPort"), ("a" * 64 + ".com", "badChars"), ("a.com\n.evil.com", "badChars"),
]


def test_地址规范化_各边界(probe):
    out = probe.run({"normalize": [a for a, _ in ADDR] + [a for a, _ in ADDR_BAD]})["normalize"]
    for (raw, want), got in zip(ADDR, out):
        assert "problem" not in got, raw
        assert got["id"] == want, raw
        loop = got["host"] in ("127.0.0.1", "::1", "localhost")
        assert got["loopback"] == loop and got["scheme"] == ("http" if loop else "https")
        assert got["base"].startswith(got["scheme"] + "://")
        if not loop:
            assert got["port"] == -1
    for (raw, want), got in zip(ADDR_BAD, out[len(ADDR):]):
        assert got.get("problem") == want, (raw, got)
        assert got["message"]


def test_http只给回环地址(probe):
    out = probe.run({"normalize": ["http://cloud.example.com", "http://127.0.0.1", "http://localhost:81", "http://[::1]", "http://127.0.0.2"]})["normalize"]
    assert [("problem" in x) for x in out] == [True, False, False, False, True]


# ---------------------------------------------------------------- 密码长度（先 NFC，再数码点）

def test_密码长度_NFC后数码点(probe):
    e_acute = "e\u0301"
    cases = [e_acute * 600, "a" * 9, "a" * 10, "a" * 1024, "a" * 1025, "😀" * 10, "😀" * 9, "😀" * 1025, "é" * 10, e_acute * 9, e_acute * 10,
             "한" * 10, "ᄒ\u1161\u11ab" * 10, "👨‍👩‍👧" * 3, ""]
    out = probe.run({"passwords": cases})["passwords"]
    n = [x["length"] for x in out]
    assert n[0] == 600 and out[0]["problem"] == ""                  # 600 个 e+U+0301，NFC 后 600 个码点，通过
    assert n[1] == 9 and out[1]["problem"]                          # 9 个码点：拒
    assert n[2] == 10 and out[2]["problem"] == ""
    assert n[3] == 1024 and out[3]["problem"] == ""
    assert n[4] == 1025 and out[4]["problem"]                       # 1025：拒
    assert n[5] == 10 and out[5]["problem"] == ""                   # emoji 按码点数（Swift 的 count 也是 10，但 UTF-16 是 20）
    assert n[6] == 9 and out[6]["problem"]
    assert n[7] == 1025 and out[7]["problem"]
    assert n[8] == 10 and n[9] == 9 and out[9]["problem"] and n[10] == 10   # 组合字符先合成，再数
    assert n[11] == 10 and n[12] == 10                              # 韩文：合成的音节 10 个；分开的 3 个字母 NFC 后合成 1 个，×10
    assert n[13] == 15 and out[13]["problem"] == "" and out[14]["problem"]  # 家庭 emoji：3 个码点加 2 个连接符 = 5，×3
    import unicodedata
    for s, got in zip(cases, n):
        assert got == len(unicodedata.normalize("NFC", s))          # 跟 Python 的 NFC 码点数一致（服务端的算法）


# ---------------------------------------------------------------- 错误码 → 中文

TEXT = {
    "login_failed": "邮箱或密码不对", "invite_invalid": "邀请码无效", "bad_email": "邮箱格式不对",
    "unauthorized": "登录过期了，请重新登录", "busy": "服务器正忙，过一会儿再试",
    "public_unavailable": "服务器还没准备好内容，过一会儿再试", "subscriptions_unavailable": "服务器还没准备好内容，过一会儿再试",
}
# 第一版会遇到的错误码（docs/cloud-api.md「错误」表）
V1_CODES = ["bad_host", "token_in_url", "bad_request", "bad_email", "weak_password", "invite_invalid", "bad_path", "bad_cursor",
            "unauthorized", "login_failed", "not_found", "method_not_allowed", "payload_too_large", "rate_limited", "internal_error",
            "busy", "public_unavailable", "subscriptions_unavailable"]
FALLBACK = "服务器没接受这个请求"


def test_错误码覆盖_文档错误表里第一版会遇到的每个code(probe):
    doc = (ROOT / "docs" / "cloud-api.md").read_text(encoding="utf-8")
    table = doc[doc.index("## 错误"):doc.index("## 防护")]
    for code in V1_CODES:
        assert f"`{code}`" in table, code
    out = probe.run({"codes": V1_CODES})["codes"]
    for code, text in zip(V1_CODES, out):
        assert text and FALLBACK not in text, code
        assert code not in text                                      # 不把英文代码露给用户
    assert dict(zip(V1_CODES, out))["weak_password"].count("10")
    for code, want in TEXT.items():
        assert dict(zip(V1_CODES, out))[code] == want


def test_真实错误返回体_文案_401清令牌的判定(probe, rec):
    errs = rec["errors"]
    order = ["login_failed", "login_failed_admin_like", "invite_invalid", "weak_password", "bad_email", "unauthorized", "bad_cursor", "bad_path",
             "not_found", "token_in_url", "bad_host", "method_not_allowed", "bad_request", "rate_limited"]
    payload = []
    for k in order:
        e = errs[k]
        payload.append([e[0], e[1], e[2] if len(e) > 2 else None])
    out = probe.run({"errors": payload})["errors"]
    for k, (st, body, *_), got in zip(order, [errs[k] for k in order], out):
        code = json.loads(body)["error"]["code"]
        want_code = "login_failed" if k == "login_failed_admin_like" else k
        assert code == want_code, k
        assert got["text"] and FALLBACK not in got["text"], k
        if k == "unauthorized":
            assert got["unauthorized"] and got["kind"] == "unauthorized"
        else:
            assert not got["unauthorized"], k
    by = dict(zip(order, out))
    assert by["login_failed"]["text"] == "邮箱或密码不对" == by["login_failed_admin_like"]["text"]
    assert by["invite_invalid"]["text"] == "邀请码无效"
    retry = int(errs["rate_limited"][2])
    assert retry > 0 and f"{retry} 秒" in by["rate_limited"]["text"]
    assert by["rate_limited"]["kind"] == f"api:429:rate_limited:{retry}"
    # 401 login_failed 不是「登录过期」：不清令牌
    assert not by["login_failed"]["unauthorized"]


def test_合成的错误体_503_500_413_没有Retry_After的429(probe):
    def body(code):
        return json.dumps({"error": {"code": code, "message": "x"}})
    cases = [[503, body("busy"), "2"], [503, body("public_unavailable"), None], [503, body("subscriptions_unavailable"), None],
             [500, body("internal_error"), None], [413, body("payload_too_large"), None], [429, body("rate_limited"), None],
             [502, "<html>bad gateway</html>", None], [418, "", None], [401, "", None], [401, body("login_failed"), None]]
    out = probe.run({"errors": cases})["errors"]
    assert out[0]["text"] == "服务器正忙，过一会儿再试"
    assert out[1]["text"] == out[2]["text"] == "服务器还没准备好内容，过一会儿再试"
    assert out[3]["text"] == "服务器出错了，过一会儿再试" and out[6]["text"] == "服务器出错了，过一会儿再试"
    assert out[5]["text"] == "试得太频繁了，请稍后再试"
    assert out[7]["text"].startswith(FALLBACK) and "418" in out[7]["text"]
    assert out[8]["unauthorized"] and out[9]["text"] == "邮箱或密码不对" and not out[9]["unauthorized"]
    assert "message" not in json.dumps(out)                          # 不露服务端原文


# ---------------------------------------------------------------- 路径

def test_public_file的path编码和合法性(probe):
    valid = ["Spark/播客/节目/单集.md", "Spark/信息/a b/x.md", "a.md", "Spark/a..b/c.md", "Spark/a.b/c.md"]
    bad = ["", "/abs.md", "~/x.md", "C:/x.md", "a\\b.md", "a//b.md", "a/", "Spark/.hidden.md", "./a.md", "../a.md", "a/../b.md", "a/./b.md",
           ".obsidian/x", "Spark/.x/y.md", "a\x00b", "a\nb", "a\u007fb", "x" * 1025]
    out = probe.run({"valid": valid + bad, "encode": ["a b/中&=+?#%", "AZaz09-._~", "", "../", "é"]})
    assert out["valid"] == [True] * len(valid) + [False] * len(bad)
    assert out["encode"] == ["a%20b%2F%E4%B8%AD%26%3D%2B%3F%23%25", "AZaz09-._~", "", "..%2F", "%C3%A9"]


def test_图片相对路径拼接_越界和点开头一律拒绝(probe):
    art = "Spark/信息/周刊/20261105_文章.md"
    cases = [
        (art, "attachments/x.png", "Spark/信息/周刊/attachments/x.png"),
        (art, "x.PNG", "Spark/信息/周刊/x.PNG"), (art, "a/b/c.jpg", "Spark/信息/周刊/a/b/c.jpg"), (art, "a.jpeg", "Spark/信息/周刊/a.jpeg"),
        (art, "a.gif", "Spark/信息/周刊/a.gif"), (art, "a.webp", "Spark/信息/周刊/a.webp"),
        (art, "attachments/x%20y.png", "Spark/信息/周刊/attachments/x y.png"), (art, "图%E7%89%87.png", "Spark/信息/周刊/图片.png"),
        ("a.md", "x.png", "x.png"),
        # 拒绝
        (art, "../x.png", ""), (art, "a/../x.png", ""), (art, "..%2Fx.png", ""), (art, "%2e%2e/x.png", ""), (art, "%2E%2E%2Fx.png", ""),
        (art, "a/%2e%2e/x.png", ""), (art, "./x.png", ""), (art, ".hidden.png", ""), (art, "a/.b/c.png", ""), (art, "a//b.png", ""),
        (art, "/etc/x.png", ""), (art, "%2Fetc%2Fx.png", ""), (art, "C:/x.png", ""), (art, "a\\b.png", ""), (art, "a%5Cb.png", ""),
        (art, "x.png?v=1", ""), (art, "x.png#a", ""), (art, "x%00.png", ""), (art, "x%0a.png", ""), (art, "%", ""), (art, "x%zz.png", ""),
        (art, "http://example.com/x.png", ""), (art, "https://example.com/x.png", ""), (art, "//example.com/x.png", ""),
        (art, "data:image/png;base64,AAAA", ""), (art, "javascript:x.png", ""),
        (art, "x.svg", ""), (art, "x.md", ""), (art, "x", ""), (art, "x.png.html", ""), (art, "attachments/", ""), (art, "", ""),
        ("../a.md", "x.png", ""), ("Spark/.x/a.md", "x.png", ""), ("", "x.png", ""),
    ]
    out = probe.run({"images": [[a, s] for a, s, _ in cases]})["images"]
    for (a, s, want), got in zip(cases, out):
        assert got == want, (a, s, got)
    names = probe.run({"cacheNames": ["a", "a/../b"]})["cacheNames"]
    import hashlib
    assert names == [hashlib.sha256(x.encode()).hexdigest() for x in ("a", "a/../b")]


# ---------------------------------------------------------------- 审查后加的运行时测试

def test_follow的id整段是点_编码成2E(probe):
    cases = [{"address": "cloud.example.com", "kind": "follow", "token": "T", "id": i, "on": True} for i in (".", "..", "...", "a.b", ".x")]
    urls = [x["url"] for x in probe.run({"requests": cases})["requests"]]
    base = "https://cloud.example.com/api/v1/follows/"
    assert urls == [base + "%2E", base + "%2E%2E", base + "...", base + "a.b", base + ".x"]


def test_竞态_旧请求的任何错误都当作丢弃(probe):
    ops = ["ok", "network", "tls", "redirect", "badResponse", "unauthorized", "api", "cancel"]
    cases = [{"op": op, "current": cur} for cur in (False, True) for op in ops]
    out = probe.run({"race": cases})["race"]
    stale, fresh = out[:len(ops)], out[len(ops):]
    assert stale == ["cancelled"] * len(ops)                        # 换了服务器或退出后：成功、各种网络错误、401 都静默丢弃
    assert fresh == ["ok", "network", "tls", "redirect", "badResponse", "unauthorized", "api:503:busy:-1", "cancelled"]


def _png_solid(w, h):
    import struct
    import zlib

    def ch(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    raw = b"".join(b"\x00" + b"\x20\x90\xd0" * w for _ in range(h))
    return b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + ch(b"IDAT", zlib.compress(raw, 9)) + ch(b"IEND", b"")


def test_云端图片_按屏幕宽度缩小再解码_超大像素直接放弃(probe):
    import base64
    small_file_big_pixels = base64.b64encode(_png_solid(6000, 3000)).decode()       # 文件很小，像素 1800 万
    tiny = base64.b64encode(_png_solid(40, 20)).decode()
    # 宽高写得极大的 PNG（只有头）：不能解
    import struct
    import zlib
    huge = bytearray(_png_solid(8, 8))
    huge[16:24] = struct.pack(">II", 30000, 30000)
    huge[29:33] = struct.pack(">I", zlib.crc32(bytes(huge[12:29])) & 0xffffffff)
    out = probe.run({"thumbs": [{"b64": small_file_big_pixels, "width": 1179}, {"b64": tiny, "width": 1179},
                                {"b64": base64.b64encode(bytes(huge)).decode(), "width": 1179}, {"b64": base64.b64encode(b"not an image").decode(), "width": 1179}],
                     "pixels": [[1, 1], [8000, 10000], [8001, 10000], [0, 5], [100000, 100000]]})
    t = out["thumbs"]
    assert (t[0]["w"], t[0]["h"]) == (1179, 590)                    # 缩到屏幕宽，等比
    assert (t[1]["w"], t[1]["h"]) == (40, 20)                       # 比屏幕窄的不放大
    assert t[2] == {"nil": True} and t[3] == {"nil": True}
    assert out["pixels"] == [True, True, False, False, False]       # 8000 万像素以内


# ---------------------------------------------------------------- 本地小 HTTP 服务：重定向、scheme、体积

HTTP_MAIN = r'''
import Foundation
enum NetGate { static func check() throws {} }
func errKind(_ e: Error) -> String {
    guard let e = e as? CloudError else { return "other" }
    switch e {
    case .unauthorized: return "unauthorized"
    case .api(let s, let c, _, _): return "api:\(s):\(c)"
    case .network: return "network"
    case .tls: return "tls"
    case .redirect: return "redirect"
    case .badResponse: return "badResponse"
    case .offlineFixture: return "offlineFixture"
    }
}
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [[String: Any]] = []
for c in input["cases"] as! [[String: Any]] {
    let spec = CloudRequestSpec(url: URL(string: c["url"] as! String)!, method: "GET",
                                headers: ["Authorization": "Bearer SECRET-TOKEN", "Accept": "*/*"], body: nil)
    do {
        let r = try await CloudHTTP.send(spec, maxBytes: c["max"] as? Int ?? 8_000_000)
        out.append(["ok": true, "status": r.status, "bytes": r.body.count])
    } catch { out.append(["error": errKind(error)]) }
}
print(String(decoding: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), as: UTF8.self))
'''


@pytest.fixture(scope="module")
def http_probe():
    return build("cloud_http", ["Shared/CloudCore.swift", "Shared/CloudHTTP.swift"], HTTP_MAIN)


class _Servers:
    def __init__(self):
        import http.server
        import threading
        self.seen = {"a": [], "b": []}
        outer = self

        def make(name):
            class H(http.server.BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def do_GET(self):
                    outer.seen[name].append((self.path, self.headers.get("Authorization")))
                    if self.path == "/redirect":
                        self.send_response(302)
                        self.send_header("Location", f"http://127.0.0.1:{outer.port_b}/target")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    elif self.path == "/ok":
                        body = b"hello"
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    elif self.path == "/declared-big":
                        self.send_response(200)
                        self.send_header("Content-Length", str(30_000_000))
                        self.end_headers()
                        self.wfile.write(b"x" * 65536)   # CFNetwork 收到一些正文才把响应头交给代理
                        self.wfile.flush()
                        import time
                        time.sleep(3)
                    elif self.path == "/stream-big":
                        self.send_response(200)
                        self.send_header("Transfer-Encoding", "chunked")
                        self.end_headers()
                        try:
                            for _ in range(60):
                                chunk = b"y" * 100_000
                                self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                                self.wfile.flush()
                            self.wfile.write(b"0\r\n\r\n")
                        except OSError:
                            pass
                    else:
                        self.send_response(200)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
            return H
        self.srv = {n: http.server.ThreadingHTTPServer(("127.0.0.1", 0), make(n)) for n in "ab"}
        self.port_a, self.port_b = (self.srv[n].server_address[1] for n in "ab")
        for s in self.srv.values():
            threading.Thread(target=s.serve_forever, daemon=True).start()

    def close(self):
        for s in self.srv.values():
            s.shutdown()
            s.server_close()


@pytest.fixture
def servers():
    s = _Servers()
    yield s
    s.close()


def test_运行时_302不跟随_只收到一个请求_令牌不到别的主机(http_probe, servers):
    a = servers.port_a
    out = http_probe.run({"cases": [{"url": f"http://127.0.0.1:{a}/redirect"}, {"url": f"http://127.0.0.1:{a}/ok"}]})
    assert out[0] == {"error": "redirect"}
    assert out[1] == {"ok": True, "status": 200, "bytes": 5}
    assert servers.seen["a"] == [("/redirect", "Bearer SECRET-TOKEN"), ("/ok", "Bearer SECRET-TOKEN")]
    assert servers.seen["b"] == []                                    # 跳转目标一个请求也没收到


def test_运行时_scheme检查_非https非回环一律不发(http_probe, servers):
    a = servers.port_a
    urls = ["http://example.com/x", "http://127.0.0.2:%d/ok" % a, "ftp://127.0.0.1/x", "file:///etc/hosts", "http://localhost.evil.test/x",
            "http://127.0.0.1.evil.test/x", "ws://127.0.0.1:%d/ok" % a]
    out = http_probe.run({"cases": [{"url": u} for u in urls]})
    assert out == [{"error": "network"}] * len(urls)
    assert servers.seen == {"a": [], "b": []}


def test_运行时_体积超限_声明太大不下载_流式超限中止(http_probe, servers):
    import time
    a = servers.port_a
    t0 = time.time()
    out = http_probe.run({"cases": [{"url": f"http://127.0.0.1:{a}/declared-big", "max": 20_000_000},
                                    {"url": f"http://127.0.0.1:{a}/stream-big", "max": 1_000_000},
                                    {"url": f"http://127.0.0.1:{a}/stream-big", "max": 20_000_000}]})
    assert out[0] == {"error": "badResponse"}                          # Content-Length 30 MB：看到头就放弃
    assert out[1] == {"error": "badResponse"}                          # 没有长度的流：超过上限就中止
    assert out[2] == {"ok": True, "status": 200, "bytes": 6_000_000}
    assert time.time() - t0 < 2.9                                      # 没等那个卡住的连接


# ---------------------------------------------------------------- 静态检查

def _strip(line):
    """去掉行尾的 // 注释，字符串里的 // 保留"""
    in_str, i = False, 0
    while i < len(line):
        c = line[i]
        if in_str:
            if c == "\\":
                i += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "/" and line[i:i + 2] == "//":
            return line[:i]
        i += 1
    return line


def _code(name):
    """(行号, 去掉注释的代码行)。整行注释、行尾注释去掉，字符串原样保留"""
    out = []
    for i, line in enumerate(_path(name).read_text(encoding="utf-8").split("\n"), 1):
        if line.strip().startswith("//"):
            continue
        out.append((i, _strip(line)))
    return out


def _text(name):
    return "\n".join(l for _, l in _code(name))


def _block(text, header):
    """从 header 开始取一个花括号配对的块（含 header 行）"""
    i = text.index(header)
    j = text.index("{", i)
    depth = 0
    for k in range(j, len(text)):
        depth += {"{": 1, "}": -1}.get(text[k], 0)
        if depth == 0:
            return text[i:k + 1]
    raise ValueError(header)


ALL_CLOUD = ["CloudCore.swift", "CloudClient.swift", "CloudHTTP.swift", "CloudViews.swift", "CloudClipFlow.swift", "CloudShare.swift"]


def test_静态_strip_注释和字符串():
    assert _strip('let a = "x // y" // c') == 'let a = "x // y" '
    assert _strip('let u = "https://x" + "\\" // no"') == 'let u = "https://x" + "\\" // no"'
    assert _strip("// whole") == ""


def test_静态_令牌只经钥匙串_不落盘_UserDefaults白名单():
    client = _text("CloudClient.swift")
    store = _block(client, "enum CloudTokenStore")
    assert 'static let productionService = "spark.cloud.token"' in store
    assert "kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly" in store and "kSecClassGenericPassword" in store
    assert "kSecAttrSynchronizable" not in store and "kSecAttrAccount" in store
    rest = client.replace(store, "")
    for name in ALL_CLOUD + ["CloudFixtureStub.swift"]:
        t = rest if name == "CloudClient.swift" else _text(name)
        assert not re.search(r"\bSecItem\w+\(|\bkSec\w+", t), f"{name} 钥匙串只在 CloudTokenStore 里碰"
    cache = _block(client, "enum CloudCache")
    write_fn = _block(cache, "static func write(")
    for name in ALL_CLOUD:
        t = _text(name)
        if name == "CloudClient.swift":
            t = t.replace(write_fn, "")
        if name == "CloudHTTP.swift":
            # M7 导出：下载代理把系统的临时文件移到自己的临时文件名下（只此一处，zip 之后由调用的人移到用户选的位置）
            fin = _block(t, "func urlSession(_ session: URLSession, downloadTask: URLSessionDownloadTask, didFinishDownloadingTo")
            assert fin.count("moveItem(at: location, to: dest)") == 1 and "temporaryDirectory" in fin
            t = t.replace(fin, "")
        # 磁盘写入只有 CloudCache.write 一处
        assert not re.search(r"\.write\(to:|\.write\(contentsOf|createFile|\.moveItem|\.copyItem|\.replaceItem|OutputStream|FileHandle\(forWriting", t), name
        assert not re.search(r"\b(print|debugPrint|NSLog|os_log|dump)\(|Logger\(|CrashLog|\.logger\b|Logger\b", t), f"{name} 新代码不写日志、崩溃记录"
    assert re.findall(r"data\.write\(to: [^\n]*options: \.atomic", write_fn) and write_fn.count(".write(to:") == 1
    # 缓存只写服务端发来的内容：每个调用的最后一个实参是 r.body
    calls = re.findall(r"CloudCache\.write\(([^\n]*)\)", client.replace(write_fn, ""))
    assert len(calls) == 4, calls
    for c in calls:
        assert re.fullmatch(r"ep\.id, (key|\"latest\.json\"|\"catalog\.json\"), r\.body", c), c
    # UserDefaults：只许三个键，写进去的只有地址、邮箱、到期时刻
    keys = re.search(r"private enum Key \{(.*?)\}", client, re.S).group(1)
    assert sorted(re.findall(r'"([^"]+)"', keys)) == ["cloud.email", "cloud.expires", "cloud.host"]
    for name in ALL_CLOUD:
        for n, line in _code(name):
            if re.search(r"UserDefaults|AppStorage|SceneStorage|\bd\.setValue\(|\.removeObject|\.set\(|\bforKey:", line):
                if "let d = UserDefaults.standard" in line or "private enum Key" in line:
                    continue
                if '@AppStorage("cloud.tab") private var tabRaw' in line:     # 云端页选了哪一栏（界面偏好，不是账号数据）
                    continue
                m = re.search(r"\b(?:d|UserDefaults\.standard)\.(set|removeObject|string|double)\(([^\n]*?)(?:, )?forKey: Key\.(host|email|expires)\)", line) or \
                    re.search(r"\bd\.removeObject\(forKey: Key\.(host|email|expires)\)", line)
                assert m, f"{name}:{n} UserDefaults 只许存 host、email、expires：{line.strip()}"
                if m.group(1) == "set":
                    assert m.group(2) in ("ep.id", "email", "auth.expiresAt.timeIntervalSince1970"), f"{name}:{n} {line.strip()}"
    # 会话对象不持有令牌；Authorization 只在 CloudRequest.make 写一处
    session = _block(client, "final class CloudSession")
    assert not re.search(r"^    (private\(set\) )?(var|let)\s+token\b", session, re.M)
    core = _text("CloudCore.swift")
    assert core.count('"Bearer "') == 1 and 'h["Authorization"]' in core
    for name in ["CloudClient.swift", "CloudHTTP.swift", "CloudViews.swift"]:
        assert 'Bearer' not in _text(name).replace('hasPrefix("Bearer ")', ""), name


def test_静态_http只有回环分支能产生():
    core = _text("CloudCore.swift")
    assert 'var scheme: String { isLoopback ? "http" : "https" }' in core
    assert len(re.findall(r"\bscheme\s*=", core)) == 1 and "c.scheme = scheme" in core       # 拼网址只用 scheme 属性
    lits = {}
    # CloudShare.swift 只核对剪藏文件头里的原链接是不是 http(s) 网址（同服务端 link_of），不拼请求、不联网
    share = _text("CloudShare.swift")
    assert "URL(" not in share and "CloudRequest" not in share and "CloudHTTP" not in share and "URLSession" not in share
    for name in [n for n in ALL_CLOUD if n != "CloudShare.swift"]:
        for n, line in _code(name):
            for m in re.finditer(r'"http"', line):
                lits.setdefault(name, []).append(line.strip())
            for m in re.finditer(r"http://[^\s\"]*", line):
                assert re.match(r"http://(127\.0\.0\.1|localhost|\[::1\])", m.group(0)), f"{name}:{n} {m.group(0)}"
    assert lits == {"CloudCore.swift": ['var scheme: String { isLoopback ? "http" : "https" }', 'case "http": sawHTTP = true'],
                    "CloudHTTP.swift": ['guard spec.url.scheme == "https" || (spec.url.scheme == "http" && CloudAddress.loopbackHosts.contains(host)) else { throw CloudError.network }']}, lits
    plist = (ROOT / "apps/mobile-ios/SparkInfo.plist").read_text(encoding="utf-8")
    assert "NSAllowsArbitraryLoads" not in plist and "NSExceptionAllowsInsecureHTTPLoads" not in plist


def test_静态_URLSession拒绝重定向_不缓存_证书照常校验():
    http = _text("CloudHTTP.swift")
    redir = _block(http, "final class CloudCollector")
    assert "willPerformHTTPRedirection" in redir and "completionHandler(nil)" in redir and "completionHandler(request)" not in redir
    send = _block(http, "enum CloudHTTP")
    for need in ["URLSessionConfiguration.ephemeral", "cfg.urlCache = nil", "cfg.requestCachePolicy = .reloadIgnoringLocalCacheData",
                 "cfg.httpCookieStorage = nil", "cfg.urlCredentialStorage = nil", "cfg.httpShouldSetCookies = false",
                 "delegate: collector", "timeoutInterval: spec.timeout ?? CloudRequest.timeout",
                 "cfg.timeoutIntervalForRequest = spec.timeout ?? CloudRequest.timeout",
                 "cfg.timeoutIntervalForResource = spec.timeout ?? CloudRequest.timeout",
                 "try NetGate.check()"]:
        assert need in send, need
    # 放宽等待时间的只有推荐剪藏的建草稿、传图、发布三步，和「我的」上传一个文件（都是上传大），别的请求照旧 CloudRequest.timeout
    core = _text("CloudCore.swift")
    assert core.count("spec.timeout = uploadTimeout") == 4 and core.count(".timeout = ") == 5      # 第 5 个：GET /account 问一次，10 秒（M7）
    assert "spec.timeout = 10" in _block(core, "static func account(")
    assert "spec.timeout = uploadTimeout" in _block(core, "static func privateUpload(")
    assert "static let timeout: TimeInterval = 30" in core
    assert "h.expectedContentLength > Int64(maxBytes)" in redir and "dataTask.cancel()" in redir
    assert send.index("try NetGate.check()") < send.index("URLRequest(") < send.index("session.dataTask(with:")
    assert "(300..<400).contains(h.statusCode)" in redir and "CloudError.redirect" in redir
    for name in ALL_CLOUD + ["CloudFixtureStub.swift"]:
        t = _text(name)
        assert "URLSession.shared" not in t, name
        for bad in ["didReceive challenge", "serverTrust", "SecTrust", "allowsInvalid", "NSAllowsArbitraryLoads", "useCredential"]:
            assert bad not in t, (name, bad)
    assert "static let timeout: TimeInterval = 30" in _text("CloudCore.swift")


def test_静态_云端内容不进笔记库_搜索_最新页_同步():
    mentions = {p.name for p in [*SPARK.glob("*.swift"), *SHARED.glob("*.swift")] if re.search(r"\bCloud(Store|Session|View|ArticleRef|ArticleView|Cache|HTTP|Path|Parse|Request|Image|Race)\b|mdCloudImage", p.read_text(encoding="utf-8"))}
    assert mentions <= {"CloudCore.swift", "CloudClient.swift", "CloudHTTP.swift", "CloudViews.swift", "CloudFixtureStub.swift", "SparkApp.swift", "MeView.swift", "Markdown.swift",
                        "CloudClipFlow.swift", "CloudNotesViews.swift", "CloudAccountViews.swift"}, mentions
    for n in ["Vault.swift", "LibrarySearch.swift", "LatestView.swift", "DeviceSync.swift", "Library.swift", "LocalNotes.swift", "ServerLink.swift"]:
        assert n not in mentions, n
    for name in ALL_CLOUD + ["CloudFixtureStub.swift"]:
        t = _text(name)
        if name == "CloudFixtureStub.swift":
            t = t.replace('("GET", "/private/tree")', "").replace('("GET", "/private/file")', "")
            # v0.4：用量、回收区的样例返回；写、恢复、彻底删除一律 offlineFixture（tests/test_cloud_mine_client.py）
            t = t.replace('("GET", "/private/usage")', "").replace('("GET", "/private/trash")', "")
            t = t.replace('("PUT", "/private/file"), ("DELETE", "/private/file")', "").replace('path.hasPrefix("/private/trash/")', "")
        if name == "CloudCore.swift":       # v0.4：「我的」的用量、上传（只新建）、移到回收区、回收区，请求只在 CloudRequest 这六个函数里拼
            for fn in ["static func privateUsage(", "static func privateUpload(", "static func privateTrash(",
                       "static func privateTrashRestore(", "static func privateTrashPurge(", "static func privateDelete("]:
                t = t.replace(_block(t, fn), "")
        if name == "CloudViews.swift":      # 我的（云端私有区）只读：只有这两个 GET 请求路径，别的 /private 不许出现（test_cloud_tab_ios.py 查没有写、删）
            t = t.replace('path: "/private/tree"', "").replace('path: "/private/file"', "")
        for bad in ["Vault.root", "@Environment(Vault.self)", "vault.", "LibrarySearch", "Outbox", "ServerTasks", "ClipProcessor", "/private"]:
            assert bad not in t, (name, bad)
    lib = (SPARK / "LibraryView.swift").read_text(encoding="utf-8")
    assert "CloudShelf" not in lib and "cloudTab" not in lib                  # 云端已搬到底栏（细查在 test_cloud_tab_ios.py）
    view = _text("CloudViews.swift")
    art = view[view.index("struct CloudArticleView"):]
    # 正文只读：不能改文章、不进本地阅读器。M6 起读公共文章能划线、批注，但那是存到服务器的笔记（CloudNotesAPI），不写文件
    assert "mdEdit" not in art and "ReaderShell" not in art and "DocEdits" not in art
    assert "/Vault" not in art and "Vault.shared" not in art and "vault." not in art
    assert ".environment(\\.mdOfflineOnly, true)" in art


def test_静态_登录过期_换地址_退出_清干净():
    client = _text("CloudClient.swift")
    session = _block(client, "final class CloudSession")
    a = _block(session, "func authed(")
    assert "failure(r)" in a and "r.status == 401" in _block(session, "private func failure(") and "expire()" in _block(session, "private func failure(")
    e = _block(session, "func expire()")
    assert "clearAll(keepNotice: true)" in e and "CloudError.unauthorized.text" in e
    c = _block(session, "private func clearAll")
    for need in ["CloudTokenStore.delete(account: ep.id)", "CloudCache.clearAll()", "CloudStore.shared.reset()", "forgetProfile()", "loggedIn = false"]:
        assert need in c, need
    s = _block(session, "func setAddress")
    assert "clearAll(keepNotice: false)" in s
    # 修 2：新地址对应的旧令牌（重装后钥匙串里留着的）在设新地址前删掉
    assert s.index("CloudTokenStore.delete(account: ep.id)") < s.index("endpoint = ep")
    init = _block(session, "private init()")
    assert "CloudTokenStore.deleteAll()" in init                         # 没有 cloud.host：钥匙串里这个 service 下的全删（只 iOS，见下一个测试）
    assert init.index("CloudTokenStore.deleteAll()") > init.index("Key.host")
    # 修 5：退出先清本机，再在后台请服务端作废
    lo = _block(session, "func logout()")
    assert "async" not in lo.split("{")[0]
    assert lo.index("clearAll(keepNotice: false)") < lo.index("generation += 1") < lo.index("CloudHTTP.send")
    assert "Task.detached" in lo and "try?" in lo
    # 修 1：authed 和 finishAuth 都经 CloudRace.guarded，不在 send 外面单独比 generation
    for fn in (a, _block(session, "private func finishAuth")):
        assert "CloudRace.guarded" in fn and "CloudHTTP.send" in fn
        assert fn.index("CloudRace.guarded") < fn.index("CloudHTTP.send")
    # 修 11：钥匙串暂时读不了（首次解锁前）不当成没有令牌，不清资料
    store = _block(client, "enum CloudTokenStore")
    assert "return .unavailable" in store and re.search(r"enum Lookup[^\n]*unavailable", store)
    look = _block(session, "private func applyLookup")
    assert "applyLookup(CloudTokenStore.lookup(account: ep.id))" in init
    assert re.search(r"case \.unavailable:[^\n]*keychainLocked = true", look) and not re.search(r"case \.unavailable:[^\n]*forgetProfile", look)
    assert re.search(r"case \.missing:[^\n]*forgetProfile\(\)", look)
    tf = _block(session, "private func tokenFor(")
    assert re.search(r"case \.unavailable[^\n]*\n?[^\n]*CloudError\.network", tf) and "keychainLocked = true" in tf
    # 数据层：旧请求的取消不改界面
    store_cls = _block(client, "final class CloudStore")
    sf = _block(store_cls, "func setFollow")
    assert re.search(r"catch is CancellationError \{\s*return", sf)
    # 修 10：图片声明太大不下载
    assert "20_000_000" in client and "maxBytes: 20_000_000" in client


def test_静态_界面_重取_不重建List_文章退回():
    view = _text("CloudViews.swift")
    shelf = _block(view, "struct CloudView")
    assert re.search(r"\.task\(id: [^\n]*latestLoaded", shelf)           # 修 4：关注变了，最新重取
    art = _block(view, "struct CloudArticleView")
    assert "session.generation" in art and "dismiss()" in art and ".onChange(of: session.generation" in art   # 修 7
    assert "CloudPullRefresh" not in view                               # 修 6：不再用会换视图标识的 if/else 修饰器
    assert len(re.findall(r"\.refreshable\s*\{", shelf)) == 1 and "store.reloadLatest()" in shelf
    md = _text("Markdown.swift")
    cloud = md[md.index("if offline, let cloudImage"):md.index("if offline {")]
    assert "CloudImage.thumbnail" in cloud and "UIImage(data:" not in cloud   # 修 3
    # 云端文章里的公式文章不显示云端图片：记进暂不做
    todo = (ROOT / "apps/mobile-ios/暂不做.md").read_text(encoding="utf-8")
    assert "云端" in todo and "公式" in todo


def test_静态_样例库模式不联网_替身只在DEBUG():
    stub = _path("CloudFixtureStub.swift").read_text(encoding="utf-8")
    assert stub.startswith("#if DEBUG") and stub.rstrip().endswith("#endif")
    assert not re.search(r"URLSession|URLRequest|NWConnection", stub)
    http = _path("CloudHTTP.swift").read_text(encoding="utf-8")
    i = http.index("static func send(")
    seg = http[i:http.index("var req = URLRequest", i)]
    assert "#if DEBUG\n        if Fixture.isOn { return try CloudFixtureStub.respond(spec) }\n        #endif" in seg
    assert seg.index("CloudFixtureStub.respond") < seg.index("try NetGate.check()")


def test_静态_LLM请求的UserAgent只写Spark_1_0():
    src = (SPARK / "LLM.swift").read_text(encoding="utf-8")
    uas = re.findall(r'setValue\(([^\n]*?), forHTTPHeaderField: "User-Agent"\)', src)
    assert uas == ['"Spark/1.0"']                                    # 只有这一处，只写这个，不带设备、系统、版本、身份
    assert src.index('"User-Agent"') < src.index("for (k, v) in headers")   # 在调用方的自定义头之前设
    assert "UIDevice" not in src and "systemVersion" not in src and "CFBundleShortVersionString" not in src


def test_IP地址_钥匙串account和缓存文件夹名不涉及(probe):
    """IP 一律被拒，不会产生 account；回环带端口的 id 含冒号、方括号，缓存文件夹名要换成安全字符（CloudCache.folder）"""
    out = probe.run({"normalize": ["203.0.113.7", "https://203.0.113.7", "[::1]:9000", "127.0.0.1:8123", "cloud.example.com"]})["normalize"]
    assert out[0]["problem"] == out[1]["problem"] == "isIP"
    assert [x["id"] for x in out[2:]] == ["[::1]:9000", "127.0.0.1:8123", "cloud.example.com"]
    client = _text("CloudClient.swift")
    folder = _block(_block(client, "enum CloudCache"), "private static func folder(")
    assert "$0.isLetter || $0.isNumber || $0 == \".\" || $0 == \"-\" ? $0 : \"_\"" in folder         # 冒号、方括号 → 下划线
    assert "kSecAttrAccount as String: account" in client                                                # account 直接用 endpoint.id


KEY_NAMES = {"spark-export.zip", "spark.cloud.token", "cloud.host", "cloud.email", "cloud.expires", "cloud.tab", "doc.text", "doc.richtext", "square.and.arrow.up", "note.text"}   # doc.text 等是 SF Symbol 名     # 钥匙串 service 和 UserDefaults 键名，不是域名


def test_静态_Cloud代码里没有域名字面量():
    allowed = re.compile(r"(^|[./@])(example\.(com|org|net)|localhost)$|^127\.0\.0\.1$")
    for name in ALL_CLOUD + ["CloudFixtureStub.swift"]:
        for n, line in _code(name):
            for lit in re.findall(r'"([^"\n]*)"', re.sub(r"\\\([^)]*\)", "", line)):     # 字符串里的 \(...) 插值是代码，不算字面量
                for host in re.findall(r"(?:https?://)?((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})", lit):
                    if re.fullmatch(r"[\w-]+\.(swift|md|json|png|jpg|jpeg|gif|webp|img|txt)", host) or host in KEY_NAMES:
                        continue
                    assert allowed.search(host), f"{name}:{n} 域名字面量：{host}"


def _ifdef_regions(text, cond):
    """返回 `#if <cond>` 到配对 `#endif` 之间的文本（不含 #else 之后的部分）。支持嵌套 #if。"""
    out, lines, i = [], text.split("\n"), 0
    while i < len(lines):
        if lines[i].strip() == f"#if {cond}":
            depth, buf, j, in_else = 1, [], i + 1, False
            while j < len(lines) and depth:
                t = lines[j].strip()
                if t.startswith("#if"):
                    depth += 1
                elif t == "#endif":
                    depth -= 1
                    if not depth:
                        break
                elif t == "#else" and depth == 1:
                    in_else = True
                if not in_else:
                    buf.append(lines[j])
                j += 1
            out.append("\n".join(buf))
            i = j
        i += 1
    return out


def test_静态_钥匙串_macOS和iOS的差别():
    client = _text("CloudClient.swift")
    store = _block(client, "enum CloudTokenStore")
    # kSecMatchLimitAll 只在 #if os(macOS) 里
    assert "kSecMatchLimitAll" in store
    stripped = store
    for region in _ifdef_regions(store, "os(macOS)"):
        stripped = stripped.replace(region, "")
    assert "kSecMatchLimitAll" not in stripped
    assert any("kSecMatchLimitAll" in r for r in _ifdef_regions(store, "os(macOS)"))
    # init 里的 deleteAll 只在 #if os(iOS) 里
    init = _block(_block(client, "final class CloudSession"), "private init()")
    ios = _ifdef_regions(init, "os(iOS)")
    assert any("CloudTokenStore.deleteAll()" in r for r in ios)
    for region in ios:
        init = init.replace(region, "")
    assert "CloudTokenStore.deleteAll()" not in init
    # lookup：只有 errSecItemNotFound 是 missing，其余错误是 unavailable
    look = _block(store, "static func lookup(")
    assert re.search(r"status == errSecItemNotFound\s*\{\s*return \.missing", look)
    assert re.search(r"status != errSecSuccess\s*\{\s*return \.unavailable", look)
    # write：Duplicate 走 SecItemUpdate
    w = _block(store, "static func write(")
    assert "errSecDuplicateItem" in w and "SecItemUpdate" in w
    # delete 返回 OSStatus，清掉失败有提示
    assert re.search(r"static func delete\(account: String\) -> OSStatus", store)
    assert "keychainDeleteNotice" in _block(_block(client, "final class CloudSession"), "func setAddress")
    assert "keychainDeleteNotice" in _block(_block(client, "final class CloudSession"), "private func clearAll")
    # 我们写的 Security 查询一律不弹框
    assert "kSecUseAuthenticationUIFail" in store


def test_静态_service_Release下固定为正式值():
    store = _block(_text("CloudClient.swift"), "enum CloudTokenStore")
    dbg = _ifdef_regions(store, "DEBUG")
    assert len(dbg) == 1 and "serviceOverride" in dbg[0] and "setServiceForTesting" in dbg[0]
    rest = store.replace(dbg[0], "")
    assert "serviceOverride" not in rest and "setServiceForTesting" not in rest
    # #else 分支（Release）直接返回正式值
    assert re.search(r"#else\s*static var service: String \{ productionService \}\s*#endif", store)
    assert 'productionService = "spark.cloud.token"' in store


def test_make_app_签名脚本_不含身份信息_有退回分支():
    sh = (ROOT / "tools" / "make_app.sh").read_text(encoding="utf-8")
    assert "@" not in sh.replace('"$@"', "")
    assert not re.search(r"\b[A-Z0-9]{10}\b", sh), "不写 10 位团队号样式的字面量"
    assert "--sign -" in sh and "Apple Development:" in sh and "find-identity" in sh
    assert "没找到 Apple Development 证书，用临时签名。重新打包后 Spark Cloud 要重新登录；如果登录时提示令牌存不进钥匙串，请打开「钥匙串访问」，删除名为 spark.cloud.token 的条目" in sh
    import subprocess
    assert subprocess.run(["bash", "-n", str(ROOT / "tools" / "make_app.sh")]).returncode == 0


_SEC_H1 = "1111111111111111111111111111111111111111"
_SEC_H2 = "2222222222222222222222222222222222222222"
_SEC_H3 = "3333333333333333333333333333333333333333"
_SEC_CASES = {
    "名字带空格和括号": (
        f'  1) {_SEC_H1} "Apple Development: Name Surname (ABCDE12345)"\n     1 valid identities found\n', _SEC_H1),
    "前面有Developer_ID": (
        f'  1) {_SEC_H2} "Developer ID Application: Some Org (ZZZZZ99999)"\n'
        f'  2) {_SEC_H1} "Apple Development: Name Surname (ABCDE12345)"\n     2 valid identities found\n', _SEC_H1),
    "两个Apple_Development取第一个": (
        f'  1) {_SEC_H3} "Apple Development: A B (AAAAA11111)"\n'
        f'  2) {_SEC_H1} "Apple Development: C D (BBBBB22222)"\n     2 valid identities found\n', _SEC_H3),
    "没有身份": ("     0 valid identities found\n", ""),
    "前面有Apple_Distribution": (
        f'  1) {_SEC_H2} "Apple Distribution: Some Org (ZZZZZ99999)"\n'
        f'  2) {_SEC_H3} "Mac Developer: Old Name (YYYYY88888)"\n'
        f'  3) {_SEC_H1} "Apple Development: Name Surname (ABCDE12345)"\n     3 valid identities found\n', _SEC_H1),
    "只有别的类型没有Apple_Development": (
        f'  1) {_SEC_H2} "Developer ID Application: Some Org (ZZZZZ99999)"\n'
        f'  2) {_SEC_H3} "Apple Distribution: Some Org (ZZZZZ99999)"\n     2 valid identities found\n', ""),
}


@pytest.mark.parametrize("name", list(_SEC_CASES))
def test_make_app_选签名身份_假security_覆盖四种输出(name, tmp_path):
    import subprocess
    out, want = _SEC_CASES[name]
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (tmp_path / "out.txt").write_text(out, encoding="utf-8")
    fake = bindir / "security"
    fake.write_text(f'#!/bin/bash\ncat "{tmp_path}/out.txt"\n', encoding="utf-8")
    fake.chmod(0o755)
    sh = (ROOT / "tools" / "make_app.sh").read_text(encoding="utf-8")
    m = re.search(r"^pick_signing_identity\(\) \{.*?^\}", sh, re.S | re.M)
    assert m
    script = m.group(0) + '\nif id="$(pick_signing_identity)"; then echo "BRANCH=identity"; echo "ID=$id"; else echo "BRANCH=adhoc"; echo "ID="; fi\n'
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path)}
    r = subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode == 0, r.stderr
    lines = dict(l.split("=", 1) for l in r.stdout.strip().split("\n"))
    assert lines["ID"] == want
    assert lines["BRANCH"] == ("identity" if want else "adhoc")
    assert "Apple" not in r.stdout and "Name" not in r.stdout   # 不输出身份名


def test_静态_finishAuth写钥匙串失败_令牌放内存照常登录():
    """12-07 用户：Mac 上拒绝钥匙串授权，手动输邮箱密码也要能登录"""
    session = _block(_text("CloudClient.swift"), "final class CloudSession")
    fa = _block(session, "private func finishAuth")
    assert "memoryToken = CloudTokenStore.write(auth.token, account: ep.id) ? nil : (ep.id, auth.token)" in fa
    assert "throw" not in fa[fa.index("CloudTokenStore.write"):]          # 存不进不再报错
    assert "/auth/logout" not in fa and "keychainWriteError" not in session
    assert fa.index("CloudTokenStore.write") < fa.index("loggedIn = true")
    assert not re.search(r"CloudFormError\([^)]*token", session)
    # 内存令牌：authed 先用它（同一地址），logout 用它作废，clearAll 清掉（退出、换地址、401 都经 clearAll）
    au = _block(session, "private func tokenFor(")                          # M7：authed 和 authedDownload 共用的取令牌
    assert au.index("memoryToken") < au.index("CloudTokenStore.lookup") and "m.account == ep.id" in au
    assert "tokenFor(ep)" in _block(session, "func authed(") and "tokenFor(ep)" in _block(session, "func authedDownload(")
    assert "currentToken(ep)" in _block(session, "func logout()")
    assert "keychainLocked = false" in fa      # 内存登录后 retryKeychain 不能把人踢回登录卡片
    ct = _block(session, "private func currentToken")
    assert ct.index("memoryToken") < ct.index("CloudTokenStore.lookup") and "m.account == ep.id" in ct
    ios = (ROOT / "apps" / "mobile-ios" / "Spark" / "CloudViews.swift").read_text(encoding="utf-8")
    assert "session.tokenOnlyInMemory" in ios and "CloudSession.tokenOnlyInMemoryNotice" in ios
    assert "memoryToken = nil" in _block(session, "private func clearAll")
    assert "clearAll(" in _block(session, "func setAddress") and "clearAll(" in _block(session, "func expire()")
    # 内存令牌不进 UserDefaults、日志
    for line in session.split("\n"):
        if "memoryToken" in line or "auth.token" in line:
            assert "UserDefaults" not in line and "print(" not in line and "Logger" not in line and "d.set" not in line
    assert "keychainLocked = false" in _block(session, "private func clearAll")
    assert "keychainDeleteNotice" in _block(session, "func expire()")


def _non_mac_lines(text):
    """不在 #if os(macOS) 真分支里的行"""
    mac = set(_mac_only_lines(text, as_list=True))
    return "\n".join(l for i, l in enumerate(text.split("\n")) if i not in mac)


def _mac_only_lines(text, as_list=False):
    """只在 #if os(macOS) 为真的分支里的行（#else 之后、#endif 之后不算）"""
    stack, out = [], []
    for idx, line in enumerate(text.split("\n")):
        t = line.strip()
        if t.startswith("#if "):
            stack.append(t == "#if os(macOS)")
        elif t == "#else" and stack:
            stack[-1] = False
        elif t == "#endif" and stack:
            stack.pop()
        elif stack and all(stack) and any(stack):
            out.append(idx if as_list else line)
    return out if as_list else "\n".join(out)


def test_静态_macOS同证书不同构建删不掉别的构建写的条目_清空数据只在macOS():
    client = _text("CloudClient.swift")
    store = _block(client, "enum CloudTokenStore")
    mac = _mac_only_lines(store)
    # 这几样写法只许出现在 #if os(macOS) 块里
    for tok in ["errSecInvalidOwnerEdit", "kSecValueData as String: Data()", "if d.isEmpty { return .missing }",
                "static func shouldBlank(afterDelete", "shouldBlank(afterDelete: st)", "blank(query(account))", "blank(query(a))",
                "kSecReturnAttributes", "SecItemUpdate(q as CFDictionary, [kSecValueData as String: Data()]"]:
        assert store.count(tok) >= 1, tok
        assert store.count(tok) == mac.count(tok), f"{tok} 有出现在 #if os(macOS) 外面的"
    # 删除遇到 -25244：Update 成功返回成功，失败返回原来的错误码；deleteAll 先列出再逐个清空；列出和更新都带 UIFail
    d = _block(store, "static func delete(account:")
    assert "if blank(query(account)) == errSecSuccess { return errSecSuccess }" in d and "return st" in d
    da = _block(store, "static func deleteAll()")
    assert "kSecMatchLimitAll" in da and "SecItemCopyMatching" in da and da.count("kSecUseAuthenticationUIFail") >= 2
    assert "query(account)" in _block(store, "private static func query(") or "kSecUseAuthenticationUIFail" in _block(store, "private static func query(")
    # iOS 的行为不变：iOS 分支里没有 Update 清空（write() 里原有的重复条目 Update 不算）
    other = _non_mac_lines(store)
    assert "blank(" not in other and "errSecInvalidOwnerEdit" not in other and "if d.isEmpty" not in other


def test_播客单集_云端阅读页有稿子页签():
    """手机云端读播客：用 /public/latest 的 episode_files 给「小结、整理稿、文字记录」页签，跟书架里读单集一样。"""
    v = (SPARK / "CloudViews.swift").read_text()
    # 条目把几份稿子带进阅读页
    assert "episodeFiles: item.episodeFiles" in v
    assert "var episodeFiles: [CloudEpisodeFile] = []" in v
    # 页签放导航栏正中，窄屏用 CompactTabs；按正在读的那份取正文
    assert "ToolbarItem(placement: .principal) { tabPicker }" in v
    assert "CompactTabs(tabs: tabs, selection: sel)" in v
    assert ".task(id: current)" in v
    assert "CloudStore.shared.article(path)" in v
    # 推荐始终推主文件
    assert "CloudRecommendSheet(path: ref.path" in v
    # 「我的」里的文件不给页签
    assert "ref.priv || ref.episodeFiles.count < 2 ? []" in v
    # 小结文末那行只留原链接
    assert "static func noteBody" in v and "原链接" in v
    # 服务端没给页签时也去掉点不开的整理稿、文字记录；Mac 在渲染前去掉
    assert "ref.priv ? b : Self.noteBody(b)" in v
    mac = (ROOT / "apps/macos/Sources/Spark/CloudModel.swift").read_text()
    assert "CloudLogic.trimEpisodeFooter(markdown: text)" in mac
    # 旧请求不论成功还是报错，都不覆盖新页签的状态
    assert v.count("guard path == current else { return }") >= 2
    stub = (SHARED / "CloudFixtureStub.swift").read_text()
    assert '"episode_files": {"note"' in stub
