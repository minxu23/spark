"""数据线清单的 removed（电脑最近 60 天删掉、改名的旧路径）手机端怎么处理（apps/mobile-ios/Spark/CableRemoved.swift、Vault.swift）。

swiftc 编 CableRemoved.swift，加上从 Vault.swift 摘出来的 newCableManifest：
- 手机上有、blob sha 跟 removed 一样 → 移进废纸篓，原因「电脑上已删除或改名」；
- 手机改过（sha 不一样）→ 移进废纸篓，原因「别的设备上删掉的」；
- 路径又在 files 里、手机上有没交的改动（unsent、待确认记录、发件箱）→ 不动；
- 文件不在手机上、清单里没有 removed（旧版电脑）、removed 写坏 → 什么都不做。
静态检查：Vault 用现成的 ServerSyncCore.blobSHA 算指纹、只移进废纸篓不彻底删。
"""

import base64
import hashlib
import json
import os
import re

from swift_probe import build, decl, needs_swiftc, swift_src

SAME = "电脑上已删除或改名"
MODIFIED = "别的设备上删掉的"


def blob(text: str) -> str:
    data = text.encode("utf-8")
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


MAIN = r'''
import Foundation
enum V {
''' + "@@FN@@" + r'''
}
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [[String: Any]] = []
for c in input["cases"] as! [[String: Any]] {
    let manifest = (c["manifest"] as! String).data(using: .utf8)
    guard let m = V.newCableManifest(manifest, lastCable: nil) else { out.append(["nil": true]); continue }
    let disk = c["disk"] as! [String: String]
    let busy = Set(c["busy"] as! [String])
    let d = CableRemoved.decide(removed: m.removed, files: Set(m.files.keys), disk: disk, busy: busy)
    out.append(["removed": m.removed, "trash": d.trash])
}
print(String(data: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), encoding: .utf8)!)
'''

OLD = "Spark/笔记/旧名字.md"
NEW = "Spark/笔记/新名字.md"
TEXT = "旧内容\n"


def manifest(files=None, removed="absent"):
    m = {"generated_at": "G", "files": files if files is not None else {NEW: [blob("新"), 3]}}
    if removed != "absent":
        m["removed"] = removed
    return json.dumps(m, ensure_ascii=False)


def run(cases):
    src = swift_src("Spark/Vault.swift")
    fn = decl(src, "nonisolated static func newCableManifest(")
    main = MAIN.replace("@@FN@@", fn)
    # build 只收 apps/mobile-ios 下的源文件；main 里带了摘出来的函数，名字按内容哈希区分
    return build("cable_removed", ["Spark/CableRemoved.swift", "Spark/VaultMoves.swift", "Spark/PendingEdits.swift", "Spark/PhoneTrash.swift"], main).run({"cases": cases})


def case(manifest_text, disk=None, busy=()):
    return {"manifest": manifest_text, "disk": disk or {}, "busy": list(busy)}


@needs_swiftc
def test_decisions():
    out = run([
        # 0 旧路径从没进过 local，手机上这份跟电脑删掉的那版一样
        case(manifest(removed={OLD: blob(TEXT)}), {OLD: blob(TEXT)}),
        # 1 手机改过
        case(manifest(removed={OLD: blob(TEXT)}), {OLD: blob(TEXT + "手机加的\n")}),
        # 2 路径又回到 files
        case(manifest(files={OLD: [blob(TEXT), 3]}, removed={OLD: blob(TEXT)}), {OLD: blob(TEXT)}),
        # 3 手机上有没交的改动（unsentPaths / 待确认记录 / 发件箱都并进 busy）
        case(manifest(removed={OLD: blob(TEXT)}), {OLD: blob(TEXT)}, busy=[OLD]),
        # 4 文件不在手机上
        case(manifest(removed={OLD: blob(TEXT)}), {}),
        # 5 旧版电脑：没有 removed
        case(manifest(), {OLD: blob(TEXT)}),
        # 6 removed 写坏：不是字典 / 值不是字符串
        case(manifest(removed=["x"]), {OLD: blob(TEXT)}),
        case(manifest(removed={OLD: 5}), {OLD: blob(TEXT)}),
        # 8 一批里各走各的
        case(manifest(removed={OLD: blob(TEXT), "Spark/笔记/b.md": "dead", "Spark/笔记/c.md": "beef"}),
             {OLD: blob(TEXT), "Spark/笔记/b.md": blob("b"), "Spark/笔记/c.md": "beef"}, busy=["Spark/笔记/c.md"]),
    ])
    assert out[0]["trash"] == {OLD: SAME}
    assert out[1]["trash"] == {OLD: MODIFIED}
    assert out[2]["trash"] == {}
    assert out[3]["trash"] == {}
    assert out[4]["trash"] == {}
    assert out[5]["removed"] == {} and out[5]["trash"] == {}
    assert out[6]["removed"] == {} and out[6]["trash"] == {}
    assert out[7]["removed"] == {} and out[7]["trash"] == {}
    assert out[8]["trash"] == {OLD: SAME, "Spark/笔记/b.md": MODIFIED}


GATE_MAIN = r'''
import Foundation
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
let atOnce = input["atOnce"] as! Int
var held = Set<String>()
var out: [[String: Any]] = []
// 每一步是一次同步：[这次要移的路径, 手机上的文件数]。跟 Vault 一样把返回的 held 记下来
for step in input["steps"] as! [[Any]] {
    let batch = Set(step[0] as! [String])
    let g = CableRemoved.gate(batch: batch, localCount: step[1] as! Int, held: held, atOnce: atOnce)
    held = g.held
    out.append(["hold": g.hold, "held": Array(g.held).sorted()])
}
print(String(data: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), encoding: .utf8)!)
'''


def gate(steps, at_once=200):
    return build("cable_removed_gate", ["Spark/CableRemoved.swift", "Spark/VaultMoves.swift", "Spark/PendingEdits.swift", "Spark/PhoneTrash.swift"], GATE_MAIN).run(
        {"atOnce": at_once, "steps": steps})


def names(n, prefix="Spark/笔记/f"):
    return [f"{prefix}{i}.md" for i in range(n)]


@needs_swiftc
def test_bulk_guard_same_batch_twice():
    big = names(250)   # 超过 200 个
    out = gate([[big, 1000], [big, 1000], [big, 1000]])
    assert out[0]["hold"] is True            # 第一次：不动，记下这一批
    assert out[1]["hold"] is False           # 第二次同一批：动
    assert out[2]["hold"] is True            # 动完记录清了；再来同样的一批又得等一次


@needs_swiftc
def test_bulk_guard_different_batch_second_time():
    out = gate([[names(250), 1000], [names(250, "Spark/笔记/g"), 1000]])
    assert out[0]["hold"] is True and out[1]["hold"] is True   # 换了一批：还是不动


@needs_swiftc
def test_bulk_guard_fifth_and_small_batches():
    out = gate([[names(30), 100], [names(30), 100], [names(30), 200], [[], 200]])
    assert out[0]["hold"] is True    # 30 个，手机上 100 个：超过五分之一
    assert out[1]["hold"] is False
    assert out[2]["hold"] is False   # 30 个，200 个：刚好五分之一，不算超过
    assert out[3] == {"hold": False, "held": []}   # 没有要移的：什么都不动、清记录



RUN_MAIN = r'''
import Foundation
import CryptoKit
final class FakeIO: CableRemovedIO {
    var vault: [String: Data] = [:]
    var store: [String: Data] = [:]      // 废纸篓文件夹：<id>/<名字> → 内容
    var failWrite = false
    var written: [PhoneTrash.Item] = []
    func read(_ path: String) -> Data? { vault[path] }
    func stash(_ path: String, id: String) -> String? {
        guard let d = vault[path] else { return nil }
        let rel = "\(id)/\((path as NSString).lastPathComponent)"
        store[rel] = d; vault[path] = nil
        return rel
    }
    func unstash(_ path: String, file: String) { vault[path] = store[file]; store[file] = nil }
    func remove(_ path: String) { vault[path] = nil }
    func writeTrash(_ items: [PhoneTrash.Item]) throws {
        if failWrite { throw NSError(domain: "x", code: 1) }
        written = items
    }
}
func blob(_ data: Data) -> String {
    Insecure.SHA1.hash(data: Data("blob \(data.count)\0".utf8) + data).map { String(format: "%02x", $0) }.joined()
}
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
let io = FakeIO()
var trash: [PhoneTrash.Item] = []
var held = Set<String>()
var local = Set(input["local"] as! [String])
var out: [[String: Any]] = []
var n = 0
for step in input["steps"] as! [[String: Any]] {
    for (p, b64) in step["disk"] as! [String: String] { io.vault[p] = Data(base64Encoded: b64)! }
    io.failWrite = step["failWrite"] as? Bool ?? false
    let r = CableRemoved.run(removed: step["removed"] as! [String: String], files: Set(step["files"] as! [String]),
                             busy: Set(step["busy"] as? [String] ?? []), localPaths: local, trash: trash, held: held,
                             atOnce: input["atOnce"] as! Int, io: io, blobSHA: blob,
                             stamp: { (1000, false) }, newID: { n += 1; return "id\(n)" }, kindLabel: { _ in "笔记" })
    trash = r.trash; held = r.held
    for p in r.settled { local.remove(p) }
    out.append(["trash": trash.map { ["path": $0.path, "reason": $0.reason ?? "", "file": $0.file ?? "", "kind": $0.kind, "content": $0.content] },
                "held": Array(held).sorted(), "settled": r.settled.sorted(), "kept": Array(r.kept).sorted(),
                "vault": io.vault.keys.sorted(), "store": io.store.keys.sorted()])
}
print(String(data: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), encoding: .utf8)!)
'''


def b64(data) -> str:
    return base64.b64encode(data if isinstance(data, bytes) else data.encode("utf-8")).decode()


def run_steps(steps, local=None, at_once=200):
    local = [f"Spark/笔记/l{i}.md" for i in range(1000)] if local is None else local   # 手机上本来就有的文件（五分之一的分母）
    return build("cable_removed_run", ["Spark/CableRemoved.swift", "Spark/VaultMoves.swift", "Spark/PendingEdits.swift",
                                       "Spark/PhoneTrash.swift"], RUN_MAIN).run(
        {"steps": steps, "local": list(local), "atOnce": at_once})


PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256))
IMG = "Spark/剪藏/attachments/0123456789abcdef.png"


@needs_swiftc
def test_run_text_non_utf8_and_image():
    BAD = b"\xff\xfe\x00bad"
    out = run_steps([{
        "removed": {OLD: blob(TEXT), "Spark/笔记/坏.md": blob("x"), IMG: hashlib.sha1(b"blob %d\0" % len(PNG) + PNG).hexdigest(),
                    "Spark/笔记/x.canvas": "dead", "Spark/笔记/a.pdf": "dead"},
        "files": [],
        "disk": {OLD: b64(TEXT), "Spark/笔记/坏.md": b64(BAD), IMG: b64(PNG), "Spark/笔记/x.canvas": b64("{}"), "Spark/笔记/a.pdf": b64("%PDF")},
    }])[0]
    got = {t["path"]: t for t in out["trash"]}
    assert set(got) == {OLD, IMG}                                  # 非 UTF-8 的 .md、.canvas、PDF 不动
    assert got[OLD]["reason"] == SAME and got[OLD]["content"] == TEXT and got[OLD]["file"] == ""
    assert got[IMG]["reason"] == SAME and got[IMG]["content"] == "" and got[IMG]["kind"] == "图片"
    assert got[IMG]["file"].endswith("/0123456789abcdef.png") and got[IMG]["file"] in out["store"]
    assert OLD not in out["vault"] and IMG not in out["vault"]     # 文字：条目里有内容；图片：文件在废纸篓文件夹里
    assert {"Spark/笔记/坏.md", "Spark/笔记/x.canvas", "Spark/笔记/a.pdf"} <= set(out["vault"])


@needs_swiftc
def test_run_write_failure_puts_file_back():
    out = run_steps([{"removed": {IMG: "dead"}, "files": [], "disk": {IMG: b64(PNG)}, "failWrite": True},
                     {"removed": {OLD: blob(TEXT)}, "files": [], "disk": {OLD: b64(TEXT)}, "failWrite": True}])
    assert out[0]["vault"] == [IMG] and out[0]["store"] == [] and out[0]["trash"] == [] and out[0]["settled"] == []
    assert OLD in out[1]["vault"] and out[1]["trash"] == []         # 文字：写不进废纸篓就不动


@needs_swiftc
def test_run_repeat_is_idempotent_and_held_cleared():
    step = {"removed": {OLD: blob(TEXT)}, "files": [], "disk": {OLD: b64(TEXT)}}
    out = run_steps([step, {**step, "disk": {}}, step, {"removed": {}, "files": [], "disk": {}}])
    assert len(out[0]["trash"]) == 1 and out[0]["settled"] == [OLD]
    assert len(out[1]["trash"]) == 1 and out[1]["settled"] == []   # 文件已不在：什么都不做
    assert len(out[2]["trash"]) == 1 and OLD not in out[2]["vault"]  # 文件又出现、内容原因都一样：不再加一条，文件照样移走
    out = run_steps([{"removed": {n: "dead" for n in names(250)}, "files": [], "disk": {n: b64("a") for n in names(250)}},
                     {"removed": {}, "files": [], "disk": {}}])
    assert out[0]["held"] != [] and out[0]["trash"] == []           # 大批第一次：不动
    assert out[1]["held"] == []                                     # removed 空了：清记录


@needs_swiftc
def test_run_bulk_guard_end_to_end():
    big = {n: blob("a") for n in names(250)}
    disk = {n: b64("a") for n in big}
    out = run_steps([{"removed": big, "files": [], "disk": disk}, {"removed": big, "files": [], "disk": {}}])
    assert out[0]["trash"] == [] and len(out[0]["kept"]) == 250 and len(out[0]["vault"]) == 250
    assert len(out[1]["trash"]) == 250 and out[1]["vault"] == []   # 同一批第二次：全移走
    other = {n: blob("a") for n in names(250, "Spark/笔记/g")}
    out = run_steps([{"removed": big, "files": [], "disk": disk},
                     {"removed": other, "files": [], "disk": {n: b64("a") for n in other}}])
    assert out[1]["trash"] == []                                    # 换了一批：还是不动


@needs_swiftc
def test_case_only_difference_is_kept():
    # Mac 把 Foo.md 改成 foo.md：removed 里是 Foo.md，files 里是 foo.md（大小写不分的卷上 Foo.md 就是 foo.md）
    out = run_steps([{"removed": {"Spark/笔记/Foo.md": blob(TEXT)}, "files": ["Spark/笔记/foo.md"],
                      "disk": {"Spark/笔记/Foo.md": b64(TEXT)}}])[0]
    assert out["trash"] == [] and out["vault"] == ["Spark/笔记/Foo.md"]
    r = run([case(manifest(files={"Spark/笔记/foo.md": [blob(TEXT), 1]}, removed={"Spark/笔记/Foo.md": blob(TEXT)}),
                  {"Spark/笔记/Foo.md": blob(TEXT)})])
    assert r[0]["trash"] == {}


def test_vault_uses_existing_blob_helper_and_never_deletes_for_good():
    src = swift_src("Spark/Vault.swift")
    fn = decl(src, "private func trashCableRemoved(")
    assert "ServerSyncCore.blobSHA" in fn and "Insecure.SHA1" not in fn
    assert "CableRemoved.run(" in fn and "unsentPaths()" in fn and "outbox-attachments" in fn and "Outbox.items()" in fn
    assert "isSync" not in fn   # 发件箱里的每一件都算，不只是同步类的
    run = decl(swift_src("Spark/CableRemoved.swift"), "static func run(")
    # 文字：先写条目再删；图片：先移进废纸篓文件夹，条目写不成移回去；保险在动手之前
    assert run.index("CableRemoved.gate(") < run.index("io.stash(") if "CableRemoved.gate(" in run else run.index("gate(") < run.index("io.stash(")
    assert run.index("io.writeTrash(next)") < run.index("io.remove(path)")
    assert "io.unstash(" in run
    # trashCableRemoved 在 removeGone 之前，removeGone 不动批量保险先留着的
    imp = decl(src, "func importCable() -> Bool")
    assert imp.index("trashCableRemoved(newTree, removed: removed)") < imp.index("removeGone(newTree")
    assert "keep: keep" in imp
    assert "!keep.contains($0)" in decl(src, "private func removeGone(")
    # 彻底删除、到期清除（都走 erase）也清废纸篓文件夹
    assert "item.file != nil" in decl(src, "private func erase(")
    assert "restoreStoredFile" in decl(src, "func restore(_ item: PhoneTrash.Item)")
    assert re.search(r"var reason: String\?", swift_src("Spark/PhoneTrash.swift"))
    assert re.search(r"var file: String\?", swift_src("Spark/PhoneTrash.swift"))
