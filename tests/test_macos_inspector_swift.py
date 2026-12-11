"""Mac 客户端第 4 批纯逻辑 Swift 单元测试：检视栏（InspectorLogic）和字号脚本（ReaderFontSize）。

编译真实源文件 InspectorLogic.swift，不连服务、不读真实数据。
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

_MAIN_SWIFT = r"""
import Foundation

struct Req: Decodable {
    let op: String
    let url: String?
    let path: String?
    let json: String?
    let step: Int?
}

func run(_ r: Req) -> Any {
    switch r.op {
    case "docPath":
        return InspectorLogic.docPath(fromReaderURL: r.url.flatMap { URL(string: $0) }) ?? NSNull()
    case "readerPath":
        return InspectorLogic.readerPath(forDocPath: r.path ?? "") ?? NSNull()
    case "marks":
        let m = InspectorLogic.parseMarks(r.json)
        return ["marks": m.map { ["index": $0.index, "quote": $0.quote, "note": $0.note] as [String: Any] },
                "notes": InspectorLogic.noteCount(m)]
    case "name":
        return InspectorLogic.displayName(r.path ?? "")
    case "font":
        return ReaderFontSize.script(step: r.step ?? 0)
    case "collect":
        return InspectorLogic.collectScript
    default:
        return ["error": "unknown op"]
    }
}

let data = FileHandle.standardInput.readDataToEndOfFile()
let req = try JSONDecoder().decode(Req.self, from: data)
FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: run(req), options: [.fragmentsAllowed]))
"""


def _build_probe() -> str:
    sources = [os.path.join(MAC_SRC, "InspectorLogic.swift")]
    h = hashlib.sha1()
    for p in sources:
        with open(p, "rb") as f:
            h.update(f.read())
        h.update(b"\0")
    h.update(_MAIN_SWIFT.encode("utf-8"))
    os.makedirs(_CACHE, exist_ok=True)
    exe = os.path.join(_CACHE, f"macos-b4-{h.hexdigest()[:16]}")
    if not os.path.exists(exe):
        work = tempfile.mkdtemp(prefix="probe_mac_b4_", dir=_CACHE)
        mp = os.path.join(work, "main.swift")
        with open(mp, "w", encoding="utf-8") as f:
            f.write(_MAIN_SWIFT)
        tmp_exe = os.path.join(work, "probe")
        r = subprocess.run(["swiftc", "-O", "-o", tmp_exe, *sources, mp], capture_output=True, text=True, timeout=600)
        assert r.returncode == 0, r.stderr
        os.replace(tmp_exe, exe)
        shutil.rmtree(work, ignore_errors=True)
    return exe


@pytest.fixture(scope="module")
def probe():
    exe = _build_probe()

    def call(payload: dict):
        r = subprocess.run([exe], input=json.dumps(payload, ensure_ascii=False), capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)

    return call


@needs_swiftc
def test_检视栏_阅读页地址推出文件路径(probe):
    base = "http://127.0.0.1:8760/read/f/"
    assert probe({"op": "docPath", "url": base + "%E5%89%AA%E8%97%8F/20261201_AI%202027.md"}) == "Spark/剪藏/20261201_AI 2027.md"
    assert probe({"op": "docPath", "url": base + "播客/a16z/notes/x.md?m=1#h2"}) == "Spark/播客/a16z/notes/x.md"
    # 节目总结、工具页、越界、不是 .md 的都没有
    for url in ("http://127.0.0.1:8760/read/s/播客/a16z", "http://127.0.0.1:8760/summit/", base + "../etc/x.md", base + "剪藏/a.pdf", base):
        assert probe({"op": "docPath", "url": url}) is None, url


@needs_swiftc
def test_检视栏_相关文章的阅读页地址(probe):
    assert probe({"op": "readerPath", "path": "Spark/剪藏/a.md"}) == "read/f/剪藏/a.md"
    assert probe({"op": "readerPath", "path": "剪藏/a.md"}) is None
    assert probe({"op": "readerPath", "path": "Spark/剪藏/a.pdf"}) is None


@needs_swiftc
def test_检视栏_解析划线_空的丢掉_批注计数(probe):
    raw = json.dumps([
        {"index": 0, "quote": "第一句", "note": ""},
        {"index": 1, "quote": "第二句", "note": "我的想法"},
        {"index": 2, "quote": "   ", "note": ""},
    ], ensure_ascii=False)
    got = probe({"op": "marks", "json": raw})
    assert [m["quote"] for m in got["marks"]] == ["第一句", "第二句"]
    assert got["notes"] == 1
    assert probe({"op": "marks", "json": "坏的"}) == {"marks": [], "notes": 0}
    # 有批注的多于没批注的：反过来数会数错
    two = json.dumps([{"index": 0, "quote": "甲", "note": "想法一"}, {"index": 1, "quote": "乙", "note": "想法二"},
                      {"index": 2, "quote": "丙", "note": "  "}], ensure_ascii=False)
    assert probe({"op": "marks", "json": two})["notes"] == 2
    assert probe({"op": "marks", "json": None}) == {"marks": [], "notes": 0}


@needs_swiftc
def test_检视栏_相关文章显示名(probe):
    assert probe({"op": "name", "path": "Spark/剪藏/20261201_AI 2027.md"}) == "AI 2027"
    assert probe({"op": "name", "path": "Spark/播客/a16z/notes/20261130 OpenAI.md"}) == "OpenAI"
    assert probe({"op": "name", "path": "Spark/论文/Attention.md"}) == "Attention"


@needs_swiftc
def test_字号快捷键_改阅读设置的字号_不是网页缩放(probe):
    up = probe({"op": "font", "step": 1})
    assert "window.SparkRead" in up and "r.save(p)" in up and "r.apply(p)" in up
    assert "pageZoom" not in up
    reset = probe({"op": "font", "step": 0})
    assert "p.size = null" in reset and "removeProperty('--fs')" in reset


@needs_swiftc
def test_检视栏_收集脚本只读页面(probe):
    js = probe({"op": "collect"})
    assert "article.doc" in js and "data-spark-mark" not in js  # 用 dataset.sparkMark 写标记
    for bad in ("innerHTML", "remove(", "fetch(", "localStorage"):
        assert bad not in js, bad


def test_阅读设置_自定义字体_名字为空时不写偏好_有效名字才一起写():
    """read-prefs.js 的 load() 会把「font=custom 但字体名为空」退回宋体。
    所以 Mac 选「其他」时空名字只显示输入框，不写 font；回车时名字有效才一次写 font 和 customFont。"""
    src = open(os.path.join(MAC_SRC, "Views.swift"), encoding="utf-8").read()
    assert "customOpen" in src
    # 选「其他」且字体名为空：只置 customOpen，不调 set
    assert "isEmpty { customOpen = true }" in src
    # 回车写入：用 cleanFamilies 判断有效（它按中英文逗号切），font 和 customFont 在同一次 set 里
    assert "cleanFamilies(" in src and "font: (window.SparkRead.cleanFamilies(" in src and ", customFont: (" in src
    if not shutil.which("node"):
        pytest.skip("没有 node")
    js = os.path.join(ROOT, "static", "common", "read-prefs.js")
    prog = r"""
const fs = require('fs'); const store = {};
global.localStorage = { getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = v; } };
global.window = {}; global.document = { documentElement: { dataset: {}, style: { setProperty() {}, removeProperty() {} } },
  createElement: () => ({ getContext: () => null }), addEventListener() {} };
eval(fs.readFileSync(process.argv[1], 'utf8'));
const r = window.SparkRead;
const out = {};
r.save({ ...r.DEFAULTS, font: 'custom', customFont: '' }); out.empty = r.load().font;
r.save({ ...r.DEFAULTS, font: 'custom', customFont: '霞鹜文楷，Source Han Serif SC' }); out.zh = r.load().font;
out.clean = r.cleanFamilies('霞鹜文楷，Source Han Serif SC');
console.log(JSON.stringify(out));
"""
    res = subprocess.run(["node", "-e", prog, js], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout.strip().splitlines()[-1])
    assert out["empty"] == "serif"           # 这就是不能只写 font:'custom' 的原因
    assert out["zh"] == "custom"
    assert out["clean"] == '"霞鹜文楷", "Source Han Serif SC"'
