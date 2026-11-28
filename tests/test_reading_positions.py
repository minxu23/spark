"""手机上的阅读位置记账规则（apps/mobile-ios/Spark/ReadingPositions.swift）：用 swiftc 单独编出来核对。
只测记账（键、取值范围、挤出旧的）；界面和写盘不在这里。"""

import json
import os
import shutil
import subprocess

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
SWIFT = os.path.join(ROOT, "apps", "mobile-ios", "Spark", "ReadingPositions.swift")
STORE = os.path.join(ROOT, "apps", "mobile-ios", "Spark", "ReadingPositionStore.swift")

HARNESS = r'''
import Foundation

var r = ReadingPositions()
var out: [String: Any] = [:]

// 记下、读出、分页签
r.set(path: "a.md", tab: "doc", value: 12)
r.set(path: "a.md", tab: "pdf", value: 3)
out["basic"] = [r.position(path: "a.md", tab: "doc") ?? -1, r.position(path: "a.md", tab: "pdf") ?? -1, r.position(path: "b.md", tab: "doc") ?? -1]

// 0、nil 去掉这一页签；doc 没有页签了就整条去掉；没有的路径写 0 不会新增
r.set(path: "a.md", tab: "doc", value: 0)
out["zero"] = [r.position(path: "a.md", tab: "doc") ?? -1, r.position(path: "a.md", tab: "pdf") ?? -1]
r.set(path: "a.md", tab: "pdf", value: nil)
r.set(path: "ghost.md", tab: "doc", value: 0)
out["empty"] = r.docs.count

// clamp：超出长度、0、负数、nil 都当没有
out["clamp"] = [ReadingPositions.clamp(5, count: 10) ?? -1, ReadingPositions.clamp(10, count: 10) ?? -1,
                ReadingPositions.clamp(99, count: 10) ?? -1, ReadingPositions.clamp(0, count: 10) ?? -1,
                ReadingPositions.clamp(-3, count: 10) ?? -1, ReadingPositions.clamp(nil, count: 10) ?? -1,
                ReadingPositions.clamp(1, count: 0) ?? -1]

// 上限 300，按写入顺序挤出；再写一篇已有的，它挪到最后（不看时钟）
var big = ReadingPositions()
for i in 0..<305 { big.set(path: "d\(i).md", tab: "doc", value: i + 1) }
out["capCount"] = big.docs.count
out["capGone"] = [big.position(path: "d0.md", tab: "doc") ?? -1, big.position(path: "d4.md", tab: "doc") ?? -1, big.position(path: "d5.md", tab: "doc") ?? -1]
big.set(path: "d5.md", tab: "doc", value: 777)   // d5 本来最旧，现在是最新
big.set(path: "new.md", tab: "doc", value: 1)      // 挤出的是 d6，不是 d5
out["capTouched"] = [big.position(path: "d5.md", tab: "doc") ?? -1, big.position(path: "d6.md", tab: "doc") ?? -1, big.position(path: "new.md", tab: "doc") ?? -1]

// 写成 JSON 再读回来一样；坏数据当没有
let data = big.encoded()!
out["roundtrip"] = ReadingPositions.decoded(data) == big
out["garbage"] = ReadingPositions.decoded(Data("not json".utf8)).docs.count
out["emptyData"] = ReadingPositions.decoded(Data()).docs.count

let json = try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys])
print(String(data: json, encoding: .utf8)!)
'''


@pytest.mark.skipif(not shutil.which("swiftc"), reason="没有 swiftc")
def test_swift_reading_positions_rules(tmp_path):
    main = tmp_path / "main.swift"
    main.write_text(HARNESS, encoding="utf-8")
    exe = tmp_path / "pos"
    r = subprocess.run(["swiftc", "-O", "-o", str(exe), SWIFT, str(main)], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    got = json.loads(subprocess.run([str(exe)], capture_output=True, text=True, timeout=60).stdout)
    assert got["basic"] == [12, 3, -1]
    assert got["zero"] == [-1, 3], "写 0 只去掉这一页签"
    assert got["empty"] == 0, "页签都没了整条去掉；没有的路径写 0 不新增"
    assert got["clamp"] == [5, -1, -1, -1, -1, -1, -1]
    assert got["capCount"] == 300
    assert got["capGone"] == [-1, -1, 6], "最早写的 5 篇（d0 到 d4）被挤出"
    assert got["capTouched"] == [777, -1, 1], "再写一篇已有的它挪到最后，下次挤出的是 d6"
    assert got["roundtrip"] is True and got["garbage"] == 0 and got["emptyData"] == 0


def test_store_stays_local_and_goes_through_fixture():
    src = open(STORE, encoding="utf-8").read()
    assert "Fixture.support(URL.applicationSupportDirectory)" in src
    assert "UserDefaults" not in src and "Obsidian" not in src and "vault" not in src.lower()
