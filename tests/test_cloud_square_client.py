"""手机、Mac 共用的 Spark Cloud 客户端（apps/mobile-ios/Shared/CloudCore.swift）：v0.3 昵称、推荐、广场的对照测试。
- Swift 拼请求（PUT /account/nickname、POST/DELETE /recommend、GET /recommendations、GET /square），原样打给
  cloud/api 的 Flask 测试客户端；真实返回体再交给 Swift 解析，字段逐个对上。
- 能力探测：账号对象里没有 nickname 键 → 服务器还没有昵称；广场 404 由 CloudStore 处理（这里只验解析）。
夹具同 tests/test_cloud_api_catalog.py。不联网、不碰 ~/.spark 和真实笔记库。测试里的假密码、令牌不打印。
"""
import json
import pathlib
import sys
from urllib.parse import urlsplit

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from swift_probe import build, needs_swiftc  # noqa: E402
from tests.test_cloud_api_catalog import (DOMAIN, EMAIL_A, PW, _fast_hash, _follow_all, world)  # noqa: E402,F401

pytestmark = [needs_swiftc]

MAIN = r'''
import Foundation
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]
let ep: CloudEndpoint = { if case .success(let e) = CloudAddress.normalize(input["address"] as! String) { return e }; fatalError() }()
func d(_ s: String) -> Data { Data(s.utf8) }
func nick(_ n: CloudNickname) -> String {
    switch n { case .unknown: return "unknown"; case .unsupported: return "unsupported"; case .unset: return "unset"; case .named(let s): return "named:" + s }
}
func rec(_ r: CloudRecommender) -> [String: Any] { ["nickname": r.nickname, "note": r.note, "at": Int(r.at.timeIntervalSince1970), "mine": r.mine] }
if let cases = input["requests"] as? [[String: Any]] {
    out["requests"] = cases.map { c -> [String: Any] in
        let t = c["token"] as! String
        let spec: CloudRequestSpec
        switch c["kind"] as! String {
        case "nickname": spec = try! CloudRequest.setNickname(ep, nickname: c["nickname"] as! String, token: t)
        case "recommend": spec = try! CloudRequest.recommend(ep, path: c["path"] as! String, note: c["note"] as! String, token: t)
        case "unrecommend": spec = try! CloudRequest.unrecommend(ep, path: c["path"] as! String, token: t)
        case "recommendations": spec = try! CloudRequest.recommendations(ep, path: c["path"] as! String, token: t)
        case "square": spec = try! CloudRequest.square(ep, token: t, cursor: c["cursor"] as? String)
        default: spec = try! CloudRequest.latest(ep, token: t, before: nil)
        }
        return ["url": spec.url.absoluteString, "method": spec.method, "headers": spec.headers,
                "body": spec.body.map { String(decoding: $0, as: UTF8.self) } ?? ""]
    }
}
if let p = input["parse"] as? [String: Any] {
    var o: [String: Any] = [:]
    o["auth"] = (p["auth"] as? [String] ?? []).map { nick((try? CloudParse.auth(d($0)))?.nickname ?? .unknown) }
    o["session"] = (p["session"] as? [String] ?? []).map { (try? CloudParse.accountNickname(d($0))).map(nick) ?? "error" }
    o["nickname"] = (p["nickname"] as? [String] ?? []).map { (try? CloudParse.nickname(d($0))) ?? "error" }
    o["count"] = (p["count"] as? [String] ?? []).map { (try? CloudParse.recommendCount(d($0))) ?? -1 }
    o["recommendations"] = (p["recommendations"] as? [String] ?? []).map { s -> [String: Any] in
        guard let r = try? CloudParse.recommendations(d(s)) else { return ["error": true] }
        return ["count": r.count, "items": r.items.map(rec)]
    }
    o["square"] = (p["square"] as? [String] ?? []).map { s -> [String: Any] in
        guard let pg = try? CloudParse.square(d(s)) else { return ["error": true] }
        return ["next": pg.nextCursor ?? NSNull(), "items": pg.items.map { x -> [String: Any] in
            ["path": x.path, "kind": x.kind, "title": x.title, "source": x.source, "date": x.date, "sub_name": x.subName,
             "rec_count": x.recCount, "last_at": Int(x.lastAt.timeIntervalSince1970), "recommenders": x.recommenders.map(rec),
             "recLine": x.recLine]
        }]
    }
    o["latestRec"] = (p["latest"] as? [String] ?? []).map { s -> [Int] in ((try? CloudParse.latest(d(s)))?.items ?? []).map(\.recCount) }
    o["errors"] = (p["errors"] as? [[Any]] ?? []).map { e -> [String: Any] in
        let err = CloudText.parseError(status: e[0] as! Int, body: d(e[1] as! String), retryAfter: nil)
        guard case .api(let st, let code, _, _) = err else { return ["kind": "other"] }
        return ["status": st, "code": code, "text": err.text]
    }
    out["parse"] = o
}
let data = try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys])
FileHandle.standardOutput.write(data)
'''


@pytest.fixture(scope="module")
def probe():
    return build("cloud_square", ["Shared/CloudCore.swift"], MAIN)


def _send(world, spec):
    u = urlsplit(spec["url"])
    assert u.hostname == DOMAIN and u.scheme == "https"
    path = u.path + (("?" + u.query) if u.query else "")
    h = {"Host": DOMAIN, **{k: v for k, v in spec["headers"].items() if k in ("Authorization", "Accept")}}
    kw = {"headers": h, "environ_base": {"REMOTE_ADDR": "127.0.0.1"}}
    if spec["body"]:
        kw["data"], kw["content_type"] = spec["body"].encode("utf-8"), spec["headers"]["Content-Type"]
    r = world["c"].c.open(path, method=spec["method"], **kw)
    return r.status_code, r.get_data(as_text=True)


def test_昵称_推荐_广场_Swift拼的请求真实服务端都认_返回体逐个对上(probe, world):
    c = world["c"]
    login = c.call("POST", "/api/v1/auth/login", body={"email": EMAIL_A, "password": PW, "device_name": "iPhone"})
    assert login.status_code == 200
    tok = login.get_json()["token"]
    _follow_all(world, tok)
    latest = c.call("GET", "/api/v1/latest", token=tok).get_data(as_text=True)
    path = json.loads(latest)["items"][0]["path"]

    def swift(*cases):
        return probe.run({"address": DOMAIN, "requests": [{"token": tok, **x} for x in cases]})["requests"]

    def parse(**kw):
        return probe.run({"address": DOMAIN, "parse": kw})["parse"]

    # 还没昵称：账号对象里 nickname 是 null；推荐回 403 nickname_required
    session0 = c.call("GET", "/api/v1/auth/session", token=tok).get_data(as_text=True)
    st, no_nick = _send(world, swift({"kind": "recommend", "path": path, "note": "好文"})[0])
    assert st == 403
    st, bad = _send(world, swift({"kind": "nickname", "nickname": "x"})[0])
    assert st == 400
    out = parse(auth=[login.get_data(as_text=True)], session=[session0], errors=[[403, no_nick], [400, bad]])
    assert out["auth"] == ["unset"] and out["session"] == ["unset"]
    assert [(e["status"], e["code"]) for e in out["errors"]] == [(403, "nickname_required"), (400, "bad_nickname")]
    assert out["errors"][0]["text"] == "推荐之前要先设昵称"
    assert out["errors"][1]["text"] == json.loads(bad)["error"]["message"]          # 客户端文字跟服务端一致

    # 设昵称、推荐、列出推荐、广场、最新的人数
    st, set_body = _send(world, swift({"kind": "nickname", "nickname": " 张三 "})[0])
    assert st == 200
    session1 = c.call("GET", "/api/v1/auth/session", token=tok).get_data(as_text=True)
    st, posted = _send(world, swift({"kind": "recommend", "path": path, "note": "值得一读"})[0])
    assert st == 200, posted
    specs = swift({"kind": "recommendations", "path": path}, {"kind": "square"}, {"kind": "latest"})
    bodies = []
    for s in specs:
        st, b = _send(world, s)
        assert st == 200, (s["url"], b)
        bodies.append(b)
    out = parse(nickname=[set_body], session=[session1], count=[posted], recommendations=[bodies[0]], square=[bodies[1]], latest=[bodies[2]])
    assert out["nickname"] == ["张三"] and out["session"] == ["named:张三"]
    assert out["count"] == [1]
    want = json.loads(bodies[0])
    assert out["recommendations"][0] == {"count": want["count"], "items": want["items"]}
    assert out["recommendations"][0]["items"][0]["mine"] is True
    want_sq = json.loads(bodies[1])
    got_sq = out["square"][0]
    assert got_sq["next"] == want_sq["next_cursor"]
    assert len(got_sq["items"]) == len(want_sq["items"]) == 1
    g, w = got_sq["items"][0], want_sq["items"][0]
    for r in g["recommenders"]:
        assert r.pop("mine") is False                  # 广场的推荐人没有 mine，解析成 false
    assert {k: g[k] for k in w} == w
    assert g["recLine"] == "1 人推荐 · 张三：值得一读"
    latest_items = json.loads(bodies[2])["items"]
    assert out["latestRec"][0] == [x["rec_count"] for x in latest_items]
    assert out["latestRec"][0][[x["path"] for x in latest_items].index(path)] == 1

    # 附言两行：服务端 400 bad_note；撤回以后广场空了
    st, bad_note = _send(world, swift({"kind": "recommend", "path": path, "note": "一\n二"})[0])
    assert st == 400
    st, deleted = _send(world, swift({"kind": "unrecommend", "path": path})[0])
    assert st == 200
    st, empty = _send(world, swift({"kind": "square"})[0])
    assert st == 200
    out = parse(count=[deleted], square=[empty], errors=[[400, bad_note]])
    assert out["count"] == [0]
    assert out["square"][0] == {"next": None, "items": []}
    assert out["errors"][0]["code"] == "bad_note"


def test_老服务器_账号对象里没有nickname_解析成不支持(probe):
    old = json.dumps({"token": "t" * 43, "expires_at": 1, "account": {"id": "a", "email": "a@example.com", "role": "user"}})
    out = probe.run({"address": DOMAIN, "parse": {"auth": [old], "session": [json.dumps({"account": {"email": "a@example.com"}})]}})["parse"]
    assert out["auth"] == ["unsupported"] and out["session"] == ["unsupported"]
