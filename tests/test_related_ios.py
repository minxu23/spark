"""手机的「相关推荐」读文件（apps/mobile-ios/Spark/RelatedIndex.swift）：用 swiftc 把它单独编出来（只依赖 Foundation），
喂同一批 .related.json 的写法，核对读出来的列表：正常的一篇、没有这个键、坏文件、版本不对、p 为空或就是自己的被丢掉、
类型不对的项被丢掉其余照用、顺序照原样。只用临时目录，不碰真实笔记库。"""

import base64
import json
import os
import shutil
import subprocess

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "apps", "mobile-ios")
SRC = os.path.join(ROOT, "Spark", "RelatedIndex.swift")
FIXTURE = os.path.join(ROOT, "dev", "fixture-vault", "Spark", ".related.json")

MAIN = """import Foundation
let cases = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [[String: Any]]
var out: [[[String: String]]] = []
for c in cases {
    let idx = RelatedIndex(json: (c["json"] as? String).map { String(decoding: Data(base64Encoded: $0)!, as: UTF8.self) })   // base64：BOM 不被 Foundation 吃掉
    out.append(idx.items(for: c["key"] as! String).map { ["p": $0.path, "r": $0.reason] })
}
print(String(decoding: try! JSONSerialization.data(withJSONObject: out), as: UTF8.self))
"""


@pytest.fixture(scope="module")
def swift(tmp_path_factory):
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    d = tmp_path_factory.mktemp("related_ios")
    (d / "main.swift").write_text(MAIN, encoding="utf-8")
    exe = d / "related_ios"
    r = subprocess.run(["swiftc", "-o", str(exe), SRC, str(d / "main.swift")], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr

    def run(cases):
        sent = [{"key": k, "json": None if j is None else base64.b64encode(j.encode()).decode()} for k, j in cases]
        got = subprocess.run([str(exe)], input=json.dumps(sent), capture_output=True, text=True, timeout=60)
        assert got.returncode == 0, got.stderr
        return json.loads(got.stdout)
    return run


def _doc(docs, version=1):
    return json.dumps({"version": version, "docs": docs}, ensure_ascii=False)


def _refs(*pairs):
    return [{"p": p, "r": r} for p, r in pairs]


def test_valid_file_keeps_order_and_reason(swift):
    j = _doc({"a.md": _refs(("c.md", "共同：NBER、中美"), ("b.md", ""), ("d/e.md", "共同：x"))})
    assert swift([("a.md", j)]) == [[{"p": "c.md", "r": "共同：NBER、中美"}, {"p": "b.md", "r": ""}, {"p": "d/e.md", "r": "共同：x"}]]


def test_missing_key_and_missing_file(swift):
    j = _doc({"a.md": _refs(("b.md", ""))})
    assert swift([("zzz.md", j), ("a.md", None), ("a.md", "")]) == [[], [], []]


@pytest.mark.parametrize("text", [
    "{not json", "[]", "null", '"x"', "{}",
    '﻿{"version": 1, "docs": {"a.md": [{"p": "b.md", "r": ""}]}}',   # Python 的 json 不收 BOM
])
def test_bad_file_is_empty(swift, text):
    assert swift([("a.md", text)]) == [[]]


@pytest.mark.parametrize("v", [0, 2, "1", 1.5, True, None])
def test_wrong_version_is_empty(swift, v):
    j = json.dumps({"version": v, "docs": {"a.md": _refs(("b.md", ""))}})
    assert swift([("a.md", j)]) == [[]]


def test_wrong_shapes(swift):
    j = json.dumps({"version": 1, "docs": {"a.md": "x", "b.md": [1, "q", None, {"p": 3}, {"r": "x"}, {"p": "ok.md", "r": 5}], "c.md": {"p": "x"}}})
    assert swift([("a.md", j), ("b.md", j), ("c.md", j)]) == [[], [{"p": "ok.md", "r": ""}], []]
    assert swift([("a.md", json.dumps({"version": 1, "docs": []}))]) == [[]]


def test_empty_and_self_p_are_skipped(swift):
    j = _doc({"a.md": _refs(("", "x"), ("a.md", "自己"), ("b.md", "共同：y"), ("", ""))})
    assert swift([("a.md", j)]) == [[{"p": "b.md", "r": "共同：y"}]]


def test_fixture_file_is_valid_and_paths_exist(swift):
    text = open(FIXTURE, encoding="utf-8").read()
    docs = json.loads(text)["docs"]
    assert docs
    spark = os.path.dirname(FIXTURE)
    for key, refs in docs.items():
        assert os.path.isfile(os.path.join(spark, key)), key
        assert 1 <= len(refs) <= 10
        for r in refs:
            assert os.path.isfile(os.path.join(spark, r["p"])), r["p"]
    key = next(iter(docs))
    assert swift([(key, text)])[0] == docs[key]
