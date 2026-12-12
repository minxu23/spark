"""原生端审查修复 批 A、批 B（iOS 部分）。

- DiskTextCache：用 swiftc 单独编出来跑（命中、改动后重读、64 条上限、非 UTF-8 返回 nil）；
- Vault.swift 里的写盘、重置、重交：文本检查（Vault 依赖整个 App，编不成探针）。
不联网，不碰笔记库。
"""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from swift_probe import build, needs_swiftc, swift_src  # noqa: E402

MAIN = r'''
import Foundation

var c = DiskTextCache()
var loads = 0
func stamp(_ n: Int, _ t: Double = 1) -> DiskTextCache.Stamp { .init(modified: Date(timeIntervalSince1970: t), size: n) }
func get(_ p: String, _ s: DiskTextCache.Stamp?, _ v: String?) -> String? { c.text(p, stamp: s) { loads += 1; return v } }
var out: [String: Any] = [:]
_ = get("a", stamp(1), "x"); _ = get("a", stamp(1), "y")
out["hitLoads"] = loads
out["hitText"] = get("a", stamp(1), "y") ?? "nil"
out["sizeChanged"] = get("a", stamp(2), "z") ?? "nil"
out["mtimeChanged"] = get("a", stamp(2, 5), "w") ?? "nil"
c.drop("a")
out["afterDrop"] = get("a", stamp(2, 5), "v") ?? "nil"
loads = 0
_ = get("gone", nil, "q"); _ = get("gone", nil, "q")
out["noStampLoads"] = loads
c.clear(); loads = 0
for i in 0..<70 { _ = get("p\(i)", stamp(i), "t") }
loads = 0
_ = get("p0", stamp(0), "t")      // 最早的被挤掉了：要重读
out["evictedLoads"] = loads
loads = 0
_ = get("p69", stamp(69), "t")    // 最近的还在
out["recentLoads"] = loads
out["utf8"] = DiskTextCache.decode(Data("你好".utf8)) ?? "nil"
out["bad"] = DiskTextCache.decode(Data([0xE4, 0xBD, 0xFF, 0x41])) == nil
out["missing"] = DiskTextCache.decode(nil) == nil
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
'''


@needs_swiftc
def test_读盘缓存和非UTF8():
    o = build("disktext", ["Spark/DiskTextCache.swift"], MAIN).run({})
    assert o["hitLoads"] == 1 and o["hitText"] == "x"
    assert o["sizeChanged"] == "z" and o["mtimeChanged"] == "w"
    assert o["afterDrop"] == "v"
    assert o["noStampLoads"] == 2
    assert o["evictedLoads"] == 1 and o["recentLoads"] == 0
    assert o["utf8"] == "你好" and o["bad"] and o["missing"]


def _vault():
    return swift_src("Spark/Vault.swift")


def test_A2_pending写盘失败记错():
    s = _vault()
    i = s.index("private(set) var pending: [String: PendingEdits.Record]")
    blk = s[i:i + 700]
    assert "do {" in blk and "lastError" in blk and "try? data.write" not in blk


def test_A3_补回PDF不在主线程等():
    s = _vault()
    i = s.index("private func restorePDFFromOutbox")
    blk = s[i:i + 1200]
    assert "pdfOutboxQueue.async" in blk and "pdfOutboxQueue.sync" not in s


def test_A4_GitHub路径写失败不记已下载():
    s = _vault()
    i = s.index("func fileURL(forDownloading")
    blk = s[i:i + 1200]
    assert "try? write(data, to: path)" not in blk
    assert re.search(r"do \{ try write\(data, to: path\) \} catch \{.*?return nil", blk, re.S)
    assert blk.index("return nil   // 没写成") < blk.index("local[path] = item.sha")


def test_A5_shas重复路径不崩():
    # 交给电脑的 shas 表没有了（本地执行）；勾选的路径 → sha 表在卡片里建，重复路径同样不能崩
    s = swift_src("Spark/AgentLocalOpCard.swift")
    assert "uniqueKeysWithValues" not in s
    assert "uniquingKeysWith" in s[s.index("let expect = Dictionary("):][:200]


def test_B1_断开连接重置同步状态():
    s = _vault()
    blk = s[s.index("    func wipe() {"):][:900]
    for k in ("lastCable = nil", "cableStamp = []", "diskTextCache.clear()"):
        assert k in blk
    # 废纸篓、待确认修改、发件箱仍不动
    assert "trash" not in blk and "pending = " not in blk and "Outbox" not in blk


def test_B2_diskText走缓存_写入时失效():
    s = _vault()
    assert "diskTextCache.text(" in s[s.index("func diskText("):][:600]
    assert "diskTextCache.drop(path)" in s[s.index("private func write(_ data"):][:300]
    assert "static let limit = 64" in swift_src("Spark/DiskTextCache.swift")


def test_B3_purge_images交不出去记进待重交():
    s = _vault()
    assert "_ = try? await submitTask((title: \"彻底删除" not in s
    blk = s[s.index("private func submitPurge"):][:700]
    assert "catch" in blk and "purgeResubmit.append" in blk
    assert "retryPurgeResubmit()" in s[s.index("func purgeTrash()"):][:900]
