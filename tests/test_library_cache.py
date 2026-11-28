"""手机建书架的缓存（apps/mobile-ios/Spark/LibraryCache.swift）：版本戳没变不再算，变了重算，
不在文件树里的路径被清掉，clear 清空。LibraryCache 只依赖 Foundation，用 swiftc 单独编出来跑。
Library.build 本身依赖 UIKit，编不出来单测；带缓存和不带缓存的结果是否一样，靠 Vault.rebuildLibrary 里的
DEBUG 自查（defaults 开关 debug.verifyLibraryCache）在真机/模拟器上核对，这里没覆盖。"""

import os
import shutil
import subprocess

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
SRC = os.path.join(ROOT, "apps", "mobile-ios", "Spark", "LibraryCache.swift")

MAIN = r'''
import Foundation
var fails: [String] = []
func check(_ ok: Bool, _ what: String) { if !ok { fails.append(what) } }

let c = LibraryCache()
var calls = 0
func fm(_ p: String, _ s: String, _ v: [String: String]) -> [String: String] {
    c.frontmatter(p, stamp: s) { calls += 1; return v }
}
check(fm("a.md", "1", ["t": "x"]) == ["t": "x"], "first compute")
check(fm("a.md", "1", ["t": "y"]) == ["t": "x"], "same stamp returns cached")
check(calls == 1, "same stamp does not recompute")
check(fm("a.md", "2", ["t": "y"]) == ["t": "y"], "new stamp recomputes")
check(calls == 2, "recompute count")
// 读不到（none）和读到不同戳
check(fm("b.md", "none", [:]) == [:], "missing file gives empty")
check(fm("b.md", "f:1", ["t": "z"]) == ["t": "z"], "file appeared invalidates")

var h = 0
check(c.reportHeading("r.md", stamp: "1") { h += 1; return "H" } == "H", "heading")
check(c.reportHeading("r.md", stamp: "1") { h += 1; return "Q" } == "H" && h == 1, "heading cached")
var g = 0
check(c.generatedTime("d.md", stamp: "1") { g += 1; return "2116" } == "2116", "time")
check(c.generatedTime("d.md", stamp: "1") { g += 1; return "0000" } == "2116" && g == 1, "time cached")
var m = 0
check(c.manifest("s/.manifest.json", stamp: "1") { m += 1; return ["k": 1] }["k"] as? Int == 1, "manifest")
check(c.manifest("s/.manifest.json", stamp: "1") { m += 1; return [:] }["k"] as? Int == 1 && m == 1, "manifest cached")
check(c.manifest("s/.manifest.json", stamp: "2") { m += 1; return ["k": 2] }["k"] as? Int == 2 && m == 2, "manifest new stamp")

check(c.count == 5, "count \(c.count)")
c.prune(keeping: ["a.md", "r.md"])
check(c.count == 2, "prune keeps only listed paths, count \(c.count)")
let before = calls
_ = fm("b.md", "f:1", ["t": "z"])
check(calls == before + 1, "pruned path recomputes")
c.clear()
check(c.count == 0, "clear")
print(fails.isEmpty ? "OK" : fails.joined(separator: "\n"))
'''


def test_library_cache(tmp_path):
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    main = tmp_path / "main.swift"
    main.write_text(MAIN, encoding="utf-8")
    exe = tmp_path / "probe"
    r = subprocess.run(["swiftc", "-o", str(exe), SRC, str(main)], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "OK", run.stdout
