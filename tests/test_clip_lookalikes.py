"""剪藏里看起来一样的图（公众号重复上传，换了 id 和分辨率）只留分辨率最高的一张：core/clips.merge_lookalikes。"""
import os
import random

import pytest

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from core import clips  # noqa: E402


def _pic(seed, size, path, fmt="PNG"):
    """seed 决定内容的随机块图（块图缩放以后还是同一张）。"""
    rnd = random.Random(seed)
    base = Image.new("RGB", (30, 40))
    base.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(30 * 40)])
    base.resize(size, Image.BILINEAR).save(path, fmt)


def _setup(tmp_path, files):
    d = tmp_path / "Spark" / "剪藏" / "attachments"
    d.mkdir(parents=True)
    for name, (seed, size) in files.items():
        _pic(seed, size, d / name, "JPEG" if name.endswith(".jpg") else "PNG")
    images = {f"Spark/剪藏/attachments/{n}": f"https://mmbiz.qpic.cn/x/{n}" for n in files}
    return str(tmp_path), images


def test_换了分辨率的同一张图合并成分辨率最高的一张(tmp_path):
    root, images = _setup(tmp_path, {"a.jpg": (1, (600, 800)), "b.png": (1, (1200, 1600)), "c.jpg": (1, (600, 800))})
    md = "正文\n\n![](attachments/a.jpg)\n\n![](attachments/b.png)\n\n![](attachments/c.jpg)\n\n后面"
    out, kept = clips.merge_lookalikes(md, images, root)
    assert out == "正文\n\n![](attachments/b.png)\n\n后面"
    assert list(kept) == ["Spark/剪藏/attachments/b.png"]
    assert (tmp_path / "Spark/剪藏/attachments/a.jpg").exists()   # 文件不删


def test_中间有字的重复保留各处引用(tmp_path):
    root, images = _setup(tmp_path, {"a.jpg": (1, (600, 800)), "b.png": (1, (1200, 1600))})
    md = "![](attachments/a.jpg)\n\n中间一段字\n\n![](attachments/b.png)"
    out, kept = clips.merge_lookalikes(md, images, root)
    assert out == "![](attachments/b.png)\n\n中间一段字\n\n![](attachments/b.png)"
    assert len(kept) == 1


def test_不同的图和宽高比不同的图不合并(tmp_path):
    root, images = _setup(tmp_path, {"a.jpg": (1, (600, 800)), "b.jpg": (2, (600, 800)), "c.jpg": (1, (800, 600))})
    md = "![](attachments/a.jpg)\n\n![](attachments/b.jpg)\n\n![](attachments/c.jpg)"
    out, kept = clips.merge_lookalikes(md, images, root)
    assert out == md and len(kept) == 3


def test_纯色图和读不了的图不动(tmp_path):
    root, images = _setup(tmp_path, {"a.png": (1, (600, 800))})
    d = tmp_path / "Spark/剪藏/attachments"
    Image.new("RGB", (600, 800), "white").save(d / "w1.png")
    Image.new("RGB", (600, 800), "white").save(d / "w2.png")
    (d / "bad.jpg").write_bytes(b"not an image")
    for n in ("w1.png", "w2.png", "bad.jpg"):
        images[f"Spark/剪藏/attachments/{n}"] = "https://x/" + n
    md = "\n\n".join(f"![](attachments/{n})" for n in ("a.png", "w1.png", "w2.png", "bad.jpg", "gone.png"))
    images["Spark/剪藏/attachments/gone.png"] = "https://x/gone.png"
    out, kept = clips.merge_lookalikes(md, images, root)
    assert out == md and len(kept) == 5


# ---------------------------------------------------------------- 手机端（Swift）跟电脑结果一致

SWIFT_MAIN = r'''
import Foundation
struct Req: Decodable { let dir: String; let markdown: String; let names: [String] }
let req = try JSONDecoder().decode(Req.self, from: FileHandle.standardInput.readDataToEndOfFile())
var images: [String: String] = [:], looks: [String: ClipImages.Look] = [:]
for n in req.names {
    images[n] = "https://mmbiz.qpic.cn/x/" + n
    if let d = try? Data(contentsOf: URL(fileURLWithPath: req.dir + "/" + n)), let l = ClipImages.look(d) { looks[n] = l }
}
let r = ClipImages.mergeLookalikes(markdown: req.markdown, images: images, looks: looks)
var dist: [String: Double] = [:]
for a in req.names { for b in req.names where a < b {
    if let x = looks[a], let y = looks[b], let d = ClipImages.lookDistance(x, y) { dist[a + "|" + b] = d }
} }
let out: [String: Any] = ["markdown": r.markdown, "images": r.images.keys.sorted(), "dist": dist]
FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: out))
'''


def test_手机端和电脑端结果一致(tmp_path):
    import json
    import shutil
    import subprocess
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    root, images = _setup(tmp_path, {"a.jpg": (1, (600, 800)), "b.png": (1, (1200, 1600)), "c.jpg": (2, (600, 800)),
                                     "d.jpg": (2, (300, 400)), "e.jpg": (3, (800, 600))})
    names = ["a.jpg", "b.png", "c.jpg", "d.jpg", "e.jpg"]
    md = "\n\n".join(f"![](attachments/{n})" for n in names[:4]) + "\n\n文字\n\n![](attachments/e.jpg)"
    main = tmp_path / "main.swift"
    main.write_text(SWIFT_MAIN, encoding="utf-8")
    exe = str(tmp_path / "harness")
    from tests.test_xhs_clip import SWIFT_FILES   # ClipImages 带着 Clipper 的几个文件一起编
    r = subprocess.run(["swiftc", "-O", "-o", exe, *SWIFT_FILES, str(main)], capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stderr
    req = {"dir": str(tmp_path / "Spark/剪藏"), "markdown": md, "names": [f"attachments/{n}" for n in names]}
    got = json.loads(subprocess.run([exe], input=json.dumps(req), capture_output=True, text=True, timeout=120).stdout)
    want_md, want_images = clips.merge_lookalikes(md, images, root)
    assert got["markdown"] == want_md
    assert got["images"] == sorted(k[len("Spark/剪藏/"):] for k in want_images)
    for pair, d in got["dist"].items():     # 两边缩图方法不同，差距要远小于阈值
        a, b = pair.split("|")
        py = clips.look_distance(clips.image_look(str(tmp_path / "Spark/剪藏" / a)), clips.image_look(str(tmp_path / "Spark/剪藏" / b)))
        if py < clips.LOOK_SAME:      # 同一张图：两边都要判同，差距不到 1
            assert d < clips.LOOK_SAME and abs(d - py) < 1.0, (pair, d, py)
        else:                         # 不同的图：两边都要远大于阈值（缩图方法不同，具体数不要求一样）
            assert d > 3 * clips.LOOK_SAME and py > 3 * clips.LOOK_SAME, (pair, d, py)


def test_清理工具默认只出清单_apply要备份且写前备份(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "dedupe_tool", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "dedupe_clip_images.py"))
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    root, _ = _setup(tmp_path, {"a.jpg": (1, (600, 800)), "b.png": (1, (1200, 1600))})
    md = tmp_path / "Spark/剪藏/x.md"
    text = "![](attachments/a.jpg)\n\n![](attachments/b.png)\n"
    md.write_text(text, encoding="utf-8")
    rows = tool.run(root)
    assert [(r["file"], r["dropped"], r["written"]) for r in rows] == [("x.md", 1, False)]
    assert md.read_text(encoding="utf-8") == text            # 只出清单，不写
    with pytest.raises(ValueError):
        tool.run(root, apply=True)                            # 没给备份目录
    with pytest.raises(ValueError):
        tool.run(root, apply=True, backup_dir=str(tmp_path / "bk"))   # 备份目录在笔记库里面
    bk = tmp_path.parent / (tmp_path.name + "-bk")
    rows = tool.run(root, apply=True, backup_dir=str(bk))
    assert rows[0]["written"] is True
    assert md.read_text(encoding="utf-8") == "![](attachments/b.png)\n"
    assert (bk / "Spark/剪藏/x.md").read_text(encoding="utf-8") == text
    assert (tmp_path / "Spark/剪藏/attachments/a.jpg").exists()
