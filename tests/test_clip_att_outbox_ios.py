"""手机把剪藏图片交给电脑的发件箱（apps/mobile-ios/Spark/ClipAttOutbox.swift）：纯规则，swiftc 单独编出来测。
哪些图要交、100 份 / 50MB 的截断、回执只删点了名的副本、removed 里的不交。"""

import json
import os

from swift_probe import build, needs_swiftc

MB = 1024 * 1024
A = "Spark/剪藏/attachments/"
N = [f"{i:016x}.png" for i in range(1, 8)]

MAIN = r'''
import Foundation
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [Any] = []
for c in input["cases"] as! [[String: Any]] {
    let kind = c["kind"] as! String
    if kind == "referenced" {
        out.append(ClipAttOutbox.referenced(c["refs"] as! [String: [String]]))
    } else if kind == "manifest" {
        let d = (c["json"] as! String).data(using: .utf8)
        if let m = ClipAttOutbox.parseManifest(d) { out.append(["files": m.files.sorted(), "removed": m.removed]) } else { out.append("nil") }
    } else if kind == "merge" {
        out.append(ClipAttOutbox.mergeRejected(stored: Set(c["stored"] as! [String]), receipt: c["receipt"] as? [String: Any]).sorted())
    } else if kind == "receipted" {
        out.append(ClipAttOutbox.receipted(c["receipt"] as? [String: Any]).sorted())
    } else {
        func ints(_ k: String) -> [String: Int] { (c[k] as? [String: Int]) ?? [:] }
        func set(_ k: String) -> Set<String> { Set((c[k] as? [String]) ?? []) }
        let p = ClipAttOutbox.plan(referenced: (c["referenced"] as? [String]) ?? [], onPhone: ints("onPhone"), macFiles: set("mac"),
            removed: set("removed"), receipted: set("receipted"), rejected: set("rejected"), inOutbox: ints("inOutbox"),
            maxFiles: (c["maxFiles"] as? Int) ?? ClipAttOutbox.maxFiles, maxBytes: (c["maxBytes"] as? Int) ?? ClipAttOutbox.maxBytes)
        out.append(["copy": p.copy, "drop": p.drop])
    }
}
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
'''


def run(cases):
    probe = build("clip_att_outbox", ["Spark/PathRules.swift", "Spark/ArticleImages.swift", "Spark/ClipAttOutbox.swift"], MAIN)
    return probe.run({"cases": cases})


def plan(**kw):
    return {"kind": "plan", **kw}


@needs_swiftc
def test_引用了的才交_没人引用的不交():
    refs = {
        "Spark/剪藏/甲.md": [f"attachments/{N[0]}", f"attachments/{N[1]}", "attachments/bad.png"],
        "Spark/剪藏/乙.md": [f"attachments/{N[0]}"],
        "Spark/论文/丙.md": [f"attachments/{N[2]}"],     # 论文不交
        "Spark/剪藏/子/丁.md": [f"attachments/{N[3]}"],   # 不是剪藏文档
    }
    [ref] = run([{"kind": "referenced", "refs": refs}])
    assert ref == [A + N[0], A + N[1]]
    on = {A + n: 10 for n in N}   # 手机上还有 N[4]，没人引用
    [p] = run([plan(referenced=ref, onPhone=on)])
    assert p == {"copy": [A + N[0], A + N[1]], "drop": []}


@needs_swiftc
def test_电脑清单里有的_removed里的_回执点名的不交():
    ref = [A + n for n in N[:4]]
    on = {r: 10 for r in ref}
    [p] = run([plan(referenced=ref, onPhone=on, mac=[A + N[0]], removed=[A + N[1]], receipted=[A + N[2]])])
    assert p == {"copy": [A + N[3]], "drop": []}


@needs_swiftc
def test_手机上没有的和零字节的不交():
    ref = [A + N[0], A + N[1]]
    [p] = run([plan(referenced=ref, onPhone={A + N[1]: 0})])
    assert p == {"copy": [], "drop": []}


@needs_swiftc
def test_一次最多100份():
    ref = [A + f"{i:016x}.png" for i in range(150)]
    on = {r: 1 for r in ref}
    [p, q, r] = run([plan(referenced=ref, onPhone=on),
                     plan(referenced=ref, onPhone=on, inOutbox={r: 1 for r in ref[:100]}),
                     plan(referenced=ref, onPhone=on, inOutbox={r: 1 for r in ref[:60]})])
    assert p["copy"] == sorted(ref)[:100]
    assert q == {"copy": [], "drop": []}   # 发件箱里已有 100 份，占满了名额，不再补
    assert r["copy"] == ref[60:100]


@needs_swiftc
def test_一次最多50MB_单张超过20MB的不拷():
    ref = [A + n for n in N[:5]]
    on = {ref[0]: 20 * MB, ref[1]: 20 * MB, ref[2]: 20 * MB, ref[3]: 21 * MB, ref[4]: 5 * MB}
    [p, q] = run([plan(referenced=ref, onPhone=on),
                  plan(referenced=ref[:4], onPhone={ref[0]: 20 * MB, ref[1]: 20 * MB, ref[2]: 10 * MB, ref[3]: 1})])
    assert p["copy"] == [ref[0], ref[1]]   # 第三份 20MB 放不下就停（顺序固定）；21MB 的单张永远跳过
    assert q["copy"] == ref[:3]   # 20+20+10 恰好 50MB，再来 1 字节就满了
    [r] = run([plan(referenced=ref[3:4], onPhone={ref[3]: 21 * MB})])
    assert r["copy"] == []


@needs_swiftc
def test_电脑拒收过的不再交_回执没了也一样():
    ref = [A + n for n in N[:2]]
    on = {r: 10 for r in ref}
    m1, m2, p = run([
        {"kind": "merge", "stored": [], "receipt": {ref[0]: {"state": "rejected"}, ref[1]: {"state": "done"}}},
        {"kind": "merge", "stored": [ref[0]], "receipt": None},   # 之后回执换了、没有它：记着的不丢
        plan(referenced=ref, onPhone=on, inOutbox={ref[0]: 10}, rejected=[ref[0]]),
    ])
    assert m1 == [ref[0]] and m2 == [ref[0]]
    assert p == {"copy": [ref[1]], "drop": [ref[0]]}


@needs_swiftc
def test_发件箱里不再要交的去掉_还要交的留着():
    ref = [A + N[0], A + N[1]]
    on = {r: 10 for r in ref} | {A + N[2]: 10}
    box = {A + N[0]: 10, A + N[1]: 10, A + N[2]: 10, A + N[3]: 10}
    [p, q] = run([plan(referenced=ref, onPhone=on, inOutbox=box), plan(referenced=ref, onPhone=on, inOutbox=box, mac=[A + N[1]])])
    assert p == {"copy": [], "drop": [A + N[2], A + N[3]]}   # 没人引用的、手机上没了的去掉
    assert A + N[1] in q["drop"] and A + N[0] not in q["drop"]


@needs_swiftc
def test_回执只删点了名的_没点名的留着():
    ref = [A + n for n in N[:3]]
    on = {r: 10 for r in ref}
    [p, r, s] = run([
        plan(referenced=ref, onPhone=on, inOutbox=on, receipted=[A + N[0]]),
        {"kind": "receipted", "receipt": {A + N[0]: {"state": "done"}, A + N[1]: {"state": "failed", "text": "没拉成"},
                                           A + N[2]: {"state": "rejected"}, "x": "bad"}},
        {"kind": "receipted"},
    ])
    assert p == {"copy": [], "drop": [A + N[0]]}
    assert r == [A + N[0], A + N[2]]   # failed 留着，下次再来
    assert s == []


@needs_swiftc
def test_电脑清单的读法_removed没有就是空():
    new = json.dumps({"files": {A + N[0]: ["sha", 1]}, "removed": {A + N[1]: "sha2"}})
    old = json.dumps({"files": {A + N[0]: ["sha", 1]}})
    a, b, c = run([{"kind": "manifest", "json": new}, {"kind": "manifest", "json": old}, {"kind": "manifest", "json": "垃圾"}])
    assert a == {"files": [A + N[0]], "removed": {A + N[1]: "sha2"}}
    assert b == {"files": [A + N[0]], "removed": {}}
    assert c == "nil"


def test_手机只在发件箱目录里删文件():
    path = os.path.join(os.path.dirname(__file__), "..", "apps", "mobile-ios", "Spark", "Vault.swift")
    src = open(path, encoding="utf-8").read()
    body = src[src.index("nonisolated private static func reconcileClipAtt"):]
    body = body[:body.index("\n    }\n")]
    for line in body.splitlines():
        if "removeItem" in line:
            assert "dir" in line or "tmp" in line or "(at: u)" in line, line
