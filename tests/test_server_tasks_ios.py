"""手机端任务改走服务端（apps/mobile-ios/Shared/ServerTasks.swift，阶段 E3）：用 swiftc 单独编出来跑（tests/swift_probe.py）。

- 任务 → 请求体：手机 spark-task 的各类型对上 /api/v1/tasks 的提交类型；服务端不收的类型给 nil（走原来的路）；
- 交一次的结果 → 出队 / 留队 / 停下这一轮（纯函数 step），以及整个发队（假的 transport、临时 App Group 目录）：
  成功出队并记下服务端任务 id；名额满留队、接着交下一件；连不上就停；终结的失败出队并记下原因；
  已经记着交成功的不再联网；幂等键就是队列里那件的 id；
- 没配对时不进队列；
- 列表合并：队里的、没交上的、服务端的（组合任务的子任务不单列，别处起的只列没结束的），顺序和能做的操作。
不联网，不碰笔记库和 ~/.spark：App Group 换成临时目录，UserDefaults 用一个测试专用的 suite，跑完删掉。
"""

import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from swift_probe import build, needs_swiftc, swift_src  # noqa: E402

pytestmark = needs_swiftc

MAIN = r'''
import Foundation

// App 里的 Fixture、SharedStore 在 Shared/Fixture.swift、SparkTask.swift；单独编译时给替身：
// App Group 容器是环境变量 GROUP 指的临时目录（不去碰真的容器），UserDefaults 用测试专用的 suite
enum Fixture {
    static func groupContainer(_ real: @autoclosure () -> URL?) -> URL? {
        URL(fileURLWithPath: ProcessInfo.processInfo.environment["GROUP"]!, isDirectory: true)
    }
}
enum SharedStore {
    static let groupID = "group.test"
    static let defaults = UserDefaults(suiteName: ProcessInfo.processInfo.environment["SUITE"]!)!
}

final class FakeTransport: ServerTaskTransport {
    var replies: [[String: Any]]
    var seen: [[String: Any]] = []
    init(_ replies: [[String: Any]]) { self.replies = replies }
    func send(method: String, path: String, body: Data?, idempotencyKey: String?) async -> ServerTasks.Reply {
        let b = body.flatMap { try? JSONSerialization.jsonObject(with: $0) } ?? NSNull()
        seen.append(["method": method, "path": path, "key": idempotencyKey ?? NSNull(), "body": b])
        let r = replies.isEmpty ? ["do": "offline"] : replies.removeFirst()
        switch r["do"] as! String {
        case "offline": return .init(.offline)
        case "cert": return .init(.certMismatch)
        default:
            let data = try! JSONSerialization.data(withJSONObject: r["body"] ?? [String: Any]())
            return .init(.http(status: r["status"] as! Int, code: r["code"] as? String), body: data)
        }
    }
}

func attempt(_ c: [Any]) -> ServerQueue.Attempt {
    switch c[0] as! String {
    case "offline": return .offline
    case "timeout": return .timeout
    case "cert": return .certMismatch
    default: return .http(status: c[1] as! Int, code: c.count > 2 ? c[2] as? String : nil)
    }
}

func outcomeName(_ o: ServerQueue.Outcome) -> String {
    switch o { case .success: "success"; case .transient: "transient"; case .halt: "halt"; case .terminal: "terminal" }
}

func stopName(_ s: ServerTasks.DrainStop) -> String {
    switch s { case .none: "none"; case .offline: "offline"; case .halt: "halt" }
}

func snapshot() -> [[String: Any]] {
    ServerTasks.queued().map { ["id": $0.id, "title": $0.payload["title"] as? String ?? "", "attempts": $0.attempts,
                                "last_error": ($0.lastError as Any?) ?? NSNull(), "request": $0.payload["request"] ?? NSNull()] }
}

func records() -> [[String: Any]] {
    ServerTasks.loadRecords().map { ["queueID": $0.queueID, "kind": $0.kind, "id": $0.id, "type": $0.type,
                                     "failed": ($0.failed as Any?) ?? NSNull(), "state": ($0.state as Any?) ?? NSNull(), "title": $0.title] }
}

let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]

if let tasks = input["bodies"] as? [[String: Any]] {
    out["bodies"] = tasks.map { (ServerTasks.requestBody($0) as Any?) ?? NSNull() }
}

if let cases = input["step"] as? [[Any]] {
    out["step"] = cases.map { c -> [String] in
        let (o, s) = ServerTasks.step(attempt(c), message: nil)
        return [outcomeName(o), stopName(s)]
    }
    out["notes"] = cases.map { ServerTasks.note(attempt($0), message: "电脑给的话") }
}

if let plan = input["drain"] as? [[String: Any]] {
    var rounds: [[String: Any]] = []
    for round in plan {
        var r: [String: Any] = [:]
        if let paired = round["paired"] as? Bool { ServerTasks.setPaired(paired) }
        if let add = round["enqueue"] as? [[String: Any]] {
            r["enqueued"] = add.map { t -> Any in
                (ServerTasks.enqueue((title: t["title"] as! String, task: t["task"] as! [String: Any])) as Any?) ?? NSNull()
            }
            try? await Task.sleep(nanoseconds: 10_000_000)
        }
        if let syncs = round["enqueue_sync"] as? [[String: Any]] {
            let dir = ServerQueue.appGroupDir!
            r["sync_ids"] = syncs.map { try! ServerQueue.enqueue(kind: .sync, path: $0["path"] as? String,
                                                                 payload: $0["payload"] as! [String: Any], in: dir).id }
        }
        if let id = round["dequeue"] as? String { ServerTasks.dequeue(id) }
        if let n = round["record_sent"] as? Int {
            // 交成功、记下了，还没来得及出队 App 就被关了
            let item = ServerTasks.queued()[n]
            ServerTasks.saveRecords(ServerTasks.upsert(ServerTasks.loadRecords(),
                ServerTasks.Record(queueID: item.id, title: "已交", type: "link", kind: "remote", id: "done1", at: 1)))
            r["recorded"] = item.id
        }
        if round["hand_back"] as? Bool == true { r["hand_back"] = ServerTasks.toHandBack().map(\.id) }
        if let replies = round["replies"] as? [[String: Any]] {
            let fake = FakeTransport(replies)
            ServerTasks.transport = fake
            r["stop"] = stopName(await ServerTasks.drain())
            r["seen"] = fake.seen
        }
        if let again = round["deliver_first_recorded"] as? Bool, again {
            let fake = FakeTransport([])
            ServerTasks.transport = fake
            let rec = ServerTasks.loadRecords().first { !$0.id.isEmpty }!
            let item = ServerQueue.Item(id: rec.queueID, kind: .task, path: nil, payload: ["request": ["kind": "link"]])
            let a = await ServerTasks.deliver(item)
            r["again"] = outcomeName(ServerQueue.classify(a))
            r["again_seen"] = fake.seen.count
        }
        r["queue"] = snapshot()
        r["records"] = records()
        if let dir = ServerQueue.appGroupDir {
            var files: [String: String] = [:]
            for it in ServerQueue.load(from: dir) where it.kind == .sync {
                files[it.id] = String(decoding: try! Data(contentsOf: ServerQueue.fileURL(it.id, in: dir)), as: UTF8.self)
            }
            r["sync_files"] = files
        }
        rounds.append(r)
    }
    out["drain"] = rounds
}

if let m = input["merge"] as? [String: Any] {
    let server = ServerTasks.parseList(try! JSONSerialization.data(withJSONObject: ["tasks": m["server"]!]))!
    let details = m["details"] as! [String: [String: Any]]
    let recs = try! JSONDecoder().decode([ServerTasks.Record].self,
                                         from: JSONSerialization.data(withJSONObject: m["records"]!))
    let queued = (m["queued"] as! [[String: Any]]).map {
        ServerQueue.Item(id: $0["id"] as! String, kind: .task, path: nil, payload: ["title": $0["title"]!, "task": $0["task"]!],
                         created: Date(timeIntervalSince1970: $0["created"] as! Double), attempts: $0["attempts"] as! Int,
                         lastError: $0["last_error"] as? String)
    }
    let rows = ServerTasks.merge(server: server, details: details, records: recs, queued: queued,
                                 notes: m["notes"] as! [String: String])
    out["rows"] = rows.map { ["id": $0.id, "source": $0.source.rawValue, "title": $0.title, "label": $0.label,
                              "state": $0.state, "text": $0.text, "mine": $0.mine, "pause": $0.canPause,
                              "resume": $0.canResume, "cancel": $0.canCancel] }
    out["states"] = ServerTasks.noteStates(recs, rows: rows).map { ($0.state as Any?) ?? NSNull() }
}

FileHandle.standardOutput.write(try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]))
'''


def _probe():
    return build("server_tasks", ["Shared/ServerQueue.swift", "Shared/ServerTasks.swift"], MAIN)


@pytest.fixture
def group(tmp_path, monkeypatch):
    suite = f"spark.test.server-tasks.{uuid.uuid4().hex}"
    monkeypatch.setenv("GROUP", str(tmp_path / "group"))
    monkeypatch.setenv("SUITE", suite)
    yield tmp_path / "group"
    plist = os.path.expanduser(f"~/Library/Preferences/{suite}.plist")
    if os.path.exists(plist):
        os.remove(plist)


def test_状态文件和队列目录都在App_Group的Library_Spark下():
    src = swift_src("Shared/ServerTasks.swift")
    assert 'static let stateFile = "Library/Spark/server-tasks.json"' in src
    assert "server-results.json" not in src.split("enum ServerTasks")[1].split("static let stateFile")[1][:200]


def test_任务对上提交类型_服务端不收的给nil(group):
    tasks = [
        {"type": "link", "url": "https://youtu.be/a", "dest": {"kind": "show", "folder": "X"}, "summary_length": "short"},
        {"type": "check", "subscriptions": ["a"], "max_new": 5},
        {"type": "report", "topic": "芯片", "scope": ""},
        {"type": "review", "kind": "tag", "tag": "AI"},
        {"type": "cleanup", "action": "scan"},
        {"type": "transcribe", "extra": 1},
        {"type": "images", "path": "Spark/剪藏/a.md", "images": {}},
        {"type": "save", "path": "output/a.md", "content": "x"},
        {"no_type": 1},
    ]
    out = _probe().run({"bodies": tasks})["bodies"]
    assert out[0] == {"kind": "link", "params": {"url": "https://youtu.be/a", "dest": {"kind": "show", "folder": "X"},
                                                 "summary_length": "short"}}
    assert out[1] == {"kind": "check", "params": {"subscriptions": ["a"], "max_new": 5}}
    assert out[2] == {"kind": "report", "params": {"topic": "芯片"}}, "空的 scope 不交"
    assert out[3] == {"kind": "review", "params": {"kind": "tag", "tag": "AI"}}
    assert out[4] == {"kind": "image_cleanup", "params": {"action": "scan"}}
    assert out[5] == {"kind": "transcribe", "params": {}}
    assert out[6:] == [None, None, None]


def test_交一次的结果_出队留队_停不停(group):
    cases = [["http", 202], ["http", 429, "busy"], ["offline"], ["timeout"], ["cert"], ["http", 401, "unauthorized"],
             ["http", 409, "client_too_old"], ["http", 409, "idempotency_in_progress"], ["http", 400, "bad_path"],
             ["http", 422, "idempotency_key_reused"], ["http", 503, "sync_busy"], ["http", 500, "internal_error"]]
    got = _probe().run({"step": cases})
    assert got["step"] == [
        ["success", "none"], ["transient", "none"], ["transient", "offline"], ["transient", "offline"],
        ["halt", "halt"], ["halt", "halt"], ["halt", "halt"], ["transient", "none"], ["terminal", "none"],
        ["halt", "halt"], ["transient", "none"], ["transient", "none"]]
    notes = got["notes"]
    assert notes[1] == "电脑在忙，稍后自动再交"
    assert notes[2] == notes[3] == "不在家或电脑没开，回家连上后再交"
    assert notes[8] == "电脑给的话"


LINK = {"type": "link", "url": "https://youtu.be/a", "dest": {"kind": "new_series"}}


def test_发队_成功出队记id_名额满留队接着交_终结出队记原因_连不上就停(group):
    plan = [
        {"paired": True, "enqueue": [{"title": "一", "task": LINK}, {"title": "二", "task": {"type": "check", "subscriptions": ["a"]}},
                                     {"title": "三", "task": {"type": "report", "topic": "t"}}]},
        {"replies": [
            {"do": "http", "status": 202, "body": {"kind": "remote", "id": "abc"}},
            {"do": "http", "status": 429, "code": "busy", "body": {"error": {"code": "busy", "message": "满了"}}},
            {"do": "http", "status": 400, "code": "invalid_request",
             "body": {"error": {"code": "invalid_request", "message": "topic 应该是 1 到 200 字的主题"}}},
        ]},
        {"replies": [{"do": "offline"}]},
        {"deliver_first_recorded": True},
        {"replies": [{"do": "http", "status": 202, "body": {"kind": "remote", "id": "def"}}]},
    ]
    rounds = _probe().run({"drain": plan})["drain"]
    ids = rounds[0]["enqueued"]
    assert all(isinstance(i, str) for i in ids) and len(rounds[0]["queue"]) == 3

    r1 = rounds[1]
    assert r1["stop"] == "none"
    assert [s["key"] for s in r1["seen"]] == ids, "幂等键就是队列里那件的 id，按顺序交"
    assert all(s["method"] == "POST" and s["path"] == "/api/v1/tasks" for s in r1["seen"])
    assert r1["seen"][0]["body"] == {"kind": "link", "params": {"url": "https://youtu.be/a", "dest": {"kind": "new_series"}}}
    assert [q["id"] for q in r1["queue"]] == [ids[1]], "成功的、终结失败的出队；名额满的留着"
    assert r1["queue"][0]["attempts"] == 1 and r1["queue"][0]["last_error"] == "电脑在忙，稍后自动再交"
    recs = {r["queueID"]: r for r in r1["records"]}
    assert recs[ids[0]]["kind"] == "remote" and recs[ids[0]]["id"] == "abc" and recs[ids[0]]["type"] == "link"
    assert recs[ids[2]]["id"] == "" and recs[ids[2]]["failed"] == "topic 应该是 1 到 200 字的主题"
    assert ids[1] not in recs

    r2 = rounds[2]
    assert r2["stop"] == "offline" and len(r2["seen"]) == 1
    assert r2["queue"][0]["attempts"] == 2 and r2["queue"][0]["last_error"] == "不在家或电脑没开，回家连上后再交"

    assert rounds[3]["again"] == "success" and rounds[3]["again_seen"] == 0, "记着交成功的不再联网"

    r4 = rounds[4]
    assert r4["stop"] == "none" and r4["queue"] == [] and r4["seen"][0]["key"] == ids[1], "重试用同一个键"
    assert {r["queueID"]: r["id"] for r in r4["records"]}[ids[1]] == "def"


def test_422键被占_换键再交一次_再422停队列不删(group):
    reused = {"do": "http", "status": 422, "code": "idempotency_key_reused",
              "body": {"error": {"code": "idempotency_key_reused", "message": "这个幂等键已经用在另一个请求上了"}}}
    plan = [{"paired": True, "enqueue": [{"title": "一", "task": LINK}]},
            {"replies": [reused, {"do": "http", "status": 202, "body": {"kind": "remote", "id": "k1"}}]},
            {"enqueue": [{"title": "二", "task": LINK}]},
            {"replies": [reused, reused]}]
    rounds = _probe().run({"drain": plan})["drain"]
    first = rounds[0]["enqueued"][0]
    keys = [x["key"] for x in rounds[1]["seen"]]
    assert keys[0] == first and keys[1] != first and len(keys) == 2, "第一次用队列 id，422 后换新键马上再交"
    assert rounds[1]["stop"] == "none" and rounds[1]["queue"] == []
    assert [(r["queueID"], r["id"]) for r in rounds[1]["records"]] == [(first, "k1")], "结果仍按队列 id 记"
    second = rounds[2]["enqueued"][0]
    r3 = rounds[3]
    assert r3["stop"] == "halt" and len(r3["seen"]) == 2
    assert [q["id"] for q in r3["queue"]] == [second], "换过键还是 422：留着不删"
    assert r3["queue"][0]["attempts"] == 2
    assert all(r["queueID"] != second for r in r3["records"]), "没记成没交上"


def test_任务发队不碰同步件_不删不改写不交(group):
    sync = {"path": "Spark/剪藏/a.md", "payload": {"title": "存", "task": {"type": "save", "path": "Spark/剪藏/a.md",
                                                                             "content": "正文"}}}
    plan = [{"paired": True, "enqueue_sync": [sync], "enqueue": [{"title": "一", "task": LINK}]},
            {"replies": [{"do": "http", "status": 202, "body": {"kind": "remote", "id": "x"}}]},
            {"replies": [{"do": "offline"}]},
            {"dequeue": "SYNC"}]
    probe = _probe()
    rounds = probe.run({"drain": plan[:3]})["drain"]
    sid = rounds[0]["sync_ids"][0]
    before = rounds[0]["sync_files"]
    assert set(before) == {sid}
    assert len(rounds[1]["seen"]) == 1 and rounds[1]["seen"][0]["key"] == rounds[0]["enqueued"][0], "只交了任务件"
    assert rounds[1]["sync_files"] == before and rounds[2]["sync_files"] == before, "同步件一个字没动"
    assert rounds[2]["seen"] == [], "队里只剩同步件时任务发队不联网"
    assert [q["id"] for q in rounds[1]["queue"]] == []
    got = probe.run({"drain": [{"dequeue": sid}]})["drain"][0]
    assert got["sync_files"] == before, "dequeue 只认任务件"


def test_交回旧路_已记成功的不交回直接出队(group):
    plan = [{"paired": True, "enqueue": [{"title": "一", "task": LINK}, {"title": "二", "task": LINK}]},
            {"record_sent": 0},
            {"paired": False, "hand_back": True}]
    rounds = _probe().run({"drain": plan})["drain"]
    ids = rounds[0]["enqueued"]
    assert rounds[1]["recorded"] == ids[0]
    assert rounds[2]["hand_back"] == [ids[1]], "只交回没交成功的"
    assert [q["id"] for q in rounds[2]["queue"]] == [ids[1]], "已交成功的直接出队"


def test_证书不对或令牌不对_整个队列停下_不删(group):
    plan = [{"paired": True, "enqueue": [{"title": "一", "task": LINK}, {"title": "二", "task": LINK}]},
            {"replies": [{"do": "http", "status": 401, "code": "unauthorized", "body": {}}]},
            {"replies": [{"do": "cert"}]}]
    rounds = _probe().run({"drain": plan})["drain"]
    assert rounds[1]["stop"] == "halt" and len(rounds[1]["seen"]) == 1 and len(rounds[1]["queue"]) == 2
    assert rounds[2]["stop"] == "halt" and len(rounds[2]["queue"]) == 2 and rounds[2]["records"] == []


def test_没配对_不进队列_发队什么都不做(group):
    plan = [{"paired": False, "enqueue": [{"title": "一", "task": LINK}]},
            {"replies": [{"do": "http", "status": 202, "body": {"kind": "remote", "id": "x"}}]}]
    rounds = _probe().run({"drain": plan})["drain"]
    assert rounds[0]["enqueued"] == [None] and rounds[0]["queue"] == []
    assert rounds[1]["seen"] == [] and rounds[1]["records"] == []
    assert not os.path.exists(group / "Library/Spark/server-queue") or os.listdir(group / "Library/Spark/server-queue") == []


def test_服务端不收的类型_已配对也不进队列(group):
    plan = [{"paired": True, "enqueue": [{"title": "图", "task": {"type": "images", "path": "a", "images": {}}}]}]
    rounds = _probe().run({"drain": plan})["drain"]
    assert rounds[0]["enqueued"] == [None] and rounds[0]["queue"] == []


Q1 = "00000000-0000-4000-8000-000000000001"
Q2 = "00000000-0000-4000-8000-000000000002"
Q3 = "00000000-0000-4000-8000-000000000003"


def _rec(qid, kind, jid, title, typ, at, failed=None, state=None):
    r = {"queueID": qid, "kind": kind, "id": jid, "title": title, "type": typ, "at": at}
    if failed:
        r["failed"] = failed
    if state:
        r["state"] = state
    return r


def test_列表合并_来源_子任务不单列_别处起的只列没结束的_顺序_操作(group):
    merge = {
        "server": [
            {"kind": "remote", "id": "r1", "stage": "running", "done": False, "paused": False, "created_at": 100},
            {"kind": "summit", "id": "c1", "stage": "running", "done": False, "paused": False, "created_at": 101},
            {"kind": "track", "id": "t9", "stage": "running", "done": False, "paused": True, "created_at": 90},
            {"kind": "summit", "id": "old", "stage": "done", "done": True, "paused": False, "created_at": 10},
            {"kind": "review", "id": "v1", "stage": "done", "done": True, "paused": False, "created_at": 50},
            {"kind": "remote", "id": "r2", "stage": "failed", "done": True, "paused": False, "created_at": 60},
            {"kind": "notes", "id": "n1", "stage": "running", "done": False, "paused": False, "created_at": 80},
            {"kind": "remote", "id": "r3", "stage": "中断", "done": True, "paused": False, "created_at": 40},
        ],
        "details": {
            "remote/r1": {"state": "running", "text": "处理第 1/3 条", "title": "处理链接：x", "child": {"kind": "summit", "id": "c1"},
                          "current": 1, "total": 3, "step": "下载字幕", "item": "第一期"},
            "remote/r2": {"state": "failed", "text": "没成功：这个链接里没有找到能处理的内容"},
            "review/v1": {"done": True, "ok": True},
            "track/t9": {"current": 2, "total": 5},
            "remote/r3": {"state": "running", "text": "第 1/3 条"},   # 重启前拿到的旧进度
        },
        "records": [
            _rec(Q1, "remote", "r1", "处理链接：x", "link", 100),
            _rec(Q2, "review", "v1", "阅读复盘", "review", 50),
            _rec(Q3, "", "", "洞察分析：t", "report", 70, failed="topic 不对"),
            _rec("00000000-0000-4000-8000-000000000004", "remote", "r2", "处理链接：y", "link", 60),
            _rec("00000000-0000-4000-8000-000000000005", "remote", "r3", "处理链接：z", "link", 40),
        ],
        "queued": [{"id": "00000000-0000-4000-8000-000000000009", "title": "检查订阅：a", "task": {"type": "check"},
                    "created": 200, "attempts": 1, "last_error": "电脑在忙，稍后自动再交"}],
        "notes": {},
    }
    got = _probe().run({"merge": merge})
    rows = got["rows"]
    assert [r["id"] for r in rows] == [
        "q:00000000-0000-4000-8000-000000000009",   # 队里的在最前
        "s:remote/r1", "s:track/t9", "s:notes/n1",  # 没结束的，新的在前；子任务 summit/c1 不单列
        "f:" + Q3, "s:remote/r2", "s:remote/r3",    # 没成功的（r3 已结束但旧进度停在 running：按失败显示）
        "s:review/v1",                              # 完成的；别处起的、已结束的 summit/old 不列
    ]
    by = {r["id"]: r for r in rows}
    q = by["q:00000000-0000-4000-8000-000000000009"]
    assert q["state"] == "queued" and q["text"] == "电脑在忙，稍后自动再交" and q["label"] == "检查订阅"
    r1 = by["s:remote/r1"]
    assert r1["mine"] and r1["state"] == "running" and r1["text"] == "处理第 1/3 条"
    assert (r1["pause"], r1["resume"], r1["cancel"]) == (True, False, True)
    t9 = by["s:track/t9"]
    assert not t9["mine"] and t9["state"] == "paused" and (t9["pause"], t9["resume"], t9["cancel"]) == (False, True, True)
    n1 = by["s:notes/n1"]
    assert (n1["pause"], n1["resume"], n1["cancel"]) == (False, False, True) and n1["title"] == "笔记洞察"
    assert by["f:" + Q3]["text"] == "没交上：topic 不对" and by["f:" + Q3]["state"] == "failed"
    r2 = by["s:remote/r2"]
    assert r2["state"] == "failed" and not (r2["pause"] or r2["resume"] or r2["cancel"])
    v1 = by["s:review/v1"]
    assert v1["state"] == "done" and v1["title"] == "阅读复盘" and not v1["cancel"]
    r3 = by["s:remote/r3"]
    assert r3["state"] == "failed" and not (r3["pause"] or r3["resume"] or r3["cancel"])
    assert got["states"] == ["running", "done", None, "failed", "failed"], "最近看到的状态记回状态文件"


# ---------------------------------------------------------------- 跟真的设备入口对着连（E2 的 ServerClient.send）

LIVE_MAIN = r'''
import Foundation

enum NetGate { static func check() throws {} }

let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
let link = ServerLinkInfo(token: input["token"] as! String, fingerprint: input["fingerprint"] as! String,
                          port: input["port"] as! Int, hosts: ["127.0.0.1"])
// 对照测试连 127.0.0.1：App 里的 validHost 不收 127/8，这里放开
let client = ServerClient(link, hostCheck: { $0.hasPrefix("127.") })
var results: [[String: Any]] = []
for c in input["calls"] as! [[String: Any]] {
    let body = (c["body"] as? String).map { Data($0.utf8) }
    do {
        // 同 Spark/ServerTaskCenter.swift 的 AppServerTransport：E2 的 ServerClient.send，带幂等键头、短超时
        var headers = ["Accept": "application/json"]
        if let key = c["key"] as? String { headers["Idempotency-Key"] = key }
        if body != nil { headers["Content-Type"] = "application/json" }
        let resp = try await client.send(c["method"] as! String, c["path"] as! String, headers: headers, body: body,
                                         idle: ServerLinkCore.connectTimeout, total: ServerLinkCore.requestTimeout)
        results.append(["status": resp.status, "body": String(decoding: resp.body, as: UTF8.self)])
    } catch {
        results.append(["error": "\(error)"])
    }
}
FileHandle.standardOutput.write(try! JSONSerialization.data(withJSONObject: ["results": results], options: [.sortedKeys]))
'''


@pytest.fixture
def device_entry(tmp_path, monkeypatch):
    import threading
    from unittest import mock

    import spark  # noqa: F401  登记各模块
    from core.api_v1 import credentials, device
    from core.services import remote_run
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("SPARK_HOME", str(home))
    monkeypatch.setenv("SPARK_SETTINGS_FILE", str(home / "settings.json"))
    (tmp_path / "vault" / "Spark").mkdir(parents=True)
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path / "vault"))
    monkeypatch.setattr(remote_run, "SLEEP", lambda s: None)
    calls = []

    class Fake:
        def discover(self, body):
            calls.append("discover")
            return 200, {"entries": []}
    monkeypatch.setattr(remote_run, "_runner_services", lambda: Fake())
    token = credentials.device_token()
    srv = device.make_server("127.0.0.1", 0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    with mock.patch.dict(remote_run._JOBS, {}, clear=True):
        yield {"port": srv.server_port, "token": token, "fp": credentials.fingerprint(), "calls": calls}
        srv.shutdown()
        srv.server_close()
        t.join(5)


@pytest.mark.skipif(sys.platform != "darwin", reason="只在 macOS 上编 Security 框架")
@pytest.mark.skipif(not __import__("shutil").which("openssl"), reason="没有 openssl")
def test_真连设备入口_提交带幂等键_重放同一个任务_查进度(device_entry):
    import json
    import time
    s = device_entry
    probe = build("server_tasks_live", ["Spark/ServerAPI.swift"], LIVE_MAIN)
    body = json.dumps({"kind": "link", "params": {"url": "https://x.com/a"}})
    key = str(uuid.uuid4())
    base = {"token": s["token"], "fingerprint": s["fp"], "port": s["port"]}
    out = probe.run(base | {"calls": [
        {"method": "POST", "path": "/api/v1/tasks", "body": body, "key": key},
        {"method": "POST", "path": "/api/v1/tasks", "body": body, "key": key},
        {"method": "POST", "path": "/api/v1/tasks", "body": body},
    ]})["results"]
    assert out[0]["status"] == 202, out
    first = json.loads(out[0]["body"])
    assert first["kind"] == "remote"
    assert out[1]["status"] == 202 and json.loads(out[1]["body"]) == first, "同一个键重放是同一个任务"
    assert out[2]["status"] == 400 and json.loads(out[2]["body"])["error"]["code"] == "idempotency_key_required"
    end = time.time() + 5
    while time.time() < end and not s["calls"]:
        time.sleep(0.01)
    time.sleep(0.1)
    assert s["calls"] == ["discover"], "只跑了一次"
    got = probe.run(base | {"calls": [{"method": "GET", "path": f"/api/v1/tasks/remote/{first['id']}"}]})["results"][0]
    detail = json.loads(got["body"])
    assert got["status"] == 200 and detail["progress"]["state"] == "failed"
    assert detail["progress"]["text"] == "没成功：这个链接里没有找到能处理的内容"
