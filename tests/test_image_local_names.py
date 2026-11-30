"""图片本地文件名：core/clips.local_name 和手机 Swift 的 Clipper.localName 逐条对照。

用例表 tests/fixtures/image_local_names.json：每条有 url 和期望的 name，期望是 Swift 跑出来的。
- Python：local_name 的结果跟期望一样；
- Swift：用 swiftc 把 Clipper.swift（加它依赖的文件，同 tests/test_html_markdown.py）编成探针，跑同一批地址。没有 swiftc 时跳过。
重新生成期望：SPARK_REGEN_LOCAL_NAMES=1 python3 -m pytest tests/test_image_local_names.py -k swift（只改 name，不改 url）。
地址都是已经百分号编码好的（HTMLToMarkdown 解析地址时就编码了）；没编码的空格、汉字两端算出的哈希本来就可能不同，不在这里比。"""

import json
import os
import shutil
import subprocess

import pytest

from core import clips
from tests.test_html_markdown import SWIFT_FILES

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(ROOT, "tests", "fixtures", "image_local_names.json")

HARNESS = r'''
import Foundation
let input = try! JSONSerialization.jsonObject(with: FileManager.default.contents(atPath: CommandLine.arguments[1])!) as! [String]
let out = input.map { Clipper.localName(URL(string: $0)!) }
FileManager.default.createFile(atPath: CommandLine.arguments[2], contents: try! JSONSerialization.data(withJSONObject: out))
'''


def _cases():
    with open(FIXTURE, encoding="utf-8") as f:
        return json.load(f)


CASES = _cases()


@pytest.mark.parametrize("case", CASES, ids=[c["url"] for c in CASES])
def test_python_和期望一致(case):
    assert case.get("name"), "用例没有期望：用 SPARK_REGEN_LOCAL_NAMES=1 跑 swift 那个测试生成"
    assert clips.local_name(case["url"]) == case["name"]


def test_以前不一样的两种写法():
    """路径末尾带「/」、wx_fmt= 空的：以前电脑算的跟手机不一样，现在一样；旧名字在原文里找图时还认（remote_images）。"""
    for url, ext in (("https://a.com/x/a.webp/", "webp"), ("https://a.com/a.png?wx_fmt=", "jpg")):
        assert clips.local_name(url).endswith("." + ext)
        assert clips._legacy_local_name(url) != clips.local_name(url)
        page = f'<p><img src="{url}"></p>'
        found = clips.remote_images(page, "https://a.com/post")
        assert found[clips.local_name(url)] == url and found[clips._legacy_local_name(url)] == url


def test_swift_和期望一致(tmp_path):
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    (tmp_path / "main.swift").write_text(HARNESS, encoding="utf-8")
    exe = str(tmp_path / "probe")
    r = subprocess.run(["swiftc", "-o", exe, *SWIFT_FILES, str(tmp_path / "main.swift")],
                       capture_output=True, text=True, timeout=900)
    assert r.returncode == 0, r.stderr[-4000:]
    (tmp_path / "in.json").write_text(json.dumps([c["url"] for c in CASES]), encoding="utf-8")
    p = subprocess.run([exe, str(tmp_path / "in.json"), str(tmp_path / "out.json")], capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, p.stderr[-4000:]
    names = json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))
    if os.environ.get("SPARK_REGEN_LOCAL_NAMES"):
        with open(FIXTURE, "w", encoding="utf-8") as f:
            json.dump([{"url": c["url"], "name": n} for c, n in zip(CASES, names)], f, ensure_ascii=False, indent=1)
            f.write("\n")
        return
    bad = [c["url"] for c, n in zip(CASES, names) if n != c["name"]]
    assert not bad, f"Swift 算出的文件名和期望不一致：{bad}"
