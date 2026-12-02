"""Mac 端认路径的规则（MacPathRules，笔记库分层第 5 批）：和电脑 core/clips、手机 PathRules 对同一张表，新旧两种布局都认。

编译真实源文件 MacPathRules.swift。Mac 的路径相对 Spark/（阅读页的写法），表里的路径去掉开头的 Spark/ 再比。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
MAC_SRC = os.path.join(ROOT, "apps", "macos", "Sources", "Spark")
_CACHE = os.path.join(tempfile.gettempdir(), "spark_macos_probe_cache")
_REQUIRE_SWIFT = os.environ.get("SPARK_REQUIRE_SWIFT") == "1"
needs_swiftc = pytest.mark.skipif(not _REQUIRE_SWIFT and not shutil.which("swiftc"), reason="没有 swiftc")

with open(os.path.join(ROOT, "tests", "fixtures", "article_paths.json"), encoding="utf-8") as f:
    CASES = json.load(f)

_MAIN_SWIFT = r"""
import Foundation
let data = FileHandle.standardInput.readDataToEndOfFile()
let ids = try JSONDecoder().decode([String].self, from: data)
var out: [[String: Any]] = []
for id in ids {
    let place: String
    switch MacPathRules.place(forArticle: "Spark/" + id) {
    case .papers: place = "papers"
    case .clips: place = "clips"
    case .feed(let rel): place = "feed:" + rel
    }
    out.append(["id": id, "clip": MacPathRules.isClip(id), "article": MacPathRules.isArticle(id),
                "review": MacPathRules.isReview(id), "editable": MacPathRules.editable(id),
                "kind": MacPathRules.articleKind(id), "place": place])
}
FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: out))
"""


def _build() -> str:
    src = os.path.join(MAC_SRC, "MacPathRules.swift")
    h = hashlib.sha1(open(src, "rb").read() + _MAIN_SWIFT.encode()).hexdigest()[:16]
    os.makedirs(_CACHE, exist_ok=True)
    exe = os.path.join(_CACHE, f"macos-paths-{h}")
    if not os.path.exists(exe):
        work = tempfile.mkdtemp(prefix="probe_mac_paths_", dir=_CACHE)
        mp = os.path.join(work, "main.swift")
        open(mp, "w", encoding="utf-8").write(_MAIN_SWIFT)
        r = subprocess.run(["swiftc", "-O", "-o", os.path.join(work, "probe"), src, mp], capture_output=True, text=True, timeout=600)
        assert r.returncode == 0, r.stderr
        os.replace(os.path.join(work, "probe"), exe)
        shutil.rmtree(work, ignore_errors=True)
    return exe


@pytest.fixture(scope="module")
def rules():
    exe = _build()

    def call(ids):
        r = subprocess.run([exe], input=json.dumps(ids, ensure_ascii=False), capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        return {x["id"]: x for x in json.loads(r.stdout)}

    return call


def _rel(path: str) -> str:
    return path[len("Spark/"):] if path.startswith("Spark/") else path


@needs_swiftc
def test_和电脑手机对同一张表_老布局(rules):
    ids = [_rel(c["path"]) for c in CASES if c["path"].startswith("Spark/")]
    got = rules(ids)
    for c in CASES:
        if not c["path"].startswith("Spark/"):
            continue
        g = got[_rel(c["path"])]
        assert g["article"] == bool(c["article_folder"]), c
        assert g["clip"] == c["is_clip"], c


@needs_swiftc
def test_新布局_信息订阅也认(rules):
    # 表里的老名字「信息跟进」换成新名字「信息」，结论一样
    legacy = [c for c in CASES if "/信息跟进/" in c["path"] and c["path"].startswith("Spark/信息跟进/")]
    assert legacy
    got = rules([_rel(c["path"]).replace("信息跟进/", "信息/", 1) for c in legacy])
    for c in legacy:
        g = got[_rel(c["path"]).replace("信息跟进/", "信息/", 1)]
        assert g["article"] == bool(c["article_folder"]), c


@needs_swiftc
def test_复盘两种布局都能改名_文章打开的位置(rules):
    got = rules(["报告/复盘/20261201 周复盘.md", "@r/复盘/2026/x.md", "报告/洞察分析/a.md", "报告/复盘/../x.md",
                 "信息/AI Insider/20261101_A.md", "信息跟进/AI Insider/20261101_A.md", "论文/a.md", "剪藏/a.md"])
    assert got["报告/复盘/20261201 周复盘.md"]["editable"] and got["@r/复盘/2026/x.md"]["editable"]
    assert not got["报告/洞察分析/a.md"]["editable"] and not got["报告/复盘/../x.md"]["editable"]
    assert got["信息/AI Insider/20261101_A.md"]["place"] == "feed:信息/AI Insider"
    assert got["信息跟进/AI Insider/20261101_A.md"]["place"] == "feed:信息跟进/AI Insider"
    assert got["论文/a.md"]["place"] == "papers" and got["剪藏/a.md"]["place"] == "clips"
    assert got["信息/AI Insider/20261101_A.md"]["kind"] == "文章" and got["论文/a.md"]["kind"] == "论文"
