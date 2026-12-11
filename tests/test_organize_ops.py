"""手机整理操作的状态机（apps/mobile-ios/Spark/OrganizeOps.swift）：swiftc 单独编出来，按场景跑。

- 现在生效的规则（文件里的 + 还没落定的本机操作）、落定的条件（noop、Mac 没收、任务都交完、同步兜底、解除配对）、
  撤销后的样子、delete_rule 删本机刚折的那条时改成撤销、改名和综述的待交副本什么时候删；
- 旧版 organize-ops.json 缺新字段也能解（不能整份解不开）；
- 智能体名字的清洗跟电脑 core/agent_profile.clean_name 一样；
- 书架上一篇算哪类条目、一期节目的主文件，跟电脑 core/tag_organize._entries 在样例库上的结果一样
  （不一样的话两边对综述成员的看法不同，每次打开都会重写）。
"""

import json
import os
import shutil
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from swift_probe import build, needs_swiftc  # noqa: E402

pytestmark = needs_swiftc

MAIN = r'''
import Foundation
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
func rules(_ a: Any?) -> [OrganizeRules.Rule] {
    OrganizeRules.load(try! JSONSerialization.data(withJSONObject: ["rules": a ?? []]))
}
func ops(_ a: Any?) -> [OrganizeOp] {
    try! JSONDecoder().decode([OrganizeOp].self, from: JSONSerialization.data(withJSONObject: a ?? []))
}
func opJSON(_ o: [OrganizeOp]) -> Any { try! JSONSerialization.jsonObject(with: JSONEncoder().encode(o)) }
func records(_ a: Any?) -> [String: OrganizeOps.Record] {
    var out: [String: OrganizeOps.Record] = [:]
    for r in (a as? [[String: Any]]) ?? [] {
        let q = r["queue"] as! String
        out[q] = OrganizeOps.Record(queueID: q, accepted: r["accepted"] as? Bool ?? false, failed: r["failed"] as? String,
                                    local: r["local"] as? Bool ?? false, result: r["result"] as? [String: Any],
                                    at: (r["at"] as? NSNumber)?.doubleValue ?? 0)
    }
    return out
}
var out: [String: Any] = [:]
out["rules"] = (input["rules"] as! [[String: Any]]).map { c in
    OrganizeOps.rules(file: rules(c["file"]), ops: ops(c["ops"])).map(\.id)
}
out["settle"] = (input["settle"] as! [[String: Any]]).map { c -> [String: Any] in
    var o = ops(c["ops"])
    let changed = OrganizeOps.settle(&o, file: rules(c["file"]), queued: Set((c["queued"] as? [String]) ?? []),
                                     records: records(c["records"]), lastSync: (c["last_sync"] as? NSNumber)?.doubleValue)
    return ["changed": changed, "ops": opJSON(o), "rules": OrganizeOps.rules(file: rules(c["file"]), ops: o).map(\.id)]
}
out["undone"] = opJSON(ops(input["undone"]).map(OrganizeOps.undone))
out["pending_fold"] = (input["pending_fold"] as! [[String: Any]]).map { c -> Any in
    OrganizeOps.pendingFold(for: c["rule"] as! String, in: ops(c["ops"]))?.id ?? NSNull()
}
out["pending"] = (input["pending"] as! [[String: Any]]).map { c -> String in
    let r = records(c["records"])
    switch OrganizeOps.pending(queue: c["queue"] as! String, queued: Set((c["queued"] as? [String]) ?? []),
                               record: r[c["queue"] as! String], lastSync: (c["last_sync"] as? NSNumber)?.doubleValue) {
    case .keep: return "keep"
    case .dropDone: return "done"
    case .dropRejected(let why): return "rejected:" + why
    }
}
out["decode"] = (input["decode"] as! [String]).map { s -> Any in
    (try? JSONDecoder().decode([OrganizeOp].self, from: Data(s.utf8))).map(opJSON) ?? NSNull()
}
out["names"] = (input["names"] as! [Any]).map { OrganizeOps.cleanName($0) ?? "" }
out["entries"] = (input["entries"] as! [[String: Any]]).map { c -> [String: Any] in
    ["type": OrganizeOps.entryType(category: c["category"] as! String, brief: c["brief"] as? Bool ?? false),
     "main": OrganizeOps.mainFile(c["paths"] as! [String])]
}
print(String(decoding: try! JSONSerialization.data(withJSONObject: out), as: UTF8.self))
'''

A, B, C = "aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"
Q1, Q2 = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"


def R(rid, name="组", where=None):
    return {"id": rid, "kind": "fold", "name": name, "where": where or {"folder": "信息/" + rid[:3]}, "created_at": 1}


def OP(id_, action, rule=None, at=1.0, q=Q1, uq=None, **kw):
    o = {"id": id_, "action": action, "plan": "{}", "said": "", "at": at, "undone": False, "settled": False,
         "noop": False, "localOnly": False}
    if rule:
        o["ruleID"] = rule["id"]
        o["ruleJSON"] = json.dumps(rule, ensure_ascii=False)
    if q:
        o["queueID"] = q
    if uq:
        o["undoQueueID"] = uq
    o.update(kw)
    return o


INPUT = {
    "rules": [
        # 0 本机 fold 还没落定：叠加出来
        {"file": [R(A)], "ops": [OP("op0000000001", "fold", R(B))]},
        # 1 noop 的 fold：不叠加
        {"file": [R(A)], "ops": [OP("op0000000001", "fold", R(B), noop=True)]},
        # 2 撤销了的 fold，文件里已经有（Mac 处理过指令、还没处理撤销）：拿掉
        {"file": [R(A), R(B)], "ops": [OP("op0000000001", "fold", R(B), undone=True)]},
        # 3 delete_rule 没落定：拿掉；4 撤销了的 delete_rule：放回
        {"file": [R(A), R(B)], "ops": [OP("op0000000001", "delete_rule", R(A))]},
        {"file": [R(B)], "ops": [OP("op0000000001", "delete_rule", R(A), undone=True)]},
        # 5 落定了的不叠加
        {"file": [R(A)], "ops": [OP("op0000000001", "fold", R(B), settled=True)]},
    ],
    "settle": [
        # 0 fold 交上去 Mac 回 noop（条件已经有了）：换成 Mac 那条的 id，标 noop、落定
        {"file": [R(C)], "ops": [OP("op0000000001", "fold", R(B))],
         "records": [{"queue": Q1, "accepted": True, "result": {"status": "noop", "rule": C}, "at": 5}]},
        # 1 已经撤销的 fold 回 noop：不换 id（撤销按原来的），照样落定、不叠加
        {"file": [R(C)], "ops": [OP("op0000000001", "fold", R(B), undone=True, uq=Q2)],
         "records": [{"queue": Q1, "accepted": True, "result": {"status": "noop", "rule": C}, "at": 5}], "queued": [Q2]},
        # 2 delete_rule 回 noop（Mac 上已经没有）：落定
        {"file": [R(A)], "ops": [OP("op0000000001", "delete_rule", R(A))],
         "records": [{"queue": Q1, "accepted": True, "result": {"status": "noop", "rule": ""}, "at": 5}]},
        # 3 Mac 没收（400）：落定、记原因，以文件为准
        {"file": [], "ops": [OP("op0000000001", "fold", R(B))], "records": [{"queue": Q1, "failed": "plan 不对", "at": 5}]},
        # 4 还在队列里：不落定
        {"file": [], "ops": [OP("op0000000001", "fold", R(B))], "queued": [Q1]},
        # 5 交完、文件里有了：落定
        {"file": [R(B)], "ops": [OP("op0000000001", "fold", R(B))], "records": [{"queue": Q1, "accepted": True, "result": {"status": "applied"}, "at": 5}]},
        # 6 交完、文件里还没有、之后没同步过：不落定
        {"file": [], "ops": [OP("op0000000001", "fold", R(B))], "records": [{"queue": Q1, "accepted": True, "result": {"status": "applied"}, "at": 5}],
         "last_sync": 4},
        # 7 兜底：交完、之后同步成功过，文件里还是没有：以文件为准，落定
        {"file": [], "ops": [OP("op0000000001", "fold", R(B))], "records": [{"queue": Q1, "accepted": True, "result": {"status": "applied"}, "at": 5}],
         "last_sync": 6},
        # 8 撤销也交了，兜底同样要两件都有终结记录
        {"file": [R(B)], "ops": [OP("op0000000001", "fold", R(B), undone=True, uq=Q2)],
         "records": [{"queue": Q1, "accepted": True, "result": {"status": "applied"}, "at": 5}], "last_sync": 9},
        # 9 加标签交完（不在队列里）：落定
        {"file": [], "ops": [OP("op0000000001", "add_tag")]},
        # 10 加标签还在队列里：不落定
        {"file": [], "ops": [OP("op0000000001", "add_tag")], "queued": [Q1]},
        # 11 解除配对时交回的：只在本机，规则照样叠加
        {"file": [], "ops": [OP("op0000000001", "fold", R(B))], "records": [{"queue": Q1, "local": True, "failed": "解除了配对", "at": 5}]},
        # 12 没配对（没排进队列）的 fold：一直叠加
        {"file": [], "ops": [OP("op0000000001", "fold", R(B), q=None)]},
    ],
    "undone": [
        OP("op0000000001", "fold", R(B)),
        OP("op0000000002", "fold", R(B), noop=True, settled=True),
        OP("op0000000003", "fold", R(B), localOnly=True),
        OP("op0000000004", "add_tag", localOnly=True, settled=True),
        OP("op0000000005", "delete_rule", R(A), settled=True),
    ],
    "pending_fold": [
        {"rule": B, "ops": [OP("op0000000001", "fold", R(B))]},
        {"rule": B, "ops": [OP("op0000000001", "fold", R(B), settled=True)]},
        {"rule": B, "ops": [OP("op0000000001", "fold", R(B), noop=True, settled=True)]},
        {"rule": A, "ops": [OP("op0000000001", "fold", R(B))]},
    ],
    "pending": [
        {"queue": "", "records": []},
        {"queue": Q1, "queued": [Q1], "records": []},
        {"queue": Q1, "records": [{"queue": Q1, "accepted": True, "result": {"saved": True}, "at": 5}], "last_sync": 4},
        {"queue": Q1, "records": [{"queue": Q1, "accepted": True, "result": {"saved": True}, "at": 5}], "last_sync": 6},
        {"queue": Q1, "records": [{"queue": Q1, "accepted": True, "result": {"saved": False, "reason": "电脑上那份更新"}, "at": 5}]},
        {"queue": Q1, "records": [{"queue": Q1, "failed": "综述的内容不对", "at": 5}]},
        {"queue": Q1, "records": [{"queue": Q1, "local": True, "failed": "解除了配对", "at": 5}]},
        {"queue": Q1, "records": []},
    ],
    "decode": [
        # 旧版文件：没有 undone、settled、noop、localOnly
        json.dumps([{"id": "op0000000001", "action": "fold", "plan": "{}", "said": "s", "at": 1.0, "ruleID": B}]),
        json.dumps([{"id": "op0000000001", "action": "add_tag"}]),
    ],
}


def _python_names():
    """不放开头就是 U+FEFF 的写法：Foundation 的 JSONSerialization 解字符串时会吞掉开头的 U+FEFF（已知限制，见交回说明）。"""
    from core import agent_profile
    raw = ["Spark", "  小  星 ", "一二三四五六七八九十一二", "一二三四五六七八九十一二三", "", "   ", "a\u202eb", "a\u2066b",
           "a\u200bb", "a\u200fb", "No\ufeffva", "a\x07b", "a\nb", "a\u3000\u3000b", "e\u0301" * 6, "e\u0301" * 7, 5, None]
    return raw, [agent_profile.clean_name(r) for r in raw]


def _python_entries():
    """样例库上 core/tag_organize._entries 的结果，加上不是条目的几种（随手记、报告、简报）。"""
    from core import tag_organize
    import tempfile
    d = tempfile.mkdtemp()
    v = os.path.join(d, "v")
    shutil.copytree(os.path.join(ROOT, "apps", "mobile-ios", "dev", "fixture-vault"), v)
    old = os.environ.get("SPARK_VAULT")
    os.environ["SPARK_VAULT"] = v
    try:
        lib = tag_organize._library(v)
    finally:
        if old is None:
            os.environ.pop("SPARK_VAULT", None)
        else:
            os.environ["SPARK_VAULT"] = old
    category = {"clip": "clip", "paper": "paper", "track": "track", "talk": "summit", "episode": "series"}
    cases, want = [], []
    seen = set()
    for e in lib["entries"]:
        paths = e.get("paths") or [e["path"]]
        # 手机书架给的路径顺序跟电脑不一样：反过来交，主文件要靠规则选出来
        cases.append({"category": category[e["type"]], "paths": list(reversed(paths))})
        want.append({"type": e["type"], "main": e["path"]})
        seen.update(paths)
    sp = os.path.join(v, "Spark")
    extra = [("note", False, f"笔记/{n}") for n in os.listdir(os.path.join(sp, "笔记")) if n.endswith(".md")]
    extra += [("track", True, f"信息跟进/简报/{n}") for n in os.listdir(os.path.join(sp, "信息跟进", "简报")) if n.endswith(".md")]
    extra += [("report", False, "../output/" + n) for n in os.listdir(os.path.join(v, "output")) if n.endswith(".md")]
    for cat, brief, p in extra:
        assert p not in seen, p   # 电脑上也不是条目
        cases.append({"category": cat, "brief": brief, "paths": [p]})
        want.append({"type": "", "main": p})
    return cases, want


@pytest.fixture(scope="module")
def out():
    names, _ = _python_names()
    entries, _ = _python_entries()
    probe = build("organize_ops", ["Spark/OrganizeRules.swift", "Spark/OrganizeOps.swift"], MAIN)
    return probe.run(dict(INPUT, names=names, entries=entries))


def test_生效的规则(out):
    assert out["rules"] == [[A, B], [A], [A], [B], [B, A], [A]]


def _op(o, i=0):
    return o["ops"][i]


def test_落定(out):
    s = out["settle"]
    assert _op(s[0])["ruleID"] == C and _op(s[0])["noop"] and _op(s[0])["settled"] and s[0]["rules"] == [C]
    assert _op(s[1])["ruleID"] == B and _op(s[1])["noop"] and _op(s[1])["settled"] and s[1]["rules"] == [C]
    assert _op(s[2])["noop"] and _op(s[2])["settled"] and s[2]["rules"] == [A]
    assert _op(s[3])["settled"] and _op(s[3])["rejected"] == "plan 不对" and s[3]["rules"] == []
    assert not _op(s[4])["settled"] and not s[4]["changed"] and s[4]["rules"] == [B]
    assert _op(s[5])["settled"]
    assert not _op(s[6])["settled"] and s[6]["rules"] == [B]
    assert _op(s[7])["settled"] and s[7]["rules"] == []
    assert not _op(s[8])["settled"] and s[8]["rules"] == []   # 撤销那件还没有终结记录：照样叠加（拿掉 B）
    assert _op(s[9])["settled"]
    assert not _op(s[10])["settled"]
    assert _op(s[11])["localOnly"] and not _op(s[11])["settled"] and s[11]["rules"] == [B]
    assert not _op(s[12])["settled"] and s[12]["rules"] == [B] and not s[12]["changed"]


def test_撤销以后的样子(out):
    u = out["undone"]
    assert all(o["undone"] for o in u)
    assert not u[0]["settled"]                 # 普通的：叠加出撤销后的状态
    assert u[1]["settled"]                     # noop 的：本机不叠加
    assert not u[2]["settled"]                 # 只在本机的 fold：叠加（拿掉这条）
    assert u[3]["settled"]                     # 只在本机的加标签：没什么要叠加的
    assert not u[4]["settled"]                 # 落定了的删除，撤销后放回


def test_删本机刚折的那条改成撤销(out):
    assert out["pending_fold"] == ["op0000000001", None, None, None]


def test_待交副本什么时候删(out):
    assert out["pending"] == ["keep", "keep", "keep", "done", "rejected:电脑上那份更新", "rejected:综述的内容不对", "keep", "keep"]


def test_旧文件缺字段也能解(out):
    a, b = out["decode"]
    assert a and a[0]["undone"] is False and a[0]["settled"] is False and a[0]["noop"] is False and a[0]["ruleID"] == B
    assert b and b[0]["plan"] == "{}" and b[0]["said"] == "" and b[0]["at"] == 0


def test_名字清洗跟电脑一样(out):
    _, want = _python_names()
    assert out["names"] == want


def test_条目类型和主文件跟电脑一样(out):
    _, want = _python_entries()
    assert out["entries"] == want


def test_撤销在正在交的时候也排撤销任务_发请求前再看一眼文件():
    """撤销：withdraw 拿没拿掉都排 organize_undo；deliverOnce 在 Flight 里、发请求前查文件还在不在。"""
    from swift_probe import swift_src
    store = swift_src("Spark/OrganizeStore.swift")
    body = store[store.index("    func undo(_ opID: String) async {"):store.index("    // MARK: 改名")]
    assert "_ = await ServerTasks.withdraw(q)" in body and '"type": "organize_undo"' in body
    assert body.index("withdraw(q)") < body.index('"organize_undo"')
    assert "path: OrganizeOps.queuePath" in body
    tasks = swift_src("Shared/ServerTasks.swift")
    once = tasks[tasks.index("private static func deliverOnce("):tasks.index("/// 这次进程里每件最近一次交的结果")]
    assert once.index("fileExists(atPath: ServerQueue.fileURL(item.id, in: dir).path)") < once.index("transport.send(")
    assert "await Flight.shared.run(item.id) { await deliverOnce(item) }" in tasks


def test_整理指令撤销综述同一个队列路径_改名固定路径():
    from swift_probe import swift_src
    store = swift_src("Spark/OrganizeStore.swift")
    ops = swift_src("Spark/OrganizeOps.swift")
    assert 'static let queuePath = "organize"' in ops and 'static let namePath = "agent/name"' in ops
    assert store.count("path: OrganizeOps.queuePath") == 4      # 指令、撤销、综述、助手新操作（agent_op，executeAgentOp）
    assert "path: OrganizeOps.namePath" in store
    assert 'path: "organize/' not in store


def test_加标签去标签只交真要改的那几篇():
    from swift_probe import swift_src
    from core import tag_organize
    store = swift_src("Spark/OrganizeStore.swift")
    assert f"static let pathsMax = {tag_organize.PATHS_MAX}" in store
    assert 'task["paths"] = Array(preview.changePaths.prefix(OrganizePreview.pathsMax))' in store
    # 加标签：去掉已经有这个标签的；去标签：只要有这个标签的
    assert 'action == "add_tag" ? hits.filter { !$0.full.tags.contains(want) }.map(\\.rel)' in store
    assert ': action == "remove_tag" ? hits.filter { $0.full.tags.contains(want) }.map(\\.rel)' in store


def test_不再写笔记库里的名字和综述文件():
    from swift_probe import swift_src
    for f in ("Spark/OrganizeStore.swift", "Spark/FoldViews.swift"):
        src = swift_src(f)
        assert "writeVaultFile" not in src and ".write(to: Self.url(" not in src and "ServerSync.send(" not in src
