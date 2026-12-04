"""卡片上的人话条件：Python（core/tag_organize.plain_where）和手机 Swift（OrganizeRules.plainWhere）跑同一份用例。

用例表 tests/fixtures/organize_plain_cases.json：条件（规范化过的 where）+ 命中篇数 → 一句话。
- Python 测试：现跑一遍，跟表里的期望一样；
- Swift 测试：OrganizeRules.swift 里有 plainWhere 时，swiftc 把它和探针编在一起跑同一批；还没有时跳过（手机端由 spark-app 跟上）。
重新生成期望（只改 expect）：SPARK_REGEN_PLAIN_CASES=1 python3 -m pytest tests/test_organize_plain.py -k python
"""

import json
import os
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import tag_organize  # noqa: E402

FIXTURE = os.path.join(ROOT, "tests", "fixtures", "organize_plain_cases.json")
SWIFT = os.path.join(ROOT, "apps", "mobile-ios", "Spark", "OrganizeRules.swift")

HARNESS = r'''
import Foundation
let input = try! JSONSerialization.jsonObject(with: FileManager.default.contents(atPath: CommandLine.arguments[1])!) as! [[String: Any]]
let out = input.map { c in OrganizeRules.plainWhere(c["where"] as! [String: Any], matched: c["matched"] as! Int) }
let data = try! JSONSerialization.data(withJSONObject: out)
FileHandle.standardOutput.write(data)
'''


def _cases():
    with open(FIXTURE, encoding="utf-8") as f:
        return json.load(f)["cases"]


def test_python_跟用例一样():
    data = json.load(open(FIXTURE, encoding="utf-8"))
    got = [tag_organize.plain_where(c["where"], c["matched"]) for c in data["cases"]]
    if os.environ.get("SPARK_REGEN_PLAIN_CASES"):
        for c, g in zip(data["cases"], got):
            c["expect"] = g
        with open(FIXTURE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    assert got == [c["expect"] for c in data["cases"]]


def test_python_写法():
    # 卡片上不出现工程写法；中英文之间空一格；类型用「和」连
    s = tag_organize.plain_where({"source_contains": "a16z", "title_contains": "Investing in", "types": ["track"]}, 16)
    assert s == "来源名里有「a16z」、标题里有「Investing in」的 16 篇信息文章"
    assert "来源名含" not in s and "；" not in s
    assert tag_organize.plain_where({"domains": ["x.com"]}, 1) == "来自 x.com 的 1 篇文章"
    assert tag_organize.plain_where({"types": ["clip", "paper"]}, 2) == "全部 2 篇剪藏和论文"


def test_预览带人话条件(tmp_path):
    lib = {"root": str(tmp_path), "entries": [], "counts": {}, "index": {"aliases": {}}}
    pv = tag_organize.preview(tag_organize.validate_plan({"action": "query", "where": {"title_contains": "周报"}}), lib)
    assert pv["plain"] == "标题里有「周报」的 0 篇文章"
    assert pv["conditions"] == "标题含「周报」"   # 工程写法还在，网页拿它做悬停提示


def test_swift_跟用例一样(tmp_path):
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    if "func plainWhere" not in open(SWIFT, encoding="utf-8").read():
        pytest.skip("手机端还没有 OrganizeRules.plainWhere")
    main = tmp_path / "main.swift"
    main.write_text(HARNESS, encoding="utf-8")
    inp = tmp_path / "in.json"
    inp.write_text(json.dumps([{"where": c["where"], "matched": c["matched"]} for c in _cases()], ensure_ascii=False),
                   encoding="utf-8")
    exe = tmp_path / "probe"
    subprocess.run(["swiftc", "-O", "-o", str(exe), SWIFT, str(main)], check=True, capture_output=True)
    out = subprocess.run([str(exe), str(inp)], check=True, capture_output=True).stdout
    assert json.loads(out) == [c["expect"] for c in _cases()]
