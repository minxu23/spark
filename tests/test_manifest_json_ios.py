"""处理记录字段「有没有值」（apps/mobile-ios/Spark/Library.swift 的 ManifestJSON）：
source_type 为 JSON null 时要当作没有，时长不超过简讯上限的系列单集才算简讯。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from swift_probe import build, decl, needs_swiftc, swift_src  # noqa: E402
import pytest  # noqa: E402

pytestmark = [needs_swiftc]

MAIN = r'''
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [[String: Any]]
let out = input.map { e -> Bool in
    let dur = e["duration"] as? Int ?? 0
    return e["short"] as? Bool == true
        || (!ManifestJSON.present(e["source_type"]) && dur > 0 && dur <= 180)
}
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
'''


def test_source_type_为_null_也算简讯():
    src = "import Foundation\n" + decl(swift_src("Spark/Library.swift"), "enum ManifestJSON") + "\n" + MAIN
    probe = build("manifest_json", [], src)
    cases = [
        {"duration": 55, "source_type": None},      # 实际清单：null
        {"duration": 55},                            # 没这个键
        {"duration": 55, "source_type": ""},         # 空串
        {"duration": 55, "source_type": "youtube"},  # 有来源：不算
        {"duration": 600, "source_type": None},      # 太长：不算
        {"duration": 0, "source_type": None},        # 没时长：不算
        {"duration": 600, "short": True},            # 明写 short
    ]
    assert probe.run(cases) == [True, True, True, False, False, False, True]
