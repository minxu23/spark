"""手机同步改走电脑服务端（apps/mobile-ios/Spark/ServerSyncCore.swift，阶段 E2）：用 swiftc 单独编出来跑（tests/swift_probe.py）。

- 「HTTP 结果 → PendingEdits.Last」对照表：200 → done 带 applied_sha；409/410/422 → failed，kind 同数据线；暂时性、停队列的 → 还在等；
- 请求怎么拼：X-Spark-Edit 只用 ASCII、服务端解出来跟原来一样；If-Match 的先后；查询参数编码；X-Spark-Edit 超限改走 /sync/item；
- 交队列的规则（假的发送）：同一路径串行、暂时性留着、连不上整轮停、停队列；
- 端到端：本机起临时设备入口（临时 SPARK_HOME、临时笔记库），手机客户端代码排队几件改动、交队列、拿到结果；
  再拉文件树、批量下载，跟笔记库里的一样；同一件重交（响应丢了）原样重放。
不联网（下图换掉），不碰真实笔记库和 ~/.spark。
"""

import base64
import hashlib
import json
import os
import shutil
import sys
import threading
import urllib.parse

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from swift_probe import build, needs_swiftc  # noqa: E402

pytestmark = [needs_swiftc, pytest.mark.skipif(sys.platform != "darwin", reason="只在 macOS 上编 Security 框架")]
needs_openssl = pytest.mark.skipif(not shutil.which("openssl"), reason="没有 openssl")

MAIN = r'''
import Foundation

// App 里的 NetGate、Fixture、SharedStore 在 Shared/ 下；单独编译时给最小的替身
enum NetGate { static func check() throws {} }
enum Fixture { static func groupContainer(_ u: URL?) -> URL? { u } }
enum SharedStore { static let groupID = "group.test" }

func lastDict(_ l: PendingEdits.Last?) -> Any {
    guard let l else { return NSNull() }
    return ["state": l.state ?? NSNull(), "applied_sha": l.appliedSHA ?? NSNull(), "kind": l.kind ?? NSNull()] as [String: Any]
}

func reqDict(_ r: ServerSyncCore.Request?) -> Any {
    guard let r else { return NSNull() }
    return ["method": r.method, "path": r.path, "query": r.query, "headers": r.headers,
            "body": r.body.map { $0.base64EncodedString() } ?? NSNull(), "fellBack": r.fellBack] as [String: Any]
}

func attemptDict(_ a: ServerQueue.Attempt?) -> Any {
    guard let a else { return NSNull() }
    switch a {
    case .offline: return "offline"
    case .timeout: return "timeout"
    case .certMismatch: return "certMismatch"
    case .http(let s, let c): return ["status": s, "code": c ?? NSNull()] as [String: Any]
    }
}

func reportDict(_ r: ServerSyncCore.DrainReport) -> [String: Any] {
    ["delivered": r.delivered, "failed": r.failed, "offline": r.offline, "halted": attemptDict(r.halted),
     "haltMessage": r.haltMessage ?? NSNull(), "lastTransient": r.lastTransient ?? NSNull()]
}

let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]

if let cases = input["last"] as? [[Any]] {
    out["last"] = cases.map { lastDict(ServerSyncCore.last(status: $0[0] as! Int, body: Data(($0[1] as! String).utf8))) }
}
if let tasks = input["plan"] as? [[String: Any]] {
    out["plan"] = tasks.map { reqDict(ServerSyncCore.plan($0)) }
}
if let tasks = input["queuePath"] as? [[String: Any]] {
    out["queuePath"] = tasks.map { ServerSyncCore.queuePath($0).map { $0 as Any } ?? NSNull() }
}
if let enc = input["encode"] as? [String] { out["encode"] = enc.map(ServerSyncCore.encode) }
if let paths = input["safePath"] as? [String] { out["safePath"] = paths.map(ServerSyncCore.safePath) }
if let blobs = input["blob"] as? [String] { out["blob"] = blobs.map { ServerSyncCore.blobSHA(Data(base64Encoded: $0)!) } }
if let t = input["tree"] as? String {
    if let p = ServerSyncCore.parseTree(Data(t.utf8)) {
        out["tree"] = ["files": p.files.map { [$0.path, $0.sha, $0.size] as [Any] }, "deleted": p.deleted, "generated": p.generated]
    } else { out["tree"] = NSNull() }
}
if let b = input["batches"] as? [String: Any] {
    let files = (b["sizes"] as! [Int]).enumerated().map { ServerSyncCore.TreeFile(path: "f\($0.offset)", sha: "s", size: $0.element) }
    let r = ServerSyncCore.batches(files, maxFiles: b["maxFiles"] as! Int, maxBytes: b["maxBytes"] as! Int)
    out["batches"] = ["batches": r.batches.map { $0.map(\.path) }, "single": r.single.map(\.path)]
}
if let p = input["prune"] as? [String: Any] {
    let tasks = p["tasks"] as! [String: [String: Any]]
    let kept = ServerResults.pruned(tasks, needed: Set(p["needed"] as! [String]), now: Date(timeIntervalSince1970: p["now"] as! Double))
    out["prune"] = kept.keys.sorted()
}
if let r = input["results"] as? [String: Any] {
    let url = URL(fileURLWithPath: r["file"] as! String)
    for row in r["record"] as! [[Any]] {
        ServerResults.record(row[0] as! String, last: ServerSyncCore.last(status: row[1] as! Int, body: Data((row[2] as! String).utf8))!,
                             text: ServerSyncCore.text(status: row[1] as! Int, body: Data((row[2] as! String).utf8)),
                             type: "save", path: "p", at: Date(timeIntervalSince1970: 1000), in: url)
    }
    out["results"] = ServerResults.load(url).mapValues { lastDict(ServerResults.last($0)) }
}

// 交队列：假的发送，按脚本给结果（key：任务里的 tag → 结果列表，按次数取）
if let d = input["drain"] as? [String: Any] {
    let dir = URL(fileURLWithPath: d["dir"] as! String)
    let results = URL(fileURLWithPath: d["results"] as! String)
    var base = Date(timeIntervalSince1970: 1_000_000)
    for it in d["items"] as! [[String: Any]] {
        base = base.addingTimeInterval(1)
        let kind: ServerQueue.Kind = it["kind"] as? String == "task" ? .task : .sync
        try! ServerQueue.write(ServerQueue.Item(id: it["id"] as! String, kind: kind, path: it["path"] as? String,
                                                payload: ["title": "t", "task": it["task"] as! [String: Any]],
                                                created: base, editedAt: base), to: dir)
    }
    let script = d["script"] as! [String: [[Any]]]
    var used: [String: Int] = [:]
    var order: [String] = []
    var keys: [Any] = []
    var drops: [[Any]] = []
    let report = await ServerSyncCore.drain(dir: dir, results: results, sync: { item in
        order.append(item.id)
        keys.append(item.payload["idem_key"] ?? NSNull())
        let n = used[item.id, default: 0]
        used[item.id] = n + 1
        let steps = script[item.id] ?? [["offline"]]
        var step = steps[min(n, steps.count - 1)]
        if step[0] as! String == "drop" {   // 交这一件的时候撤掉几件（模拟 delete / restore 跟交队列交错），然后算成功
            for id in step[1] as! [String] {
                drops.append([id, ServerSyncCore.drop(id, in: dir), ServerSyncCore.delivering ?? NSNull()])
            }
            step = ["http", 200, "{}"]
        }
        switch step[0] as! String {
        case "offline": return ServerSyncCore.Delivery(attempt: .offline, error: "连不上")
        case "cert": return ServerSyncCore.Delivery(attempt: .certMismatch, error: "证书不对")
        default:
            let status = step[1] as! Int, body = Data((step[2] as! String).utf8)
            return ServerSyncCore.Delivery(attempt: .http(status: status, code: ServerSyncCore.errorParts(body).code),
                                           status: status, body: body, error: status < 300 ? nil : ServerSyncCore.text(status: status, body: body))
        }
    })
    out["drain"] = ["report": reportDict(report), "order": order, "keys": keys, "drops": drops,
                    "deliveringAfter": ServerSyncCore.delivering ?? NSNull(),
                    "left": ServerQueue.load(from: dir).map { [$0.id, $0.attempts, $0.lastError ?? NSNull()] as [Any] }
                        .sorted { ($0[0] as! String) < ($1[0] as! String) },
                    "results": ServerResults.load(results).mapValues { lastDict(ServerResults.last($0)) }]
}

// 端到端：真的设备入口
if let live = input["live"] as? [String: Any] {
    let link = ServerLinkInfo(token: live["token"] as! String, fingerprint: live["fingerprint"] as! String,
                              port: live["port"] as! Int, hosts: ["127.0.0.1"])
    let client = ServerClient(link, hostCheck: { $0.hasPrefix("127.") })
    let dir = URL(fileURLWithPath: live["dir"] as! String)
    let results = URL(fileURLWithPath: live["results"] as! String)
    var base = Date(timeIntervalSince1970: 2_000_000)
    for it in live["items"] as? [[String: Any]] ?? [] {
        base = base.addingTimeInterval(1)
        let task = it["task"] as! [String: Any]
        let item = ServerQueue.Item(id: it["id"] as? String ?? UUID().uuidString.lowercased(), kind: .sync,
                                    path: ServerSyncCore.queuePath(task), payload: ["title": "t", "task": task],
                                    created: base, editedAt: base)
        try! ServerQueue.write(item, to: dir)
    }
    var r: [String: Any] = [:]
    if let pdf = live["pdf"] as? [String: String] {
        let d = await ServerSyncCore.uploadAttachment(path: pdf["path"]!, file: URL(fileURLWithPath: pdf["file"]!), key: pdf["key"]!,
                                                      client: client)
        r["pdf"] = ["attempt": attemptDict(d.attempt), "status": d.status]
    }
    let report = await ServerSyncCore.drain(dir: dir, results: results,
                                            sync: { await ServerSyncCore.deliver($0, client: client) })
    r["report"] = reportDict(report)
    r["left"] = ServerQueue.load(from: dir).map(\.id)
    r["results"] = ServerResults.load(results).mapValues { lastDict(ServerResults.last($0)) }
    if live["tree"] as? Bool == true {
        let t = try! await client.send("GET", "/api/v1/sync/tree")
        let parsed = ServerSyncCore.parseTree(t.body)!
        let want = parsed.files.filter { ($0.path as NSString).pathExtension == "md" }
        var got: [String: [String]] = [:]
        for batch in ServerSyncCore.batches(want, maxFiles: 2, maxBytes: 1 << 20).batches {
            let body = try! JSONSerialization.data(withJSONObject: ["paths": batch.map(\.path)])
            let f = try! await client.send("POST", "/api/v1/sync/files", headers: ["Content-Type": "application/json",
                                           "Idempotency-Key": UUID().uuidString.lowercased()], body: body)
            for x in ServerSyncCore.parseFiles(f.body) {
                got[x.path] = [x.sha, ServerSyncCore.blobSHA(x.data), x.data.base64EncodedString()]
            }
        }
        r["tree"] = Dictionary(uniqueKeysWithValues: parsed.files.map { ($0.path, $0.sha) })
        r["files"] = got
    }
    out["live"] = r
}

FileHandle.standardOutput.write(try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]))
'''

SOURCES = ["Spark/ServerAPI.swift", "Shared/ServerQueue.swift", "Spark/PendingEdits.swift", "Spark/PDFOutbox.swift",
           "Spark/ServerSyncCore.swift", "Spark/VaultMoves.swift"]


def _probe():
    return build("server_sync", SOURCES, MAIN)


def _err(code, message="m"):
    return json.dumps({"error": {"code": code, "message": message}}, ensure_ascii=False)


def L(state, sha=None, kind=None):
    return {"state": state, "applied_sha": sha, "kind": kind}


# ---------------------------------------------------------------- HTTP 结果 → PendingEdits.Last

def test_HTTP结果映射成PendingEdits_Last():
    cases = [
        (200, json.dumps({"ok": True, "applied_sha": "ab" * 20}), L("done", "ab" * 20)),
        (200, json.dumps({"ok": True, "result": "已经没有了"}), L("done")),
        (409, _err("conflict"), L("failed", kind="conflict")),
        (409, _err("taken"), L("failed", kind="taken")),
        (410, _err("gone"), L("failed", kind="gone")),
        (422, _err("rejected"), L("failed", kind="rejected")),
        (400, _err("bad_path"), L("failed", kind="rejected")),
        (400, _err("bad_edit_header"), L("failed", kind="rejected")),
        (413, _err("payload_too_large"), L("failed", kind="rejected")),
        (404, "<html>", L("failed", kind="rejected")),
        # 暂时性、停队列：还在等（nil）
        (409, _err("idempotency_in_progress"), None),
        (409, _err("client_too_old"), None),
        (401, _err("unauthorized"), None),
        (429, _err("busy"), None),
        (503, _err("sync_busy"), None),
        (507, _err("conflicts_full"), None),
        (500, "坏了", None),
        (0, "", None),
    ]
    out = _probe().run({"last": [[s, b] for s, b, _ in cases]})["last"]
    assert out == [want for _, _, want in cases]


def test_结果写进server_results_读回来一样(tmp_path):
    f = tmp_path / "server-results.json"
    out = _probe().run({"results": {"file": str(f), "record": [
        ["a", 200, json.dumps({"applied_sha": "cd" * 20, "result": "存好了"})],
        ["b", 409, _err("conflict", "两边都改过")],
        ["c", 410, _err("gone")],
    ]}})["results"]
    assert out == {"a": L("done", "cd" * 20), "b": L("failed", kind="conflict"), "c": L("failed", kind="gone")}
    raw = json.loads(f.read_text(encoding="utf-8"))
    assert raw["version"] == 1 and raw["tasks"]["a"]["text"] == "存好了" and raw["tasks"]["b"]["text"] == "两边都改过"


def test_对照数据线结果_同一种结果认成同一个Last():
    """数据线带回的结果（TaskBook.results 的形状）和服务端的结果，经各自的读法得到同一个 PendingEdits.Last。"""
    from core import cable_sync as cs
    book = cs.TaskBook.__new__(cs.TaskBook)
    book.lock, book.pdfs, book.pdf_error = threading.Lock(), {}, ""
    book.attachments, book.attachment_error = {}, ""
    book.tasks = {"t1": {"state": "done", "text": "完成", "applied_sha": "ef" * 20, "task": {"type": "save"}},
                  "t2": {"state": "failed", "text": "没成功", "kind": "conflict", "task": {"type": "save"}},
                  "t3": {"state": "failed", "text": "没成功", "kind": "gone", "task": {"type": "save"}},
                  "t4": {"state": "failed", "text": "没成功", "kind": "rejected", "task": {"type": "save"}}}
    cable = book.results()["tasks"]
    cable_last = {k: L(v["state"], v.get("applied_sha"), v.get("kind")) for k, v in cable.items()}
    http = {"t1": (200, json.dumps({"applied_sha": "ef" * 20})), "t2": (409, _err("conflict")), "t3": (410, _err("gone")),
            "t4": (422, _err("rejected"))}
    out = _probe().run({"last": [list(http[k]) for k in sorted(http)]})["last"]
    assert dict(zip(sorted(http), out)) == cable_last


# ---------------------------------------------------------------- 拼请求

def _hdr(r, name):
    return {k.lower(): v for k, v in r["headers"].items()}.get(name.lower())


def test_save_拼成PUT_ASCII的X_Spark_Edit_服务端解出来一样():
    from core.api_v1 import sync as sync_api
    task = {"type": "save", "path": "Spark/剪藏/一篇 a+b&c=d#e.md", "content": "正文😀\n", "replace": True,
            "base": "1" * 64, "bases": ["2" * 64, "1" * 64, "bad"], "new": True, "key": "k-1",
            "images": {"Spark/剪藏/attachments/0123456789abcdef.jpg": "https://例子.com/图.jpg?x=1&y=2"},
            "restored_from": "Spark/剪藏/旧😀.md", "edited_at": 1795000000123, "later": True,
            "unknown_field": "不放"}
    r = _probe().run({"plan": [task]})["plan"][0]
    assert r["method"] == "PUT" and r["path"] == "/api/v1/sync/file" and not r["fellBack"]
    assert urllib.parse.parse_qs(r["query"]) == {"path": [task["path"]]}
    body = base64.b64decode(r["body"])
    assert body == task["content"].encode() and _hdr(r, "X-Content-SHA256") == hashlib.sha256(body).hexdigest()
    assert _hdr(r, "If-Match") == f'"{"1" * 64}", "{"2" * 64}"'
    edit = _hdr(r, "X-Spark-Edit")
    assert all(0x20 <= ord(c) <= 0x7E for c in edit)
    assert json.loads(edit) == {k: v for k, v in task.items() if k in sync_api.SAVE_EDIT_FIELDS}
    assert set(json.loads(edit)) <= sync_api.SAVE_EDIT_FIELDS


def test_save_X_Spark_Edit超限_改走sync_item():
    from core.api_v1 import sync as sync_api
    images = {f"Spark/剪藏/attachments/{i:016x}.jpg": f"https://img.example/{'图' * 300}/{i}.jpg" for i in range(80)}
    task = {"type": "save", "path": "Spark/剪藏/a.md", "content": "x", "replace": True, "images": images}
    small = dict(task, images=dict(list(images.items())[:2]))
    big, ok = _probe().run({"plan": [task, small]})["plan"]
    assert big["method"] == "POST" and big["path"] == "/api/v1/sync/item" and big["fellBack"]
    assert json.loads(base64.b64decode(big["body"])) == task
    assert ok["method"] == "PUT" and len(_hdr(ok, "X-Spark-Edit")) <= sync_api.MAX_EDIT_HEADER


def test_delete_purge_track_episode_images():
    tasks = [
        {"type": "delete", "path": "Spark/剪藏/a.md", "key": "k", "keys": [f"k{i}" for i in range(100)],
         "shas": ["a" * 64] * 70, "edited_at": 1, "bases": ["b" * 64]},
        {"type": "purge_images", "path": "Spark/剪藏/a.md", "images": ["Spark/剪藏/attachments/x.jpg"]},
        {"type": "track_item", "folder": "Spark/信息跟进/某订阅", "name": "x.md", "content": "c", "entry": {}, "summary": {}},
        {"type": "episode_item", "folder": "Spark/某节目", "entry": {}, "summary": {}, "paragraphs": []},
        {"type": "images", "path": "Spark/剪藏/a.md", "images": {"Spark/剪藏/attachments/x.jpg": "https://x"}},
        {"type": "link", "url": "https://x"},
        {"type": "save", "path": "Spark/x.md"},
        {"path": "x"},
    ]
    p = _probe().run({"plan": tasks, "queuePath": tasks})
    d = p["plan"][0]
    assert d["method"] == "DELETE" and d["body"] is None and _hdr(d, "If-Match") is None
    edit = json.loads(_hdr(d, "X-Spark-Edit"))
    assert set(edit) == {"key", "keys", "shas", "edited_at"} and len(edit["keys"]) == 64 and len(edit["shas"]) == 64
    for r, t in zip(p["plan"][1:5], tasks[1:5]):
        assert (r["method"], r["path"]) == ("POST", "/api/v1/sync/item")
        assert json.loads(base64.b64decode(r["body"])) == t
    assert p["plan"][5:] == [None, None, None]
    assert p["queuePath"][:5] == ["Spark/剪藏/a.md", "Spark/剪藏/a.md", "Spark/信息跟进/某订阅/x.md", "Spark/某节目",
                                  "Spark/剪藏/a.md"]


def test_查询参数编码_服务端解出来一样():
    vals = ["Spark/剪藏/a+b c&d=e#f?g%h.md", "Spark/笔记/20261120 一条.md", "output/复盘/x.md"]
    out = _probe().run({"encode": vals})["encode"]
    for v, e in zip(vals, out):
        assert urllib.parse.parse_qs("path=" + e) == {"path": [v]}
        assert "+" not in e and " " not in e and "&" not in e and "#" not in e


def test_文件树_路径不安全的丢掉_blob_sha跟电脑一样():
    from core import remote_tasks
    tree = json.dumps({"version": 1, "generated_at": "2026-12-01T10:00:00+00:00",
                       "files": [{"path": "Spark/a.md", "sha": "s1", "size": 3}, {"path": "../x", "sha": "s2", "size": 1},
                                 {"path": "/etc/passwd", "sha": "s3"}, {"path": "Spark//b", "sha": "s4"},
                                 {"path": "Spark/./c", "sha": "s5"}, {"path": "Spark/b.md", "sha": "s6", "size": 9}],
                       "deleted": {"Spark/z.md": ["h1"]}})
    data = ["第一段".encode(), b"", b"\x00\xff" * 100]
    out = _probe().run({"tree": tree, "blob": [base64.b64encode(d).decode() for d in data],
                        "safePath": ["Spark/a.md", "a\\b", "a/../b", "", "a\x01b", "Spark/.manifest.json"]})
    assert out["tree"]["files"] == [["Spark/a.md", "s1", 3], ["Spark/b.md", "s6", 9]]
    assert out["tree"]["deleted"] == {"Spark/z.md": ["h1"]} and out["tree"]["generated"].startswith("2026-12-01")
    assert out["blob"] == [remote_tasks.blob_sha(d) for d in data]
    assert out["safePath"] == [True, False, False, False, False, True]


def test_批量下载分批():
    out = _probe().run({"batches": {"sizes": [10, 10, 10, 100, 10, 5], "maxFiles": 2, "maxBytes": 25}})["batches"]
    assert out == {"batches": [["f0", "f1"], ["f2", "f4"], ["f5"]], "single": ["f3"]}


def test_清旧结果_有人指着的一律留():
    day = 86400
    tasks = {"old": {"at": 0}, "old-needed": {"at": 0}, "new": {"at": 40 * day}}
    out = _probe().run({"prune": {"tasks": tasks, "needed": ["old-needed"], "now": 40 * day}})["prune"]
    assert out == ["new", "old-needed"]
    many = {f"x{i:05d}": {"at": 40 * day + i} for i in range(2100)}
    out = _probe().run({"prune": {"tasks": many, "needed": ["x00000"], "now": 40 * day + 3000}})["prune"]
    assert len(out) == 2000 and "x00000" in out and "x00001" not in out and "x02099" in out


# ---------------------------------------------------------------- 交队列的规则（假的发送）

IDS = [f"00000000-0000-4000-8000-00000000000{i}" for i in range(1, 6)]


def _drain(tmp_path, items, script):
    d = tmp_path / "queue"
    return _probe().run({"drain": {"dir": str(d), "results": str(tmp_path / "res.json"), "items": items,
                                   "script": script}})["drain"]


def _item(i, path, typ="save"):
    return {"id": IDS[i], "path": path, "task": {"type": typ, "path": path, "content": "x"}}


def test_同一路径串行_暂时性留着_别的路径照交(tmp_path):
    items = [_item(0, "A"), _item(1, "A"), _item(2, "B"), _item(3, "C")]
    out = _drain(tmp_path, items, {
        IDS[0]: [["http", 503, _err("sync_busy", "电脑正在同步")]],
        IDS[2]: [["http", 200, json.dumps({"applied_sha": "aa" * 20})]],
        IDS[3]: [["http", 409, _err("conflict")]],
    })
    assert out["order"] == [IDS[0], IDS[2], IDS[3]]           # A 的第二件没放出来；一轮没有进展的路径不再试
    assert out["report"] | {"lastTransient": None} == {"delivered": 1, "failed": 1, "offline": False, "halted": None,
                                                       "haltMessage": None, "lastTransient": None}
    assert out["report"]["lastTransient"] == "电脑正在同步"
    assert [x[0] for x in out["left"]] == [IDS[0], IDS[1]] and out["left"][0][1] == 1
    assert out["results"] == {IDS[2]: L("done", "aa" * 20), IDS[3]: L("failed", kind="conflict")}


def test_同一路径_前一件交完放出下一件(tmp_path):
    items = [_item(0, "A"), _item(1, "A"), _item(2, "A", "delete")]
    ok = [["http", 200, json.dumps({"applied_sha": "bb" * 20})]]
    out = _drain(tmp_path, items, {IDS[0]: ok, IDS[1]: [["http", 422, _err("rejected")]], IDS[2]: [["http", 200, "{}"]]})
    assert out["order"] == IDS[:3] and out["left"] == []
    assert out["results"][IDS[1]] == L("failed", kind="rejected") and out["results"][IDS[2]] == L("done")


def test_连不上整轮停_都留着(tmp_path):
    items = [_item(0, "A"), _item(1, "B")]
    out = _drain(tmp_path, items, {IDS[0]: [["offline"]]})
    assert out["order"] == [IDS[0]] and out["report"]["offline"] is True
    assert [x[0] for x in out["left"]] == IDS[:2] and out["results"] == {}


@pytest.mark.parametrize("step,halt", [(["cert"], "certMismatch"),
                                       (["http", 401, _err("unauthorized")], {"status": 401, "code": "unauthorized"}),
                                       (["http", 409, _err("client_too_old", "请升级")], {"status": 409, "code": "client_too_old"})])
def test_停队列_整轮停_都留着(tmp_path, step, halt):
    items = [_item(0, "A"), _item(1, "B")]
    out = _drain(tmp_path, items, {IDS[0]: [step]})
    assert out["report"]["halted"] == halt and out["order"] == [IDS[0]]
    assert [x[0] for x in out["left"]] == IDS[:2] and out["results"] == {}


def test_任务件不碰_不删也不改写(tmp_path):
    items = [{"id": IDS[0], "path": "A", "kind": "task", "task": {"type": "check"}},
             {"id": IDS[1], "path": None, "kind": "task", "task": {"type": "link"}},
             _item(2, "A")]
    d = tmp_path / "queue"
    out = _drain(tmp_path, items, {IDS[2]: [["http", 200, "{}"]]})
    assert out["order"] == [IDS[2]]                       # 只交了同步件；同路径的任务件也没挡住它
    assert sorted(x[0] for x in out["left"]) == IDS[:2]
    before = {n: (d / n).read_bytes() for n in os.listdir(d)}
    out2 = _probe().run({"drain": {"dir": str(d), "results": str(tmp_path / "res.json"), "items": [], "script": {}}})["drain"]
    assert out2["order"] == [] and {n: (d / n).read_bytes() for n in os.listdir(d)} == before
    assert all(x[1] == 0 for x in out2["left"])           # attempts 没动


def test_幂等键被占_换新键再交一次(tmp_path):
    out = _drain(tmp_path, [_item(0, "A")], {IDS[0]: [["http", 422, _err("idempotency_key_reused")],
                                                      ["http", 200, json.dumps({"applied_sha": "cc" * 20})]]})
    assert out["order"] == [IDS[0], IDS[0]] and out["keys"][0] is None
    assert isinstance(out["keys"][1], str) and len(out["keys"][1]) == 36 and out["keys"][1] != IDS[0]
    assert out["left"] == [] and out["results"] == {IDS[0]: L("done", "cc" * 20)}   # 结果还按原来的队列 id 记


def test_幂等键换过一次还是被占_按停队列处理不删(tmp_path):
    reused = ["http", 422, _err("idempotency_key_reused", "键被占")]
    out = _drain(tmp_path, [_item(0, "A"), _item(1, "B"), _item(2, "C")],
                 {IDS[0]: [reused, reused], IDS[1]: [["http", 200, "{}"]], IDS[2]: [["http", 503, _err("sync_busy")]]})
    assert out["report"]["halted"] == {"status": 422, "code": "idempotency_key_reused"}
    assert out["order"] == [IDS[0], IDS[1], IDS[2], IDS[0]] and set(out["results"]) == {IDS[1]}
    left = {x[0]: x for x in out["left"]}
    assert set(left) == {IDS[0], IDS[2]} and left[IDS[0]][1] == 2   # 换键一次、停队列一次；C 暂时性、留着


def test_幂等键被占不算终结_普通422照旧终结(tmp_path):
    out = _drain(tmp_path, [_item(0, "A")], {IDS[0]: [["http", 422, _err("rejected")]]})
    assert out["left"] == [] and out["results"][IDS[0]] == L("failed", kind="rejected")


def test_交队列时撤掉_只跳过正在交的那件(tmp_path):
    """delete 作废队里的存、restore 撤回队里的删除，跟交队列交错：正在交的那件撤不掉，别的照常撤掉、不再交。"""
    items = [_item(0, "A"), _item(1, "B", "delete"), _item(2, "C"), _item(3, "A")]
    out = _drain(tmp_path, items, {IDS[0]: [["drop", [IDS[0], IDS[1], IDS[3]]]], IDS[2]: [["http", 200, "{}"]]})
    assert out["drops"] == [[IDS[0], False, IDS[0]], [IDS[1], True, IDS[0]], [IDS[3], True, IDS[0]]]
    assert out["order"] == [IDS[0], IDS[2]]               # 撤掉的 B、A 第二件没再交
    assert out["left"] == [] and set(out["results"]) == {IDS[0], IDS[2]}
    assert out["deliveringAfter"] is None


# ---------------------------------------------------------------- 端到端：真的设备入口

CLIP_REL = "Spark/剪藏/20261103_T.md"
CLIP = "---\ntitle: \"T\"\nurl: \"https://e.com/a\"\n---\n\n# T\n\n第一段。\n"
NOTE_REL = "Spark/节目/transcripts/20261103_一.md"
NOTE = "# 一\n\n正文\n"


@pytest.fixture
def server(tmp_path, monkeypatch):
    import apps.summit.server  # noqa: F401  登记「存一篇信息文章」（同 tests/test_cable_sync.py）
    from core import remote_tasks
    home = tmp_path / "home"
    home.mkdir()
    vault = tmp_path / "vault"
    for rel, text in ((CLIP_REL, CLIP), (NOTE_REL, NOTE), ("Spark/节目/.manifest.json", '{"entries": {}}')):
        (vault / rel).parent.mkdir(parents=True, exist_ok=True)
        (vault / rel).write_text(text, encoding="utf-8")
    monkeypatch.setenv("SPARK_HOME", str(home))
    monkeypatch.setenv("SPARK_SETTINGS_FILE", str(home / "settings.json"))
    monkeypatch.setenv("SPARK_VAULT", str(vault))
    monkeypatch.setattr(remote_tasks, "note_conflicts_dir", lambda: str(tmp_path / "conflicts"))
    monkeypatch.setattr(remote_tasks, "trash_dir", lambda: str(tmp_path / "trash"))
    monkeypatch.setattr(remote_tasks.clips, "download_images", lambda images, root, **kw: (0, 0))
    from core.api_v1 import credentials, device
    token = credentials.device_token()
    srv = device.make_server("127.0.0.1", 0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield {"port": srv.server_port, "token": token, "fingerprint": credentials.fingerprint(), "vault": vault,
           "tmp": tmp_path}
    srv.shutdown()
    srv.server_close()
    t.join(5)


def _live(s, **kw):
    payload = {"port": s["port"], "token": s["token"], "fingerprint": s["fingerprint"], "dir": str(s["tmp"] / "queue"),
               "results": str(s["tmp"] / "server-results.json")} | kw
    return _probe().run({"live": payload})["live"]


def _sha(t):
    return hashlib.sha256(t.encode("utf-8") if isinstance(t, str) else t).hexdigest()


@needs_openssl
def test_端到端_排队两件以上_交队列_拿到结果(server):
    from core import remote_tasks
    from core.api_v1 import sync as sync_api
    s, v = server, server["vault"]
    edited = CLIP + "\n手机上加的一段：中文😀。\n"
    review = "# 复盘\n\n手机上写的。\n"
    big_images = {f"Spark/剪藏/attachments/{i:016x}.jpg": f"https://img.example/{'x' * 900}/{i}.jpg" for i in range(80)}
    track = {"type": "track_item", "folder": "Spark/信息跟进/AI Insider", "name": "20261103_一篇文章.md",
             "content": "# 一篇文章\n\n## 小结\n",
             "entry": {"id": "0123456789abcdef", "title": "一篇文章", "url": "https://a.example/1", "publish_date": "20261103"},
             "summary": {"tldr": "一句话", "body": "- 要点"}}
    ids = [f"10000000-0000-4000-8000-00000000000{i}" for i in range(1, 6)]
    items = [
        {"id": ids[0], "task": {"type": "save", "path": CLIP_REL, "content": edited, "replace": True,
                                "base": _sha(CLIP), "bases": [_sha(CLIP)], "edited_at": 1795000000000}},
        {"id": ids[1], "task": {"type": "save", "path": "output/复盘/复盘_手机.md", "content": review}},
        {"id": ids[2], "task": track},
        {"id": ids[3], "task": {"type": "save", "path": NOTE_REL, "content": NOTE + "手机改的\n", "replace": True,
                                "base": "0" * 64}},   # 电脑上不是这一版：冲突
        {"id": ids[4], "task": {"type": "save", "path": "Spark/剪藏/20261104_图多.md", "content": CLIP, "replace": True,
                                "new": True, "images": big_images}},   # X-Spark-Edit 放不下：走 /sync/item
    ]
    out = _live(s, items=items)
    assert out["report"]["delivered"] == 4 and out["report"]["failed"] == 1 and out["left"] == []
    res = out["results"]
    assert res[ids[0]] == L("done", remote_tasks.blob_sha((v / CLIP_REL).read_bytes()))
    assert (v / CLIP_REL).read_text(encoding="utf-8").endswith("手机上加的一段：中文😀。\n")
    assert res[ids[1]]["state"] == "done" and (v / "output/复盘/复盘_手机.md").read_text(encoding="utf-8") == review
    assert res[ids[2]] == L("done") and (v / "Spark/信息跟进/AI Insider/20261103_一篇文章.md").exists()
    assert res[ids[3]] == L("failed", kind="conflict") and (v / NOTE_REL).read_text(encoding="utf-8") == NOTE
    assert len(os.listdir(s["tmp"] / "conflicts")) == 1
    assert res[ids[4]]["state"] == "done" and (v / "Spark/剪藏/20261104_图多.md").exists()
    sync_api._IMAGES["queue"].join()

    # 响应丢了、同一件（同一个 id）重交：服务端原样重放，不再存第二份冲突副本，结果一样
    again = _live(s, items=[items[3], items[2]])
    assert again["results"][ids[3]] == L("failed", kind="conflict") and again["left"] == []
    assert len(os.listdir(s["tmp"] / "conflicts")) == 1
    m = json.loads((v / "Spark/信息跟进/AI Insider/.manifest.json").read_text(encoding="utf-8"))
    assert list(m["entries"]) == ["0123456789abcdef"]


@needs_openssl
def test_端到端_删除_论文PDF先传_拉树批量下载跟笔记库一样(server):
    from core import remote_tasks
    s, v = server, server["vault"]
    pdf = b"%PDF-1.4\n" + os.urandom(2000)
    name = hashlib.sha256(pdf).hexdigest()[:16] + ".pdf"
    pdf_file = s["tmp"] / name
    pdf_file.write_bytes(pdf)
    paper = f"---\ntitle: \"P\"\npdf: \"attachments/{name}\"\n---\n\n# P\n"
    out = _live(s, pdf={"path": f"Spark/论文/attachments/{name}", "file": str(pdf_file), "key": "pdf-key-1"},
                items=[{"task": {"type": "save", "path": "Spark/论文/20261105_P.md", "content": paper, "new": True,
                                 "replace": True}},
                       {"task": {"type": "delete", "path": CLIP_REL, "shas": [_sha(CLIP)], "key": "del-1"}}],
                tree=True)
    assert out["pdf"] == {"attempt": {"status": 200, "code": None}, "status": 200}
    assert (v / "Spark/论文/attachments" / name).read_bytes() == pdf
    assert all(r["state"] == "done" for r in out["results"].values()) and len(out["results"]) == 2
    assert not (v / CLIP_REL).exists() and os.listdir(s["tmp"] / "trash")
    # 文件树、批量下载：sha 跟电脑算的一样，内容一样
    tree = out["tree"]
    assert CLIP_REL not in tree and f"Spark/论文/attachments/{name}" in tree
    for path, (sha, blob, b64) in out["files"].items():
        data = base64.b64decode(b64)
        assert data == (v / path).read_bytes()
        assert sha == blob == tree[path] == remote_tasks.blob_sha(data)
    assert set(out["files"]) == {p for p in tree if p.endswith(".md")}
