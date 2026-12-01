"""笔记库分层搬家，手机同步这一侧（docs/笔记库分层方案.md §3）：
- 文件树的 moves 字段（ServerSyncCore.parseMoves）、PUT 和 /sync/item 回答里的 actual_path（ServerSyncCore.last、ServerResults）；
- 没有 moves、没有 actual_path 时跟原来一样；
- 每篇读到哪儿（ReadingPositions.retarget）跟着换路径。
用 swiftc 单独编出来跑（tests/swift_probe.py），不碰真库和 ~/.spark。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pytest  # noqa: E402
from swift_probe import build, needs_swiftc  # noqa: E402

pytestmark = [needs_swiftc]

SOURCES = ["Spark/ServerAPI.swift", "Shared/ServerQueue.swift", "Spark/PendingEdits.swift", "Spark/PDFOutbox.swift",
           "Spark/ServerSyncCore.swift", "Spark/VaultMoves.swift"]

MAIN = r'''
import Foundation
// App 里的 NetGate、Fixture、SharedStore 在 Shared/ 下；单独编译时给最小的替身
enum NetGate { static func check() throws {} }
enum Fixture { static func groupContainer(_ u: URL?) -> URL? { u } }
enum SharedStore { static let groupID = "group.test" }
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]
func nn(_ s: String?) -> Any { if let s { return s }; return NSNull() }
out["last"] = (input["last"] as! [[Any]]).map { c -> [Any] in
    let l = ServerSyncCore.last(status: c[0] as! Int, body: Data((c[1] as! String).utf8))
    return [nn(l?.state), nn(l?.appliedSHA), nn(l?.kind), nn(l?.actualPath)]
}
out["moves"] = (input["trees"] as! [String]).map { t -> [String: Any] in
    let m = ServerSyncCore.parseMoves(Data(t.utf8))
    return ["empty": m.isEmpty, "prefixes": m.prefixes, "resolve": m.resolve("Spark/信息跟进/a/x.md")]
}
// 结果表：actual_path 记进去、读出来
let url = URL(fileURLWithPath: input["file"] as! String)
let l = ServerSyncCore.last(status: 200, body: Data(#"{"ok": true, "applied_sha": "abc", "actual_path": "Spark/信息/a/x.md"}"#.utf8))!
ServerResults.record("q1", last: l, text: "ok", type: "save", path: "Spark/信息跟进/a/x.md", at: Date(timeIntervalSince1970: 5), in: url)
ServerResults.record("q2", last: ServerSyncCore.last(status: 200, body: Data(#"{"ok": true}"#.utf8))!, text: "ok", type: "save", path: "p",
                     at: Date(timeIntervalSince1970: 5), in: url)
let rows = ServerResults.load(url)
out["results"] = ["q1": nn(ServerResults.last(rows["q1"]!)?.actualPath), "q2": nn(ServerResults.last(rows["q2"]!)?.actualPath),
                  "q1row": rows["q1"]!["actual_path"] as Any, "q2has": rows["q2"]!["actual_path"] != nil]
print(String(data: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), encoding: .utf8)!)
'''

H64 = "a" * 64

TREES = [
    json.dumps({"version": 1, "files": [], "moves": {"version": 1, "prefixes": {"Spark/信息跟进/": "Spark/信息/"}, "trashed": [], "rewritten": {}}}),
    json.dumps({"version": 1, "files": []}),                       # 没搬过家：没有 moves
    json.dumps({"version": 1, "files": [], "moves": {"prefixes": {"bad": "x/"}}}),   # 写法不对的前缀丢掉
    json.dumps({"version": 1, "files": [], "moves": "x"}),
    "{坏的",
]


def test_文件树的moves和actual_path(tmp_path):
    probe = build("vault_moves_sync", SOURCES, MAIN)
    last = [
        [200, json.dumps({"ok": True, "applied_sha": H64, "actual_path": "Spark/播客/Y/a.md"})],
        [200, json.dumps({"ok": True, "applied_sha": H64})],                         # 没换路径：没有这一项
        [200, json.dumps({"ok": True, "actual_path": "../evil.md"})],                 # 不合规的路径不收
        [200, json.dumps({"ok": True, "actual_path": "/abs.md"})],
        [200, json.dumps({"ok": True, "actual_path": 5})],
        [410, json.dumps({"error": {"code": "gone", "message": "m"}})],
        [409, json.dumps({"error": {"code": "conflict", "message": "m"}})],
    ]
    got = probe.run({"last": last, "trees": TREES, "file": str(tmp_path / "results.json")})
    assert got["last"] == [["done", H64, None, "Spark/播客/Y/a.md"], ["done", H64, None, None], ["done", None, None, None],
                           ["done", None, None, None], ["done", None, None, None], ["failed", None, "gone", None],
                           ["failed", None, "conflict", None]]
    assert got["moves"][0] == {"empty": False, "prefixes": {"Spark/信息跟进/": "Spark/信息/"}, "resolve": "Spark/信息/a/x.md"}
    for i in (1, 2, 3, 4):
        assert got["moves"][i]["empty"] is True and got["moves"][i]["resolve"] == "Spark/信息跟进/a/x.md", i
    assert got["results"] == {"q1": "Spark/信息/a/x.md", "q2": None, "q1row": "Spark/信息/a/x.md", "q2has": False}


POS_MAIN = r'''
import Foundation
var p = ReadingPositions()
p.set(path: "Spark/Dwarkesh/notes/a.md", tab: "note", value: 12)
p.set(path: "Spark/播客/Dwarkesh/notes/a.md", tab: "note", value: 3)      // 新路径下已经有记录
p.set(path: "Spark/Dwarkesh/notes/b.md", tab: "note", value: 7)
p.set(path: "Spark/剪藏/c.md", tab: "doc", value: 2)
p.retarget { $0.hasPrefix("Spark/Dwarkesh/") ? "Spark/播客/" + $0.dropFirst(6) : $0 }
let out: [String: Any] = [
    "a_old": p.position(path: "Spark/Dwarkesh/notes/a.md", tab: "note") ?? -1,
    "a_new": p.position(path: "Spark/播客/Dwarkesh/notes/a.md", tab: "note") ?? -1,
    "b_old": p.position(path: "Spark/Dwarkesh/notes/b.md", tab: "note") ?? -1,
    "b_new": p.position(path: "Spark/播客/Dwarkesh/notes/b.md", tab: "note") ?? -1,
    "c": p.position(path: "Spark/剪藏/c.md", tab: "doc") ?? -1,
    "count": p.docs.count]
print(String(data: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), encoding: .utf8)!)
'''


def test_读到哪儿跟着换路径():
    got = build("reading_positions_retarget", ["Spark/ReadingPositions.swift"], POS_MAIN).run({})
    # 新路径下已经有记录的，旧的不动（不合并、不丢）；没记录的换过去；别的路径不动
    assert got == {"a_old": 12, "a_new": 3, "b_old": -1, "b_new": 7, "c": 2, "count": 4}
