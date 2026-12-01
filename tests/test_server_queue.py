"""手机直连服务端的离线队列（apps/mobile-ios/Shared/ServerQueue.swift，阶段 E2.0）。

- 数据线同步的拉回方向（发件箱、阅读记录、论文 PDF、旧根目录）不带回 Library/Spark/server-queue/；
- 纯函数用 swiftc 单独编出来跑（tests/swift_probe.py）：排序、同路径串行、结果分类、原子写入后读回、出队。
手机用模拟器传输：_sim_container 换成临时目录。不联网，不碰笔记库和 ~/.spark。
"""

import json
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import cable_sync as cs  # noqa: E402
from swift_probe import build, needs_swiftc, swift_src  # noqa: E402

SERVER_QUEUE = "Library/Spark/server-queue"
MARK = "server-queue-marker-7f3a"


def test_Swift里的目录跟这里一致():
    src = swift_src("Shared/ServerQueue.swift")
    assert f'static let relativeDir = "{SERVER_QUEUE}"' in src


def test_拉回方向的文件夹都不包含server_queue():
    for pulled in (cs.OUTBOX, cs.READLOG, cs.PDF_OUTBOX, *cs.LEGACY_DIRS.values()):
        assert not (SERVER_QUEUE + "/").startswith(pulled.rstrip("/") + "/"), pulled
        assert not (pulled + "/").startswith(SERVER_QUEUE + "/"), pulled


def test_真机列pdfs时不认server_queue里的文件():
    table = "\n".join([
        "Name                                   Size   URL Resources",
        "server-queue/                          0      Directory",
        "server-queue/0a1b2c3d4e5f6a7b.pdf      12     File",
        "pdfs/0011223344556677.pdf              34     File",
    ])
    assert cs.parse_file_list(table, "pdfs") == ["0011223344556677.pdf"]


def test_模拟器拉回不带回server_queue(tmp_path, monkeypatch):
    group = tmp_path / "phone-group"
    monkeypatch.setattr(cs.Transport, "_sim_container", lambda self, g: str(group if g else tmp_path / "phone-data"))
    tr = cs.Transport({"id": "sim", "udid": "sim", "name": "模拟器", "transport": "simulator"})
    q = group / SERVER_QUEUE
    q.mkdir(parents=True)
    (q / "00000000-0000-4000-8000-000000000001.json").write_text(json.dumps({"mark": MARK}), encoding="utf-8")
    (q / "0011223344556677.pdf").write_text(MARK, encoding="utf-8")
    for d in (cs.OUTBOX, cs.READLOG, cs.PDF_OUTBOX):
        (group / d).mkdir(parents=True, exist_ok=True)
        (group / d / "keep.json").write_text("{}", encoding="utf-8")

    for name in (cs.OUTBOX, cs.READLOG):
        dest = tmp_path / f"pulled-{name.rsplit('/', 1)[1]}"
        dest.mkdir()
        tr.pull_group_dir(name, str(dest))
        files = [os.path.join(dp, n) for dp, _ds, ns in os.walk(dest) for n in ns]
        assert files, name   # 拉到了别的文件：拉回本身没坏
        for f in files:
            assert MARK not in open(f, encoding="utf-8").read(), f
    assert "0011223344556677.pdf" not in tr.list_group_files(cs.PDF_OUTBOX)
    assert tr.list_group_files(cs.PDF_OUTBOX) == ["keep.json"]


# ---------------------------------------------------------------- Swift 纯函数

MAIN = r'''
import Foundation

// App 里的 Fixture、SharedStore 在 Shared/Fixture.swift、SparkTask.swift；单独编译时给最小的替身
enum Fixture { static func groupContainer(_ u: URL?) -> URL? { u } }
enum SharedStore { static let groupID = "group.test" }

let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]

func date(_ s: Double) -> Date { Date(timeIntervalSince1970: s) }
func item(_ d: [String: Any]) -> ServerQueue.Item {
    ServerQueue.Item(id: d["id"] as! String, kind: ServerQueue.Kind(rawValue: d["kind"] as? String ?? "sync")!,
                     path: d["path"] as? String, payload: d["payload"] as? [String: Any] ?? [:],
                     created: date(d["created"] as! Double), editedAt: date(d["edited"] as! Double),
                     seq: d["seq"] as? Int ?? 0)
}

if let items = input["order"] as? [[String: Any]] {
    out["ordered"] = ServerQueue.ordered(items.map(item)).map(\.id)
    out["ready"] = ServerQueue.ready(items.map(item)).map(\.id)
}

if let cases = input["classify"] as? [[Any]] {
    out["classify"] = cases.map { c -> String in
        let a: ServerQueue.Attempt
        switch c[0] as! String {
        case "offline": a = .offline
        case "timeout": a = .timeout
        case "cert": a = .certMismatch
        default: a = .http(status: c[1] as! Int, code: c.count > 2 ? c[2] as? String : nil)
        }
        switch ServerQueue.classify(a) {
        case .success: return "success"
        case .transient: return "transient"
        case .halt: return "halt"
        case .terminal: return "terminal"
        }
    }
}

if let ids = input["validID"] as? [String] { out["validID"] = ids.map(ServerQueue.validID) }

if let dirPath = input["dir"] as? String {
    let dir = URL(fileURLWithPath: dirPath)
    var steps: [[String: Any]] = []
    func snap() -> [String: Any] {
        let names = ((try? FileManager.default.contentsOfDirectory(atPath: dir.path)) ?? []).sorted()
        let items = ServerQueue.ordered(ServerQueue.load(from: dir))
        let rawKeys = items.first.flatMap { try? Data(contentsOf: ServerQueue.fileURL($0.id, in: dir)) }
            .flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }.map { Array($0.keys).sorted() } ?? []
        return ["files": names, "rawKeys": rawKeys,
                "items": items.map { ["id": $0.id, "kind": $0.kind.rawValue, "path": $0.path ?? NSNull(),
                                      "payload": $0.payload, "attempts": $0.attempts,
                                      "last_error": $0.lastError ?? NSNull(),
                                      "edited": $0.editedAt.timeIntervalSince1970,
                                      "created": $0.created.timeIntervalSince1970, "seq": $0.seq] }]
    }
    var made: [String: ServerQueue.Item] = [:]
    for step in input["steps"] as! [[String: Any]] {
        var r: [String: Any] = [:]
        switch step["do"] as! String {
        case "enqueue":
            let it = try! ServerQueue.enqueue(kind: ServerQueue.Kind(rawValue: step["kind"] as! String)!,
                                              path: step["path"] as? String, payload: step["payload"] as! [String: Any],
                                              editedAt: (step["edited"] as? Double).map(date),
                                              now: date(step["now"] as! Double), in: dir)
            made[step["name"] as! String] = it
            r["id"] = it.id
        case "finish":
            let name = step["name"] as! String
            let current = ServerQueue.load(from: dir).first { $0.id == made[name]!.id } ?? made[name]!
            let outcome: ServerQueue.Outcome = ["success": .success, "transient": .transient, "halt": .halt,
                                                "terminal": .terminal][step["outcome"] as! String]!
            let next = try! ServerQueue.finish(current, outcome: outcome, error: step["error"] as? String, in: dir)
            r["kept"] = next != nil
        case "raw":
            // 直接写一个文件（旧版本写的、没有 seq 的那种）
            try! JSONSerialization.data(withJSONObject: step["obj"]!).write(to: dir.appending(path: step["file"] as! String))
        case "garbage":
            try! Data((step["text"] as! String).utf8).write(to: dir.appending(path: step["file"] as! String))
        default: break
        }
        r.merge(snap()) { a, _ in a }
        steps.append(r)
    }
    out["steps"] = steps
}

FileHandle.standardOutput.write(try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]))
'''


def _probe():
    return build("server_queue", ["Shared/ServerQueue.swift"], MAIN)


def _id(n):
    return f"00000000-0000-4000-8000-{n:012d}"


@needs_swiftc
def test_排序_按edited_at再created再id():
    items = [
        {"id": _id(1), "path": "Spark/a.md", "created": 30, "edited": 20},
        {"id": _id(2), "path": "Spark/b.md", "created": 10, "edited": 10},
        {"id": _id(3), "path": "Spark/c.md", "created": 5, "edited": 20},
        {"id": _id(4), "path": "Spark/d.md", "created": 5, "edited": 20},
    ]
    out = _probe().run({"order": items})
    assert out["ordered"] == [_id(2), _id(3), _id(4), _id(1)]


@needs_swiftc
def test_排序_时刻完全一样按入队序号_不按id():
    """时刻只存到毫秒：同一毫秒入队的几件按 seq 排，id（随机 UUID）只在 seq 也一样时才用。"""
    items = [
        {"id": _id(1), "created": 7, "edited": 7, "seq": 30},
        {"id": _id(2), "created": 7, "edited": 7, "seq": 10},
        {"id": _id(3), "created": 7, "edited": 7, "seq": 20},
        {"id": _id(4), "created": 7, "edited": 7},          # 旧文件没有 seq：按 0，排最前
        {"id": _id(5), "created": 7, "edited": 7},
    ]
    out = _probe().run({"order": items})
    assert out["ordered"] == [_id(4), _id(5), _id(2), _id(3), _id(1)]


@needs_swiftc
def test_同一毫秒连着入队_读回按入队顺序_旧文件没有seq照常读(tmp_path):
    d = tmp_path / "server-queue"
    old = {"id": _id(9), "kind": "task", "path": None, "payload": {"type": "podcast_update"},
           "created": "1970-01-01T00:01:40.000Z", "edited_at": "1970-01-01T00:01:40.000Z",
           "attempts": 0, "last_error": None}
    steps = [{"do": "enqueue", "name": f"n{i}", "kind": "task", "payload": {"n": i}, "now": 100} for i in range(8)]
    steps.append({"do": "raw", "file": f"{_id(9)}.json", "obj": old})
    out = _probe().run({"dir": str(d), "steps": steps})["steps"]
    ids = [s["id"] for s in out[:8]]
    seqs = [it["seq"] for it in out[7]["items"]]
    assert [it["id"] for it in out[7]["items"]] == ids, "同一毫秒入队：按入队顺序排，不按随机 id"
    assert seqs == sorted(seqs) and len(set(seqs)) == 8, "同一进程里 seq 严格递增"
    last = out[8]["items"]
    assert last[0]["id"] == _id(9) and last[0]["seq"] == 0, "旧文件没有 seq：照常读，按 0 排"
    assert [it["id"] for it in last[1:]] == ids


@needs_swiftc
def test_同一路径串行_不分大小写和Unicode写法_没路径的都放出():
    nfc, nfd = "Spark/笔记/café.md", "Spark/笔记/café.md"
    items = [
        {"id": _id(1), "path": "Spark/A.md", "created": 1, "edited": 5},
        {"id": _id(2), "path": "spark/a.md", "created": 2, "edited": 3},     # 同一个文件，更早改的
        {"id": _id(3), "path": nfc, "created": 3, "edited": 7},
        {"id": _id(4), "path": nfd, "created": 4, "edited": 8},              # NFD 写法，同一个文件
        {"id": _id(5), "kind": "task", "created": 5, "edited": 1},           # 任务没路径
        {"id": _id(6), "kind": "task", "created": 6, "edited": 2},
        {"id": _id(7), "path": "Spark/b.md", "created": 7, "edited": 9},
    ]
    out = _probe().run({"order": items})
    assert out["ready"] == [_id(5), _id(6), _id(2), _id(3), _id(7)]


CLASSIFY = [
    (["offline"], "transient"), (["timeout"], "transient"), (["cert"], "halt"),
    (["http", 200], "success"), (["http", 201], "success"), (["http", 202], "success"), (["http", 204], "success"),
    (["http", 429, "busy"], "transient"),
    (["http", 503, "sync_busy"], "transient"), (["http", 503, "file_changing"], "transient"),
    (["http", 507, "conflicts_full"], "transient"), (["http", 507, "readlog_full"], "transient"),
    (["http", 500], "transient"), (["http", 502], "transient"),
    (["http", 409, "idempotency_in_progress"], "transient"),
    (["http", 408], "transient"), (["http", 423], "transient"), (["http", 425], "transient"),
    (["http", 401, "unauthorized"], "halt"), (["http", 409, "client_too_old"], "halt"),
    (["http", 409, "conflict"], "terminal"), (["http", 409, "taken"], "terminal"), (["http", 409], "terminal"),
    (["http", 400, "bad_path"], "terminal"), (["http", 403], "terminal"), (["http", 404], "terminal"),
    (["http", 413], "terminal"), (["http", 422, "idempotency_key_reused"], "terminal"),
    (["http", 302], "transient"),
]


@needs_swiftc
def test_结果分类表():
    out = _probe().run({"classify": [c for c, _ in CLASSIFY]})
    got = dict(zip([json.dumps(c) for c, _ in CLASSIFY], out["classify"]))
    want = {json.dumps(c): w for c, w in CLASSIFY}
    assert got == want


@needs_swiftc
def test_id写法_只收小写UUID():
    u = "0a1b2c3d-4e5f-4a7b-8c9d-0e1f2a3b4c5d"
    out = _probe().run({"validID": [u, u.upper(), "../x", "", "abc", u + "/.."]})
    assert out["validID"] == [True, False, False, False, False, False]


@needs_swiftc
def test_原子写入后读回_出队(tmp_path):
    d = tmp_path / "server-queue"
    payload = {"type": "save", "path": "Spark/剪藏/a.md", "content": "正文\n" * 3, "n": 3}
    steps = [
        {"do": "enqueue", "name": "a", "kind": "sync", "path": "Spark/剪藏/a.md", "payload": payload, "now": 100, "edited": 90.125},
        {"do": "enqueue", "name": "b", "kind": "task", "payload": {"type": "podcast_update"}, "now": 101},
        {"do": "garbage", "file": "坏.json", "text": "{坏"},
        {"do": "finish", "name": "a", "outcome": "transient", "error": "连不上电脑"},
        {"do": "finish", "name": "a", "outcome": "halt", "error": "令牌不对"},
        {"do": "finish", "name": "b", "outcome": "terminal", "error": "400 bad_path"},
        {"do": "finish", "name": "a", "outcome": "success"},
    ]
    out = _probe().run({"dir": str(d), "steps": steps})["steps"]
    a_id, b_id = out[0]["id"], out[1]["id"]

    # 入队：一件一个 <id>.json，没留下临时文件；读回的字段跟写进去的一样
    assert out[1]["files"] == sorted([f"{a_id}.json", f"{b_id}.json"])
    a = dict(out[1]["items"][0])
    assert a.pop("seq") > 0
    assert a == {"id": a_id, "kind": "sync", "path": "Spark/剪藏/a.md", "payload": payload, "attempts": 0,
                 "last_error": None, "edited": 90.125, "created": 100}
    b = out[1]["items"][1]
    assert b["kind"] == "task" and b["path"] is None and b["edited"] == b["created"] == 101
    # 文件里的字段名（E2、E3 和以后的工具按它读）
    assert out[1]["rawKeys"] == sorted(["id", "kind", "path", "payload", "created", "edited_at", "seq", "attempts", "last_error"])
    # 解不开的文件跳过，不影响别的
    assert len(out[2]["items"]) == 2 and "坏.json" in out[2]["files"]
    # 暂时性、停队列：留着，attempts 加一，记下 last_error
    assert out[3]["kept"] and out[3]["items"][0]["attempts"] == 1 and out[3]["items"][0]["last_error"] == "连不上电脑"
    assert out[4]["kept"] and out[4]["items"][0]["attempts"] == 2 and out[4]["items"][0]["last_error"] == "令牌不对"
    assert out[4]["items"][0]["payload"] == payload
    # 终结、成功：删文件
    assert not out[5]["kept"] and f"{b_id}.json" not in out[5]["files"]
    assert not out[6]["kept"] and out[6]["files"] == ["坏.json"] and out[6]["items"] == []
    assert not any(n.endswith(".tmp") for s in out for n in s["files"])


def test_写文件先写临时文件再rename():
    src = swift_src("Shared/ServerQueue.swift")
    body = src[src.index("static func write("):src.index("/// 入队")]
    assert re.search(r"let tmp = dir\.appending\(path: \"\.", body)   # 同目录、点开头的临时文件
    assert "try data.write(to: tmp)" in body and "rename(tmp.path, fileURL(item.id, in: dir).path)" in body
    assert body.index("try data.write(to: tmp)") < body.index("rename(")


def test_ServerQueue只在服务端同步那几个文件里用():
    """E2.0 只加骨架；E2 接上同步（ServerSync.swift 入队、ServerSyncCore.swift 交队列），E3 接任务（ServerTasks.swift）。
    别的文件不直接碰队列。"""
    root = os.path.join(os.path.dirname(__file__), "..", "apps", "mobile-ios")
    users = []
    for dp, _ds, ns in os.walk(root):
        for n in ns:
            if n.endswith(".swift") and n not in ("ServerQueue.swift", "ServerSync.swift", "ServerSyncCore.swift",
                                                       "ServerTasks.swift"):
                if "ServerQueue." in open(os.path.join(dp, n), encoding="utf-8").read():
                    users.append(n)
    assert users == []
