"""core/html_markdown.py 和手机 Swift（Shared/Clipper.swift 的 HTMLToMarkdown、ClipTidy、dropAds、container）逐字对照。

用例表 tests/fixtures/html_markdown_cases.json：每条有输入（html、base、title、page）和期望输出（expect），
期望输出是 Swift 跑出来的。两个测试都对着它：
- Python：convert、to_article 的结果跟期望一样；
- Swift：用 swiftc 把 Clipper.swift（加它依赖的文件，做法同 test_xhs_clip.py）编成探针，跑同一批输入，结果跟期望一样。
  没有 swiftc 时 Swift 这一半跳过。
重新生成期望：SPARK_REGEN_HTML_MD=1 python3 -m pytest tests/test_html_markdown.py -k swift（只改 expect，不改输入）。
探针里「文章」那一支照 Clipper.fetch 的普通文章分支抄的（Clipper.fetch 要联网，没法直接调）；
用例不带整页（page 不是 true）时外面包一层 <html><body>，让 container 找得到正文。"""

import json
import os
import shutil
import subprocess

import pytest

from core import html_markdown

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHARED = os.path.join(ROOT, "apps", "mobile-ios", "Shared")
FIXTURE = os.path.join(ROOT, "tests", "fixtures", "html_markdown_cases.json")
SWIFT_FILES = [os.path.join(SHARED, f) for f in ("Clipper.swift", "XPost.swift", "DocTime.swift", "SparkError.swift",
                                                 "XHS.swift", "ClipLink.swift", "ClipImages.swift", "Fixture.swift", "Paper.swift")]

HARNESS = r'''
import Foundation
let input = try! JSONSerialization.jsonObject(with: FileManager.default.contents(atPath: CommandLine.arguments[1])!) as! [[String: Any]]
var results: [[String: Any]] = []
for c in input {
    let html = c["html"] as! String
    let base = URL(string: c["base"] as! String)!
    let title = c["title"] as? String ?? ""
    var conv = HTMLToMarkdown(base: base)
    let md = conv.convert(html)
    var shapes: [String: Any] = [:]
    for (k, v) in conv.shapes { shapes[String(k)] = [v.ratio, v.gif] }
    // 文章：Clipper.fetch 普通文章分支（去广告、洗、同一张图换最好的版本、IMG 换成本地名）
    let page = (c["page"] as? Bool ?? false) ? html : "<html><body>" + html + "</body></html>"
    var c2 = HTMLToMarkdown(base: base)
    let md2 = Clipper.container(page).map { c2.convert($0) } ?? ""
    var out = ClipTidy.clean(Clipper.dropAds(md2, shapes: c2.shapes), title: title)
    var images: [String: String] = [:]
    let best = ClipImages.canonical(c2.images)
    for (i, u) in best.enumerated() where out.contains("](IMG:\(i))") { images[Clipper.localName(u)] = u.absoluteString }
    for (i, u) in best.enumerated() {
        out = out.replacingOccurrences(of: "](IMG:\(i))", with: "](\(Clipper.localName(u)))")
    }
    results.append(["markdown": md, "images": conv.images.map(\.absoluteString), "shapes": shapes,
                    "article": ["markdown": out, "images": images]])
}
FileManager.default.createFile(atPath: CommandLine.arguments[2], contents: try! JSONSerialization.data(withJSONObject: results))
'''


def _cases():
    with open(FIXTURE, encoding="utf-8") as f:
        return json.load(f)


def _python(case) -> dict:
    md, images, shapes = html_markdown.convert(case["html"], case["base"])
    page = case["html"] if case.get("page") else "<html><body>" + case["html"] + "</body></html>"
    return {"markdown": md, "images": images,
            "shapes": {str(k): [v[0], v[1]] for k, v in shapes.items()},
            "article": html_markdown.to_article(page, case["base"], case.get("title", ""))}


CASES = _cases()


def test_用例够多():
    assert len(CASES) >= 25
    assert len({c["name"] for c in CASES}) == len(CASES)


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_python_和期望一致(case):
    assert case.get("expect"), "用例没有期望输出：用 SPARK_REGEN_HTML_MD=1 跑 swift 那个测试生成"
    assert _python(case) == case["expect"]


@pytest.fixture(scope="module")
def swift_results(tmp_path_factory):
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    d = tmp_path_factory.mktemp("html_md")
    (d / "main.swift").write_text(HARNESS, encoding="utf-8")
    files = [SWIFT_FILES[0]] + SWIFT_FILES[1:] + [str(d / "main.swift")]
    exe = str(d / "probe")
    r = subprocess.run(["swiftc", "-o", exe, *files], capture_output=True, text=True, timeout=900)
    assert r.returncode == 0, r.stderr[-4000:]
    (d / "in.json").write_text(json.dumps([{k: c.get(k) for k in ("html", "base", "title", "page") if k in c} for c in CASES]), encoding="utf-8")
    p = subprocess.run([exe, str(d / "in.json"), str(d / "out.json")], capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, p.stderr[-4000:]
    with open(d / "out.json", encoding="utf-8") as f:
        return json.load(f)


def test_swift_和期望一致(swift_results):
    if os.environ.get("SPARK_REGEN_HTML_MD"):
        for c, r in zip(CASES, swift_results):
            c["expect"] = r
        with open(FIXTURE, "w", encoding="utf-8") as f:
            json.dump(CASES, f, ensure_ascii=False, indent=1)
            f.write("\n")
        return
    assert len(swift_results) == len(CASES)
    bad = [c["name"] for c, r in zip(CASES, swift_results) if r != c["expect"]]
    assert not bad, f"Swift 输出和期望不一致：{bad}"
