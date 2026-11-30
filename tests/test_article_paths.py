"""文章路径规则（core/clips.py）：剪藏式文件夹和信息文章。
用例表在 tests/fixtures/article_paths.json，手机端 PathRules（swiftc 单独编出来）对同一张表；手机读图片来源表的规则（ArticleImages）也在这里核对。"""
import json
import os
import shutil
import subprocess

import pytest

from core import clips

with open(os.path.join(os.path.dirname(__file__), "fixtures", "article_paths.json"), encoding="utf-8") as f:
    CASES = json.load(f)


@pytest.mark.parametrize("c", CASES, ids=[c["path"] or "empty" for c in CASES])
def test_路径表(c):
    assert clips.article_folder(c["path"]) == c["article_folder"]
    assert clips.is_clip_path(c["path"]) == c["is_clip"]
    assert clips.is_feed_article(c["path"]) == c["is_feed_article"]
    assert clips.is_article_path(c["path"]) == bool(c["article_folder"])


def test_非字符串不报错():
    assert clips.article_folder(None) == "" and not clips.is_feed_article(None)


def test_图片写法按文章文件夹认():
    k = "0123456789abcdef.png"
    for folder in ("Spark/剪藏", "Spark/论文", "Spark/信息跟进/AI Insider"):
        assert clips.image_key_ok_for(folder, f"{folder}/attachments/{k}", "https://x.com/a.png")
    assert not clips.image_key_ok_for("Spark/信息跟进/AI Insider", f"Spark/剪藏/attachments/{k}", "https://x.com/a.png")
    assert not clips.image_key_ok_for("Spark/信息跟进/简报", f"Spark/信息跟进/简报/attachments/{k}", "https://x.com/a.png")
    assert not clips.image_key_ok_for("Spark/信息跟进", f"Spark/信息跟进/attachments/{k}", "")
    assert not clips.image_key_ok_for("Spark/剪藏", f"Spark/剪藏/attachments/{k}", "ftp://x/a.png")
    assert not clips.image_key_ok_for("Spark/剪藏", "Spark/剪藏/attachments/short.png", "")
    assert not clips.image_key_ok_for("Spark/剪藏", f"Spark/剪藏/attachments/{k}.exe", "")
    # 订阅名正好跟以前拿来试的文件名一样（x），不能被当成总览页挡掉
    for name in ("x", "x.md", "attachments"):
        folder = f"Spark/信息跟进/{name}"
        assert clips.image_key_ok_for(folder, f"{folder}/attachments/{k}", "https://x.com/a.png"), name
    for bad in ("Spark/信息跟进/.hidden", "Spark/信息跟进/", "Spark/信息跟进/a/b", "Spark/剪藏/sub"):
        assert not clips.image_key_ok_for(bad, f"{bad}/attachments/{k}", ""), bad


# ---------------------------------------------------------------- 手机 PathRules 对同一张表（swiftc 单独编）

IOS = os.path.join(os.path.dirname(__file__), "..", "apps", "mobile-ios", "Spark")

SWIFT_MAIN = r"""
import Foundation
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]
out["paths"] = (input["paths"] as! [String]).map { p -> [Any] in
    [PathRules.articleFolderOf(p) ?? "", PathRules.isClip(p), PathRules.isFeedArticle(p), PathRules.isArticle(p),
     PathRules.editable(p), PathRules.canDelete(p), PathRules.articleKindName(p) ?? ""]
}
out["keys"] = (input["keys"] as! [String]).map { PathRules.isClipImageKey($0) }
out["refs"] = (input["refs"] as! [String]).map { ArticleImages.refs($0) }
out["sources"] = (input["sources"] as! [String]).map { ArticleImages.sources($0) }
out["sourcesPath"] = (input["paths"] as! [String]).map { ArticleImages.sourcesPath(articlePath: $0) ?? "" }
out["wanted"] = (input["wanted"] as! [[String: Any]]).map { c -> [String: String] in
    let have = Set(c["have"] as! [String])
    return ArticleImages.wanted(text: c["text"] as! String, folder: c["folder"] as! String,
                                table: c["table"] as! [String: String]) { have.contains($0) }
}
out["settled"] = (input["settled"] as! [[String: Any]]).map { c -> [String: [String]] in
    let tasks = (c["tasks"] as! [String: [String]]).mapValues { (article: $0[0], keys: Array($0.dropFirst())) }
    let states = c["states"] as! [String: String]
    let tree = Set(c["tree"] as! [String])
    let r = ArticleImages.settled(tasks: tasks, state: { states[$0] }, onComputer: { tree.contains($0) })
    return ["release": r.release.sorted(), "finished": r.finished.sorted()]
}
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
"""

K = "0123456789abcdef"
IMAGE_KEYS = [f"{f}/attachments/{K}.png" for f in ("Spark/剪藏", "Spark/论文", "Spark/信息跟进/AI Insider", "Spark/信息跟进/x",
                                                   "Spark/信息跟进/attachments")] + [
    f"Spark/信息跟进/简报/attachments/{K}.png", f"Spark/信息跟进/attachments/{K}.png", "Spark/剪藏/attachments/short.png",
    f"Spark/剪藏/attachments/{K}.exe", f"Spark/信息跟进/.hidden/attachments/{K}.png", f"Spark/剪藏/sub/attachments/{K}.png",
    f"Spark/信息跟进/a/b/attachments/{K}.png", f"Spark/剪藏/attachments/{K}.png.png"]

REFS = [
    (f"![](attachments/{K}.png)\n\n![图](<attachments/{K}.jpg>)\n\n![](attachments/{K}.png)", [f"attachments/{K}.png", f"attachments/{K}.jpg"]),
    (f'![](attachments/{K}.webp "标题")', [f"attachments/{K}.webp"]),
    ("![](attachments/short.png) ![](https://example.com/a.png) ![](../x.png)", []),
    (f"[链接](attachments/{K}.png)", []),   # 不是图片
]

SOURCES = [
    (json.dumps({"version": 1, "images": {f"{K}.png": "https://example.com/a.png", "bad.png": "https://example.com/b.png",
                                          f"{K}.gif": "ftp://example.com/c.gif", f"{K}.jpg": "https://example.com/" + "x" * 2000}}),
     {f"{K}.png": "https://example.com/a.png"}),
    (json.dumps({"version": 2, "images": {f"{K}.png": "https://example.com/a.png"}}), {}),
    ("{坏的", {}),
    (json.dumps({"version": 1, "images": []}), {}),
]

WANTED = [
    ({"text": f"![](attachments/{K}.png)\n![](attachments/fedcba9876543210.png)\n![](attachments/1111111111111111.png)",
      "folder": "Spark/信息跟进/AI Insider",
      "table": {f"{K}.png": "https://example.com/a.png", "fedcba9876543210.png": "https://example.com/b.png"},
      "have": ["Spark/信息跟进/AI Insider/attachments/fedcba9876543210.png"]},
     {f"attachments/{K}.png": "https://example.com/a.png"}),   # 有了的不下；表里没有地址的不管
]


A = "Spark/信息跟进/AI Insider/20261101_A.md"
I1, I2 = f"Spark/信息跟进/AI Insider/attachments/{K}.png", "Spark/信息跟进/AI Insider/attachments/fedcba9876543210.png"
# images 任务做完以后图片放不放手：{tasks, states, tree} → {release, finished}
SETTLED = [
    # 电脑上已经没有这篇（删了）、任务做完了：图放手，不留剩余
    ({"tasks": {"t1": [A, I1, I2]}, "states": {"t1": "done"}, "tree": []}, {"release": sorted([I1, I2]), "finished": ["t1"]}),
    # 文章还在：不放手（电脑没下成的那张留在手机上）；任务结束了不再记
    ({"tasks": {"t1": [A, I1, I2]}, "states": {"t1": "done"}, "tree": [A, I1]}, {"release": [], "finished": ["t1"]}),
    # 还在等：什么都不动
    ({"tasks": {"t1": [A, I1]}, "states": {"t1": "waiting"}, "tree": []}, {"release": [], "finished": []}),
    # 失败、查不到结果：也算结束；文章没了才放手，电脑上已经有的图不在放手之列
    ({"tasks": {"t1": [A, I1], "t2": [A, I2]}, "states": {"t1": "failed"}, "tree": [I2]},
     {"release": [I1], "finished": ["t1", "t2"]}),
]


@pytest.fixture(scope="module")
def swift_out(tmp_path_factory):
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    d = tmp_path_factory.mktemp("article_paths")
    main = d / "main.swift"
    main.write_text(SWIFT_MAIN, encoding="utf-8")
    exe = d / "probe"
    srcs = [os.path.join(IOS, n) for n in ("PathRules.swift", "ArticleImages.swift")]
    r = subprocess.run(["swiftc", "-o", str(exe), *srcs, str(main)], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    payload = {"paths": [c["path"] for c in CASES], "keys": IMAGE_KEYS, "refs": [c[0] for c in REFS],
               "sources": [c[0] for c in SOURCES], "wanted": [c[0] for c in WANTED], "settled": [c[0] for c in SETTLED]}
    p = subprocess.run([str(exe)], input=json.dumps(payload), capture_output=True, text=True, timeout=30, check=True)
    return json.loads(p.stdout)


def test_手机路径表(swift_out):
    diffs = []
    for c, got in zip(CASES, swift_out["paths"]):
        folder, is_clip, is_feed, is_article, editable, can_delete, kind = got
        want = (c["article_folder"], c["is_clip"], c["is_feed_article"], bool(c["article_folder"]))
        if (folder, is_clip, is_feed, is_article) != want:
            diffs.append(f"{c['path']}：期望 {want}，手机是 {(folder, is_clip, is_feed, is_article)}")
        # 文章都能在手机上改名、删除；种类名：信息文章叫「文章」，剪藏式文件夹叫文件夹名
        if is_article and not (editable and can_delete):
            diffs.append(f"{c['path']}：文章应该能改名、删除")
        want_kind = "文章" if c["is_feed_article"] else (c["article_folder"].rsplit("/", 1)[-1] if c["article_folder"] else "")
        if kind != want_kind:
            diffs.append(f"{c['path']}：种类名期望「{want_kind}」，手机是「{kind}」")
    assert len(swift_out["paths"]) == len(CASES)
    assert not diffs, "\n".join(diffs)


def test_手机图片写法和电脑一致(swift_out):
    for key, got in zip(IMAGE_KEYS, swift_out["keys"]):
        folder = key.rsplit("/attachments/", 1)[0]
        assert got == clips.image_key_ok_for(folder, key, "https://example.com/a.png"), key


def test_手机读来源表_找要下的图(swift_out):
    assert swift_out["refs"] == [c[1] for c in REFS]
    assert swift_out["sources"] == [c[1] for c in SOURCES]
    assert swift_out["wanted"] == [c[1] for c in WANTED]
    for c, got in zip(CASES, swift_out["sourcesPath"]):
        assert got == (f"{c['article_folder']}/.image-sources.json" if c["article_folder"] else ""), c["path"]


def test_图片任务做完以后放不放手(swift_out):
    assert swift_out["settled"] == [c[1] for c in SETTLED]


def test_图片任务分批_每批不超过电脑的上限():
    src = open(os.path.join(IOS, "ArticleImages.swift"), encoding="utf-8").read()
    assert f"static let maxPerTask = {clips.MAX_IMAGES}" in src
    edits = open(os.path.join(IOS, "DocEdits.swift"), encoding="utf-8").read()
    assert "stride(from: 0, to: keys.count, by: ArticleImages.maxPerTask)" in edits and "noteImageTask(id" in edits


def test_手机不写来源表():
    # 来源表只有电脑写（拿着锁合并）：手机只读它（ArticleImages.sources），写文件的调用不碰它的路径
    for name in os.listdir(IOS):
        if not name.endswith(".swift"):
            continue
        src = open(os.path.join(IOS, name), encoding="utf-8").read()
        for line in src.splitlines():
            if "sourcesName" in line or ".image-sources.json" in line:
                assert not any(w in line for w in ("addGenerated", "write(", "writeEdited", "saveEdited")), (name, line)
