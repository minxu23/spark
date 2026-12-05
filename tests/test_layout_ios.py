"""分层布局的路径规则：手机 PathRules（apps/mobile-ios/Spark/PathRules.swift）和 VaultMoves 对电脑 core/layout.py、
core/vault_moves.py 的 python↔swift 对照（docs/笔记库分层方案.md §2.1、§2.6、§3.3）。
swiftc 把 PathRules.swift、VaultMoves.swift 单独编出来，喂同一张表，结果必须一样。临时库都建在 tmp_path，不碰真库和 ~/.spark。
"""
import json
import os
import pathlib
import sys
import unicodedata

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from swift_probe import build, needs_swiftc  # noqa: E402

from core import clips, filenames, layout, vault_moves  # noqa: E402

pytestmark = [needs_swiftc]

MAIN = r'''
import Foundation
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
func nn(_ s: String?) -> Any { if let s { return s }; return NSNull() }
var out: [String: Any] = [:]
let rels = input["rels"] as! [String]
out["sparkRel"] = (input["paths"] as! [String]).map { nn(PathRules.sparkRel($0)) }
out["rels"] = rels.map { r -> [Any] in
    [PathRules.layerOf(r), PathRules.showOf(r), PathRules.showLabel(r), PathRules.isShowFolder(r), PathRules.isTrackFolderRel(r)]
}
out["classify"] = (input["classify"] as! [[Any]]).map { c in
    PathRules.classifyShow(contentType: c[0] as? String, hasEventDates: c[1] as! Bool)
}
out["parent"] = ["summit", "series", "podcast", ""].map { PathRules.defaultParent($0) }
out["names"] = (input["names"] as! [String]).map { [PathRules.sanitize($0), PathRules.nameKey($0)] }
out["showName"] = (input["showName"] as! [[String: Any]]).map { c -> Any in
    nn(PathRules.showName(c["raw"] as! String, kind: c["kind"] as! String, taken: c["taken"] as! [String]))
}
out["resolveShow"] = (input["resolveShow"] as! [[String: Any]]).map { c -> String in
    PathRules.resolveShow(c["ref"] as! String, existing: Set(c["existing"] as! [String]))
}
out["disk"] = (input["disk"] as! [[String: Any]]).map { c -> [String: Any] in
    let files = c["files"] as! [String]
    return ["layered": PathRules.isLayered(paths: files), "track": PathRules.trackDirname(paths: files),
            "taken": PathRules.takenNames(showRels: c["rels"] as! [String],
                                          subscriptions: (c["subs"] as! [[String]]).map { (name: $0[0], folder: $0[1]) }).sorted()]
}
out["shelf"] = (input["dirs"] as! [String]).map { nn(PathRules.shelfKind($0)) }
out["pathPredicates"] = (input["paths"] as! [String]).map { p -> [Any] in
    [PathRules.isFeedArticle(p), PathRules.isTrackPath(p), nn(PathRules.showFolderPath(p))]
}
// 书架上找不到的两段写法：层名不能和节目名用空格连起来
out["newFolders"] = ["播客/Y", "会议/X", "信息/Z", "信息跟进/Z", "Y", "播客/a/b", "a/b", "播客/a:b"].map { r in
    [PathRules.newShowFolder(raw: r, contentType: "series", layered: true), PathRules.newShowFolder(raw: r, contentType: "series", layered: false)]
}
out["splitLayer"] = ["播客/Y", "Y", "播客", "x/播客"].map { r -> [Any] in let s = PathRules.splitLayer(r); return [nn(s.layer), s.name] }
out["trimNewest"] = [PathRules.trimNewest((0..<450).map { "id\($0)" }, keep: 400).first!, PathRules.trimNewest(["b", "a"], keep: 400)]
out["nameMax"] = PathRules.sanitize(String(repeating: "a", count: 130)).count
// 别名表
let tables = input["tables"] as! [Any]
out["moves"] = tables.map { raw -> [String: Any] in
    let m = VaultMoves.parse(raw)
    let probes = input["probes"] as! [String]
    return ["resolve": probes.map { m.resolve($0) }, "trashed": probes.map { m.isTrashed($0) },
            "ids": (input["ids"] as! [String]).map { m.resolveID($0) },
            "rewritten": (input["rewrittenCases"] as! [[String]]).map { m.rewrittenFrom($0[0], base: $0[1], currentSHA: $0[2]) },
            "empty": m.isEmpty, "prefixes": m.prefixes, "files": m.files, "trashedList": m.trashed,
            "renames": m.renames(of: probes, safe: { !$0.contains("..") }),
            "roundTrip": VaultMoves.parse(m.json) == m, "mergedFiles": VaultMoves().merged(with: m).files]
}
// 同步用的纯函数
if let c = input["sync"] as? [String: Any] {
    let m = VaultMoves.parse(c["table"])
    var r: [String: Any] = [:]
    r["renames"] = m.renames(of: c["known"] as! [String], safe: { !$0.contains("..") })
    let root = URL(fileURLWithPath: c["root"] as! String)
    var local = c["local"] as! [String: String]
    let carried = VaultMoves.carryFiles(c["carry"] as! [String: String], in: root, local: &local)
    r["carried"] = carried.sorted()
    r["local"] = local
    r["hold"] = (c["hold"] as! [[String: Any]]).map { h in
        VaultMoves.holdRemovals(gone: Set(h["gone"] as! [String]), carried: Set(h["carried"] as! [String]), localCount: h["local"] as! Int,
                                held: Set(h["held"] as! [String]), atOnce: h["atOnce"] as! Int)
    }
    var rec = PendingEdits.Record(content: "x", bases: [c["before"] as! String], editedAt: 1, taskIDs: ["t1"])
    rec.olderBlobs = ["old"]
    let plain = PendingEdits.Record(content: "y", bases: ["f" + String(repeating: "0", count: 63)], editedAt: 1, taskIDs: [])
    let xp = "Spark/播客/a16z Podcast/notes/x.md"
    let moved = VaultMoves.adopt([xp: rec, "Spark/播客/Z/p.md": plain, "Spark/播客/a16z Podcast/notes/y.md": plain],
                                 moved: [xp, "Spark/播客/Z/p.md"], rewritten: m.rewritten,
                                 treeSHA: { $0.hasSuffix("x.md") ? "blob-new" : "other" })
    let x = moved[xp]!
    r["adopt"] = ["bases": x.bases, "older": x.olderBlobs,
                  "plainSame": moved["Spark/播客/Z/p.md"] == plain && moved["Spark/播客/a16z Podcast/notes/y.md"] == plain]
    out["sync"] = r
}
print(String(data: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), encoding: .utf8)!)
'''

PATHS = ["Spark/会议/X/a.md", "Spark", "Spark/", "spark/x", "/Spark/播客/Y", "Other/x", "Spark\\信息\\z\\a.md",
         "Spark/信息/AI/20261101_A.md", "Spark/信息跟进/AI/20261101_A.md", "Spark/信息/简报/a.md", "Spark/信息/AI/AI.md",
         "Spark/Dwarkesh/notes/a.md", "Spark/剪藏/a.md", ""]

RELS = ["", "会议", "会议/X", "会议/X/notes/a.md", "会议/.hidden/a.md", "播客", "播客/Y", "播客/Y/speech/a.md", "信息", "信息/AI", "信息/AI/a.md",
        "信息/简报", "信息/简报/b.md", "信息/.x", "信息跟进/AI", "信息跟进/AI/a.md", "信息跟进/简报", "剪藏", "剪藏/a.md", "论文/a.md", "笔记/a.md",
        "Dwarkesh", "Dwarkesh/notes/a.md", ".tags.json", ".manifest.json", "a//b", "会议//X", "会议\\X", "简报", "播客/Y/Z/W"]

CLASSIFY = [["summit", False], ["series", True], [None, True], [None, False], ["podcast", True], ["", True], ["other", False]]

NAMES = ["a16z - Videos", "  a16z  ", "a:b*c", "...x", ".", "", "   ", "a" * 130, "中" * 125, "AB cd", "x　y", "Café",
         "Straße", "Ａ", "a/b\\c", "会议", "信息跟进"]

SHOW_NAME = [
    {"raw": "a16z - Videos", "kind": "podcast", "taken": ["a16z"]},                       # a16z Podcast
    {"raw": "a16z - Videos", "kind": "series", "taken": ["a16z", "a16z Podcast"]},        # a16z Podcast 2
    {"raw": "a16z - Videos", "kind": "podcast", "taken": ["A16Z", "a16z podcast", "a16z Podcast 2"]},   # 不分大小写：a16z Podcast 3
    {"raw": "a16z - Videos", "kind": "podcast", "taken": []},                             # a16z
    {"raw": "硅谷101 - Videos", "kind": "podcast", "taken": ["硅谷101"]},
    {"raw": "SemiAnalysis - Videos", "kind": "track", "taken": ["SemiAnalysis"]},         # track：SemiAnalysis 2
    {"raw": "SemiAnalysis - Videos", "kind": "summit", "taken": ["SemiAnalysis", "SemiAnalysis 2"]},
    {"raw": "Foo", "kind": "podcast", "taken": ["Foo"]},                                  # 原名没有 - Videos：原样
    {"raw": "Foo - videos", "kind": "podcast", "taken": ["Foo"]},                         # 大小写照原样比：不去
    {"raw": " - Videos", "kind": "podcast", "taken": []},                                 # 去掉后是空：原样
    {"raw": "播客", "kind": "podcast", "taken": []},                                       # 保留名：播客 2
    {"raw": "信息", "kind": "track", "taken": ["信息 2"]},
    {"raw": "会议 - Videos", "kind": "summit", "taken": []},                               # 去掉后是保留名但不在 taken：看 taken（保留名在 taken_names 里）
    {"raw": "会议 - Videos", "kind": "summit", "taken": ["会议", "播客", "信息"]},
    {"raw": "Café - Videos", "kind": "podcast", "taken": ["Café"]},             # NFD/NFC 算同一个
    {"raw": ("x" * 119) + " - Videos", "kind": "podcast", "taken": ["x" * 119]},          # 截短给后缀留位置
    {"raw": ("x" * 130) + " - Videos", "kind": "podcast", "taken": ["x" * 120]},
    {"raw": ("中" * 118) + " - Videos", "kind": "track", "taken": ["中" * 118]},
    {"raw": "A:B - Videos", "kind": "podcast", "taken": ["A B"]},                         # 清洗后比
    {"raw": "a - Videos", "kind": "podcast", "taken": ["a"] + [f"a Podcast {n}" for n in range(2, 1001)] + ["a Podcast"]},   # 接到 1000 还重名：报错
    {"raw": "a - Videos", "kind": "track", "taken": ["a"] + [f"a {n}" for n in range(2, 1000)]},   # 刚好 1000 空着：a 1000
]

RESOLVE = [
    {"ref": "播客/Y", "existing": ["播客/Y", "会议/X"]}, {"ref": "会议/X", "existing": ["播客/Y", "会议/X"]},
    {"ref": "Y", "existing": ["播客/Y", "会议/X"]}, {"ref": "X", "existing": ["播客/Y", "会议/X"]},
    {"ref": "Z", "existing": ["Z"]}, {"ref": "Z", "existing": ["播客/Z", "会议/Z", "Z"]},
    {"ref": "Z", "existing": ["会议/Z", "Z"]}, {"ref": "播客", "existing": ["播客"]}, {"ref": "信息/AI", "existing": ["信息/AI"]},
    {"ref": "播客/.h", "existing": ["播客/.h"]}, {"ref": "播客/Y/Z", "existing": ["播客/Y/Z"]}, {"ref": "", "existing": []},
    {"ref": "../Y", "existing": ["Y"]}, {"ref": "Y", "existing": []},
]

TABLE = {
    "version": 1, "moved_at": "2026-12-01",
    "prefixes": {"Spark/信息跟进/": "Spark/信息/", "Spark/a16z - Videos/": "Spark/播客/a16z Podcast/",
                 "Spark/Dwarkesh/": "Spark/播客/Dwarkesh/", "Spark/All-In Summit 2026/": "Spark/会议/All-In Summit 2026/",
                 "Spark/信息跟进/a16z/": "Spark/信息跟进/a16z/", "bad": "x/", "Spark/A/": "Spark/B/", "Spark/B/": "Spark/C/",
                 "Spark/Café/": "Spark/播客/Café/"},
    "trashed": ["Spark/a16z/", "bad", "Spark/a16z/"],
    "rewritten": {"Spark/播客/a16z Podcast/notes/x.md": {"before": ["a" * 64, "B" * 64, "short"], "after": "c" * 64},
                  "Spark/bad.md": {"before": [], "after": "c" * 64}, "Spark/bad2.md": {"before": ["a" * 64], "after": "zz"}},
}
TABLES = [TABLE, {}, None, "x", {"prefixes": []}, {"version": 1, "prefixes": {"Spark/x/": "Spark/y/"}, "trashed": ["Spark/t/"]}]

PROBES = ["Spark/信息跟进/a16z/x.md", "Spark/信息跟进", "Spark/信息跟进/", "Spark/a16z - Videos/notes/x.md", "Spark/a16z - Videos",
          "Spark/Dwarkesh/notes/a.md", "Spark/Dwarkesh", "Spark/Dwarkesh2/a.md", "Spark/A/x.md", "Spark/B/x.md", "Spark/剪藏/a.md",
          "Spark/a16z/1.md", "Spark/a16z", "Spark/Café/a.md", "Spark/Café/a.md", "Spark/x/a.md", "Spark/t/a.md", "", "Spark"]
# 带 files（docs/output目录整理方案.md §2.2、§4.1）的表：手机认 files，跟电脑 resolve_moved 一样换
# （精确对照先于前缀、files 和前缀之间可以链着换、最多 MAX_CHAIN 步、按 NFC 比；写法不合规的项丢掉）
_NFD_CAFE = unicodedata.normalize("NFD", "output/Café.md")
FILES_TABLE = {
    "version": 1,
    "prefixes": {"output/复盘/": "Spark/报告/复盘/", "Spark/信息/简报/": "Spark/报告/简报/",
                 "output/Scale/": "Spark/报告/洞察分析/20261018 S/Scale/"},
    "files": {"output/a.md": "Spark/报告/洞察分析/20260101 A/a.md",
              "output/复盘/r.md": "Spark/报告/复盘/x/r.md",                 # 精确对照先于前缀
              "output/c.md": "output/d.md", "output/d.md": "Spark/报告/洞察分析/d.md",   # 链着换
              "output/loop1.md": "output/loop2.md", "output/loop2.md": "output/loop1.md",   # 成环：换 MAX_CHAIN 步停下
              _NFD_CAFE: "Spark/报告/洞察分析/Café.md",                       # 键是 NFD：整理成 NFC
              "Spark/报告/复盘/s.md": "Spark/报告/复盘/s2.md",                # 先按前缀换，再按 files 换
              "/abs.md": "x.md", "output/dir/": "x.md", "output/same.md": "output/same.md", "output/../x.md": "y.md",
              "bad\\x.md": "y.md", "output/e.md": 3, "output/f.md": "", "output//g.md": "y.md"},
}
PROBES += ["output/a.md", "output/复盘/r.md", "output/复盘/s.md", "output/b.md", "output/c.md", "output/d.md", "output/loop1.md",
           "output/Café.md", _NFD_CAFE, "Spark/信息/简报/b.md", "Spark/信息/简报", "output/Scale/x/transcript.md", "output/Scale",
           "output/same.md", "output/e.md", "output/dir"]
ONLY_FILES = {"files": {"output/x.md": "Spark/报告/洞察分析/x.md"}}   # 只有 files 的表：不是空表
IDS = ["Spark/Dwarkesh#abc", "Spark/信息跟进/a16z#e1", "Spark/Other#1", "Spark/Dwarkesh/notes/a.md", "Spark/Dwarkesh#a#b", "plain", "#x"]
REWRITTEN = [["Spark/播客/a16z Podcast/notes/x.md", "a" * 64, "c" * 64], ["Spark/播客/a16z Podcast/notes/x.md", "b" * 64, "c" * 64],
             ["Spark/播客/a16z Podcast/notes/x.md", "a" * 64, "d" * 64], ["Spark/播客/a16z Podcast/notes/y.md", "a" * 64, "c" * 64],
             ["Spark/播客/a16z Podcast/notes/x.md", "", "c" * 64]]

DISKS = [
    {"files": [], "rels": [], "subs": []},
    {"files": ["Spark/Dwarkesh/a.md", "Spark/信息跟进/a/b.md"], "rels": ["Dwarkesh", "信息跟进/a"], "subs": [["a16z", "Spark/信息跟进/a16z"]]},
    {"files": ["Spark/播客/Y/a.md"], "rels": ["播客/Y"], "subs": []},
    {"files": ["Spark/会议/X/a.md", "Spark/信息/Z/a.md"], "rels": ["会议/X", "信息/Z", "Q", "播客"], "subs": [["Foo", ""], ["", "Spark/播客/Bar"]]},
    {"files": ["Spark/信息/Z/a.md", "Spark/信息跟进/W/a.md"], "rels": [], "subs": []},
    {"files": ["Spark/信息跟进/W/a.md", "Spark/播客/Y/a.md"], "rels": [], "subs": []},
    {"files": ["Spark/剪藏/a.md"], "rels": [], "subs": []},
]


DIRS = ["Spark", "Spark/", "Spark/Dwarkesh", "Spark/硅谷101", "Spark/信息跟进", "Spark/信息跟进/AI", "Spark/信息跟进/简报", "Spark/信息跟进/a/b",
        "Spark/剪藏", "Spark/论文", "Spark/笔记", "Spark/会议", "Spark/会议/X", "Spark/会议/X/notes", "Spark/播客", "Spark/播客/Y",
        "Spark/播客/.hidden", "Spark/信息", "Spark/信息/Z", "Spark/信息/简报", "Spark/.x", "Spark/Dwarkesh/notes", "output", "output/复盘", "Other/x",
        "Spark/剪藏/sub", "Spark/简报"]


def _old_shelf(d):
    """第 4 批以前 Library.build 的认法（老布局）：信息跟进下一层是订阅，Spark/ 下一层（不是信息跟进、剪藏、论文、笔记）是节目。"""
    track = "Spark/信息跟进/"
    top = "Spark/"
    if d.startswith(track) and "/" not in d[len(track):]:
        return "track"
    if d.startswith(top) and "/" not in d[len(top):] and d != "Spark/信息跟进" and d not in ("Spark/剪藏", "Spark/论文", "Spark/笔记"):
        return "legacy"
    return None


def _ps(n, start=0):
    return [f"p{i}" for i in range(start, start + n)]


@pytest.fixture(scope="module")
def swift(tmp_path_factory):
    probe = build("layout_ios", ["Spark/PathRules.swift", "Spark/VaultMoves.swift", "Spark/PendingEdits.swift"], MAIN)
    root = tmp_path_factory.mktemp("vault")
    for rel, body in {"Spark/信息跟进/a16z/a.md": "A", "Spark/信息跟进/a16z/b.md": "B", "Spark/Dwarkesh/.manifest.json": "{}",
                      "Spark/播客/Dwarkesh/.manifest.json": "NEWER"}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(body, encoding="utf-8")
    sync = {
        "table": TABLE, "known": SYNC_KNOWN, "root": str(root),
        "local": {"Spark/信息跟进/a16z/a.md": "sha-a", "Spark/信息跟进/a16z/b.md": "sha-b", "Spark/Dwarkesh/.manifest.json": "sha-m",
                  "Spark/播客/Dwarkesh/.manifest.json": "sha-new"},
        "carry": {"Spark/信息跟进/a16z/a.md": "Spark/信息/a16z/a.md", "Spark/信息跟进/a16z/b.md": "Spark/信息/a16z/b.md",
                  "Spark/Dwarkesh/.manifest.json": "Spark/播客/Dwarkesh/.manifest.json", "Spark/没有.md": "Spark/信息/没有.md"},
        "hold": [{"gone": _ps(300), "carried": [], "local": 1000, "held": [], "atOnce": 200},
                 {"gone": _ps(300), "carried": _ps(300), "local": 1000, "held": [], "atOnce": 200},
                 {"gone": _ps(300), "carried": _ps(250), "local": 1000, "held": [], "atOnce": 200},
                 {"gone": _ps(300), "carried": [], "local": 1000, "held": _ps(300), "atOnce": 200},
                 {"gone": _ps(2), "carried": [], "local": 5, "held": [], "atOnce": 200},
                 {"gone": _ps(1), "carried": [], "local": 100, "held": [], "atOnce": 200}],
        "before": "a" * 64}
    payload = {"sync": sync, "paths": PATHS, "rels": RELS, "classify": CLASSIFY, "names": NAMES, "showName": SHOW_NAME, "resolveShow": RESOLVE,
               "dirs": DIRS, "disk": DISKS, "tables": TABLES + [FILES_TABLE, ONLY_FILES],
               "probes": PROBES, "ids": IDS, "rewrittenCases": REWRITTEN}
    out = probe.run(payload)
    out["_root"] = str(root)
    return out


def _py_show_name(c):
    try:
        return layout.show_name(c["raw"], c["kind"], c["taken"])
    except ValueError:
        return None


def test_路径和层(swift):
    assert swift["sparkRel"] == [layout.spark_rel(p) for p in PATHS]
    for rel, got in zip(RELS, swift["rels"]):
        want = [layout.layer_of(rel), layout.show_of(rel), layout.show_label(rel), layout.is_show_folder(rel), layout.is_track_folder(rel)]
        assert got == want, rel


def test_种类和默认容器(swift):
    assert swift["classify"] == [layout.classify_show({"content_type": c[0], "event_dates": ["x"] if c[1] else None}) for c in CLASSIFY]
    assert swift["parent"] == [layout.default_parent(x) for x in ("summit", "series", "podcast", "")]


def test_清洗和比较键(swift):
    for name, got in zip(NAMES, swift["names"]):
        assert got == [filenames.sanitize_filename(name), layout.name_key(name)], name


def test_取名规则(swift):
    want = [_py_show_name(c) for c in SHOW_NAME]
    assert swift["showName"] == want
    # 题面里的例子
    assert swift["showName"][0] == "a16z Podcast" and swift["showName"][1] == "a16z Podcast 2"
    assert swift["showName"][19] is None and swift["showName"][20] == "a 1000"


def test_找已有节目(swift, tmp_path):
    for i, (c, got) in enumerate(zip(RESOLVE, swift["resolveShow"])):
        spark = tmp_path / f"s_{i}"
        spark.mkdir()
        for rel in c["existing"]:
            (spark / rel).mkdir(parents=True, exist_ok=True)
        assert got == layout.resolve_show(str(spark), c["ref"]), c


def test_读树里的布局(swift, tmp_path):
    for i, (c, got) in enumerate(zip(DISKS, swift["disk"])):
        spark = tmp_path / f"d{i}"
        spark.mkdir()
        for f in c["files"]:
            p = spark / f[len("Spark/"):]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x", encoding="utf-8")
        assert got["layered"] == layout.is_layered(str(spark)), c
        assert got["track"] == layout.track_dirname(str(spark)), c
        if c["rels"] or c["subs"]:
            for rel in c["rels"]:
                (spark / rel).mkdir(parents=True, exist_ok=True)
            subs = [{"name": n, "folder": f} for n, f in c["subs"]]
            # 「保险箱」是第 2 步只在电脑上加的保留名，手机 PathRules 第 4 步再加（docs/方案-保险箱.md §9）；加上之后去掉这个过滤
            want = sorted(n for n in layout.taken_names(str(spark), subs) if n != layout.VAULT_DIRNAME)
            assert [n for n in got["taken"] if n != layout.VAULT_DIRNAME] == want, c


def test_书架认文件夹_老布局跟以前一样(swift):
    got = dict(zip(DIRS, swift["shelf"]))
    for d in DIRS:
        if d in ("Spark", "Spark/", "Spark/会议", "Spark/播客", "Spark/信息", "Spark/.x"):
            continue    # 新保留名、容器、点开头的：以前会当成节目，现在不是（下面单独核对）
        if d.startswith(("Spark/会议/", "Spark/播客/", "Spark/信息/")):
            continue
        assert got[d] == _old_shelf(d), d


def test_书架认文件夹_新布局(swift):
    got = dict(zip(DIRS, swift["shelf"]))
    assert got["Spark/会议/X"] == "summit" and got["Spark/播客/Y"] == "series" and got["Spark/信息/Z"] == "track"
    assert got["Spark/信息/简报"] == "track" and got["Spark/信息跟进/简报"] == "track"   # 简报是信息目录下的一个「订阅」，书架照旧列
    for d in ("Spark/会议", "Spark/播客", "Spark/信息", "Spark/信息跟进", "Spark/会议/X/notes", "Spark/播客/.hidden", "Spark/.x", "Spark", "Spark/",
              "output", "Other/x", "Spark/剪藏", "Spark/论文", "Spark/笔记"):
        assert got[d] is None, d


SYNC_KNOWN = ["Spark/信息跟进/a16z/a.md", "Spark/a16z/1.md", "Spark/剪藏/a.md", "Spark/Dwarkesh/.manifest.json", "x/../y", ""]


def test_同步用的纯函数(swift):
    r = swift["sync"]
    table = vault_moves.normalize(TABLE)
    # 换的就是 resolve_moved 换出来、不一样、没进废纸篓的（Spark/a16z/ 进了废纸篓不换；写法不合规的不换）
    assert r["renames"] == {"Spark/信息跟进/a16z/a.md": "Spark/信息/a16z/a.md",
                            "Spark/Dwarkesh/.manifest.json": "Spark/播客/Dwarkesh/.manifest.json"}
    assert r["renames"]["Spark/信息跟进/a16z/a.md"] == vault_moves.resolve_moved(SYNC_KNOWN[0], table)
    # 复制：旧的不动；新路径下已经有文件的不盖；旧文件不在的不算；下载版本带过去（已有的不改）
    assert r["carried"] == ["Spark/Dwarkesh/.manifest.json", "Spark/信息跟进/a16z/a.md", "Spark/信息跟进/a16z/b.md"]
    assert r["local"]["Spark/信息/a16z/a.md"] == "sha-a" and r["local"]["Spark/信息/a16z/b.md"] == "sha-b"
    assert r["local"]["Spark/播客/Dwarkesh/.manifest.json"] == "sha-new" and "Spark/信息/没有.md" not in r["local"]
    assert r["local"]["Spark/信息跟进/a16z/a.md"] == "sha-a" and r["local"]["Spark/Dwarkesh/.manifest.json"] == "sha-m"   # 旧记录留着
    root = pathlib.Path(swift["_root"])
    assert (root / "Spark/信息跟进/a16z/a.md").read_text(encoding="utf-8") == "A" and (root / "Spark/信息/a16z/a.md").read_text(encoding="utf-8") == "A"
    assert (root / "Spark/播客/Dwarkesh/.manifest.json").read_text(encoding="utf-8") == "NEWER"
    assert not (root / "Spark/信息/没有.md").exists()
    # 保险：一次删很多先留着；搬家复制好的不算；上次也是这一批才放行；手机上文件很少时五分之一也算
    assert r["hold"] == [True, False, False, False, True, False]
    # 搬家时改写过的文件：起点是改写前那一版 → 再带上改写后的指纹；文件树里的版本记作更早的一版；别的记录不动
    assert r["adopt"]["bases"] == ["a" * 64, "c" * 64] and r["adopt"]["older"] == ["old", "blob-new"] and r["adopt"]["plainSame"]


def test_路径判断(swift):
    for p, got in zip(PATHS, swift["pathPredicates"]):
        rel = layout.spark_rel(p)
        show = layout.show_of(rel) if rel else ""
        parts = [x for x in p.replace("\\", "/").split("/") if x]
        assert got[1] == (len(parts) >= 2 and parts[0] == "Spark" and parts[1] in layout.TRACK_DIRNAMES), p
        if "\\" not in p:
            assert got[0] == clips.is_feed_article(p), p
        assert got[2] == (f"Spark/{show}" if show else None), p


def _nfc(s):
    return unicodedata.normalize("NFC", s)


def _py_renames(table):
    """VaultMoves.renames 的电脑端写法：换出来不一样、写法合规、没进废纸篓的。
    Swift 的字典把 NFC、NFD 两种写法当同一个键，这里两边的键都整理成 NFC 再比。"""
    out = {}
    for p in PROBES:
        n = vault_moves.resolve_moved(p, table)
        if p and n != p and ".." not in n and not vault_moves.trashed(p, table):
            out.setdefault(_nfc(p), _nfc(n))
    return out


def test_别名表对照(swift):
    for raw, got in zip(TABLES + [FILES_TABLE, ONLY_FILES], swift["moves"]):
        table = vault_moves.normalize(raw)
        assert got["resolve"] == [vault_moves.resolve_moved(p, table) for p in PROBES], raw
        assert got["trashed"] == [vault_moves.trashed(p, table) for p in PROBES], raw
        assert got["empty"] == vault_moves.is_empty(table)
        assert got["prefixes"] == table["prefixes"] and got["trashedList"] == table["trashed"]
        assert got["files"] == table["files"] and got["mergedFiles"] == table["files"], raw
        assert {_nfc(k): _nfc(v) for k, v in got["renames"].items()} == _py_renames(table), raw
        assert got["roundTrip"], raw
        want_ids = []
        for i in IDS:
            if "#" in i:
                folder, rest = i.split("#", 1)
                new = vault_moves.resolve_moved(folder, table)
                want_ids.append(i if new == folder else new + "#" + rest)
            else:
                want_ids.append(vault_moves.resolve_moved(i, table))
        assert got["ids"] == want_ids, raw
        assert got["rewritten"] == [vault_moves.rewritten_from(r, b, s, table) for r, b, s in REWRITTEN], raw


def test_别名表_files精确对照_手机和电脑一样(swift):
    # 手机认 files（第 4 批）：跟电脑 resolve_moved 逐条一样（上面 test_别名表对照 已经整表对过），这里再钉几条题面里的
    got = dict(zip(PROBES, swift["moves"][len(TABLES)]["resolve"]))
    table = vault_moves.normalize(FILES_TABLE)
    assert got["output/a.md"] == "Spark/报告/洞察分析/20260101 A/a.md"
    assert got["output/复盘/r.md"] == "Spark/报告/复盘/x/r.md"                 # 精确对照先于前缀
    assert got["output/复盘/s.md"] == "Spark/报告/复盘/s2.md"                  # 前缀换完接着按 files 换
    assert got["output/c.md"] == "Spark/报告/洞察分析/d.md"                    # files 链着换
    assert got["output/loop1.md"] == vault_moves.resolve_moved("output/loop1.md", table)   # 成环：换满 MAX_CHAIN 步停下
    assert got[_NFD_CAFE] == got["output/Café.md"] == "Spark/报告/洞察分析/Café.md"   # NFC、NFD 都认
    assert got["Spark/信息/简报/b.md"] == "Spark/报告/简报/b.md" and got["Spark/信息/简报"] == "Spark/报告/简报"
    assert got["output/b.md"] == "output/b.md" and got["output/same.md"] == "output/same.md"
    # 写法不合规的项丢掉（同 normalize）
    assert set(table["files"]) == {"output/a.md", "output/复盘/r.md", "output/c.md", "output/d.md", "output/loop1.md", "output/loop2.md",
                                   "output/Café.md", "Spark/报告/复盘/s.md"}
    # 只有 files 的表也不是空表
    assert not swift["moves"][len(TABLES) + 1]["empty"]


def test_新节目文件夹(swift):
    got = dict(zip(["播客/Y", "会议/X", "信息/Z", "信息跟进/Z", "Y", "播客/a/b", "a/b", "播客/a:b"], swift["newFolders"]))
    assert got["播客/Y"] == ["Spark/播客/Y", "Spark/Y"]
    assert got["会议/X"] == ["Spark/会议/X", "Spark/X"]
    assert got["信息/Z"] == ["Spark/播客/Z", "Spark/Z"]            # 信息层不放节目：新布局进 播客/
    assert got["信息跟进/Z"] == ["Spark/播客/Z", "Spark/Z"]
    assert got["Y"] == ["Spark/播客/Y", "Spark/Y"]
    assert got["播客/a/b"] == ["Spark/播客/b", "Spark/b"]            # 取最后一段
    assert got["a/b"] == ["Spark/播客/" + filenames.sanitize_filename("a/b"), "Spark/" + filenames.sanitize_filename("a/b")]
    assert got["播客/a:b"] == ["Spark/播客/a b", "Spark/a b"]
    for pair in got.values():
        assert not any(x.startswith(("Spark/播客 ", "Spark/会议 ", "Spark/信息 ")) for x in pair)
    assert swift["splitLayer"] == [["播客", "Y"], [None, "Y"], [None, "播客"], [None, "x/播客"]]


def test_清洗上限和已处理记录截断(swift):
    assert swift["nameMax"] == len(filenames.sanitize_filename("a" * 130)) == 120
    assert swift["trimNewest"] == ["id50", ["b", "a"]]            # 按先后留最新 400 个，不排序
