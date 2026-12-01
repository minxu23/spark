"""output/ 整理第 4 批：手机 PathRules 的「报告」一节（apps/mobile-ios/Spark/PathRules.swift）对电脑 core/output_layout.py 的
python↔swift 对照（docs/output目录整理方案.md §2.4、§4.3、§5.2）。
swiftc 把 PathRules.swift 单独编出来，喂同一张表，结果必须一样。新老判断按第 2 批的规则：有 Spark/报告/.layout 才是新布局
（这条在这里直接写期望值，不对电脑端现在的实现）。不碰真库和 ~/.spark，不联网。
"""
import datetime as dt
import os
import sys
import unicodedata

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from swift_probe import build, needs_swiftc  # noqa: E402

from core import layout, output_layout as ol  # noqa: E402

pytestmark = [needs_swiftc]

MAIN = r'''
import Foundation
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
func nn(_ s: String?) -> Any { if let s { return s }; return NSNull() }
var out: [String: Any] = [:]
out["kinds"] = (input["rels"] as! [String]).map { r -> [Any] in
    [PathRules.reportKind(r), PathRules.isBrief(r), PathRules.isReport(r), PathRules.isReportsPath(r)]
}
out["folder"] = (input["folder"] as! [[String: Any]]).map { c -> Any in
    nn(PathRules.reportFolderName(date: c["date"] as! String, topic: c["topic"] as! String, taken: c["taken"] as! [String]))
}
out["clean"] = (input["topics"] as! [String]).map { nn(PathRules.cleanReportTopic($0)) }
out["layout"] = (input["trees"] as! [[String]]).map { t -> [Any] in
    let s = Set(t)
    let new = PathRules.isNewReportsLayout { s.contains($0) }
    return [new, PathRules.reportsRoot(newLayout: new), PathRules.insightRoot(newLayout: new), PathRules.reviewDir(newLayout: new),
            PathRules.briefDir(newLayout: new, trackDirname: PathRules.trackDirname(paths: t))]
}
let shelf = input["shelf"] as! [String]
out["shelf"] = shelf.map { p -> [Any] in
    [PathRules.isShelfReport(p), PathRules.isShelfReview(p), PathRules.isOwnReport(p), PathRules.canDelete(p), PathRules.isReview(p),
     PathRules.editable(p)]
}
out["folders"] = PathRules.reportFolders(paths: shelf)
out["consts"] = [PathRules.legacyReportsDirName, PathRules.reportsDirName, PathRules.insightDirName, PathRules.briefDirName,
                 PathRules.reviewDirName, PathRules.reportsRel, PathRules.reportsLayoutMarker]
out["reserved"] = PathRules.reservedNames.contains("报告")
print(String(data: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), encoding: .utf8)!)
'''

NFD = lambda s: unicodedata.normalize("NFD", s)  # noqa: E731

RELS = [
    "Spark/报告/简报/简报_20261201.md", "Spark/信息/简报/简报_20261201.md", "Spark/信息跟进/简报/简报_20261201.md",
    "Spark/报告/简报/.cache/llm/x.json", "Spark/信息/简报", "Spark/报告/简报", "Spark/信息/AI/a.md",
    "Spark/报告/复盘/r.md", "output/复盘/r.md", "output/复盘", "Spark/报告/复盘/旧的/r.md",
    "Spark/报告/洞察分析/a.md", "Spark/报告/洞察分析/20261015 主题/a.deck.html", "Spark/报告/洞察分析",
    "Spark/报告/洞察分析/20261018 S/Scale/x/transcript.md",
    "Spark/报告/别的/a.md", "Spark/报告/a.md", "Spark/报告", "Spark/报告/.cleanup.json", "Spark/报告/.layout",
    "output/技术洞察报告_x_20260913.md", "output/Scale Across Discussion at 2026 OCP Summit/x/transcript.md",
    "output/.cleanup.json", "output/.organization-backups/a.md", "output", "Spark/会议/X/notes/a.md", "outputs/a.md",
    "Spark/报告x/a.md", "", "Spark", "/output/a.md", "output//a.md", "Spark\\报告\\简报\\a.md",
    NFD("Spark/报告/洞察分析/Café/a.md"), NFD("Spark/报告/简报/Café.md"), "Spark/信息/简报/.x/a.md",
]

FOLDER = [
    {"date": "20261015", "topic": "具身智能对芯片的需求画像", "taken": []},
    {"date": "20261018", "topic": "跨园区AI训练的scale across工程路线", "taken": []},
    {"date": "20260101", "topic": "  a/b:c?  ", "taken": []},
    {"date": "20260101", "topic": "..主题..", "taken": []},
    {"date": "20260101", "topic": "a\x01b\tc", "taken": []},
    {"date": "20260101", "topic": "　主题　", "taken": []},
    {"date": "20260101", "topic": "", "taken": []},
    {"date": "20260101", "topic": " . ", "taken": []},
    {"date": "2026010", "topic": "x", "taken": []},
    {"date": "20260230", "topic": "x", "taken": []},
    {"date": "20240229", "topic": "x", "taken": []},
    {"date": "20230229", "topic": "x", "taken": []},
    {"date": "2026-01-01", "topic": "x", "taken": []},
    {"date": " 20260101 ", "topic": "x", "taken": []},
    {"date": "00000101", "topic": "x", "taken": []},
    {"date": "20261301", "topic": "x", "taken": []},
    {"date": "20260101", "topic": "主题", "taken": ["20260101 主题"]},
    {"date": "20260101", "topic": "Topic", "taken": ["20260101 TOPIC", "20260101 topic 2"]},
    {"date": "20260101", "topic": "Café", "taken": [NFD("20260101 Café")]},
    {"date": "20260101", "topic": "中" * 60, "taken": []},
    {"date": "20260101", "topic": "中" * 60, "taken": ["20260101 " + "中" * 47]},
    {"date": "20260101", "topic": "a" * 200, "taken": ["20260101 " + "a" * 141]},
    {"date": "20260101", "topic": "x" * 140 + " .y", "taken": []},
    {"date": "20260101", "topic": "x", "taken": ["20260101 x"] + [f"20260101 x {n}" for n in range(2, 1001)]},
    {"date": "20260101", "topic": "x", "taken": ["20260101 x"] + [f"20260101 x {n}" for n in range(2, 1000)]},
]

TOPICS = ["主题", "  a/b  ", "...", "", "a<b>c", "x\x7fy", "\x1fz\x1f", NFD("Café")]

TREES = [
    [],                                                                       # 什么都没有：老布局，信息跟进
    ["output/a.md", "Spark/信息/简报/a.md"],                                    # 老布局（现在的真库）
    ["output/a.md", "Spark/报告/洞察分析/a.md", "Spark/信息/AI/a.md"],          # Spark/报告/ 有文件但没有记号：照旧老布局
    ["Spark/报告/.layoutx", "Spark/报告/x/.layout", "Spark/会议/X/a.md"],       # 名字差一点的不算
    ["Spark/报告/.layout", "Spark/信息/AI/a.md"],                               # 有记号：新布局
    ["Spark/报告/.layout"],
]
# 期望（第 2 批的规则：Spark/报告/.layout 在才是新布局）
TREES_WANT = [
    [False, "output", "output", "output/复盘", "Spark/信息跟进/简报"],
    [False, "output", "output", "output/复盘", "Spark/信息/简报"],
    [False, "output", "output", "output/复盘", "Spark/信息/简报"],
    [False, "output", "output", "output/复盘", "Spark/信息/简报"],
    [True, "Spark/报告", "Spark/报告/洞察分析", "Spark/报告/复盘", "Spark/报告/简报"],
    [True, "Spark/报告", "Spark/报告/洞察分析", "Spark/报告/复盘", "Spark/报告/简报"],
]

# (路径, 书架报告, 书架复盘, 不当材料, 能删, 复盘, 能改名)
SHELF = [
    # 老布局：跟原来的 Library.build 一样
    ("output/技术洞察报告_AI_20261101.md", True, False, True, False, False, False),
    ("output/Jeff Dean 讲座.md", True, False, True, False, False, False),
    ("output/AI/技术洞察报告_AI_20261101.md", True, False, True, False, False, False),
    ("output/AI/综述_AI_20261101.md", False, False, True, False, False, False),
    ("output/Scale Across Discussion at 2026 OCP Summit/x/transcript.md", False, False, True, False, False, False),
    ("output/.organization-backups/技术洞察报告_x.md", False, False, True, False, False, False),
    ("output/复盘/复盘_阅读_20261026-20261102.md", False, True, True, True, True, True),
    ("output/复盘/旧的/r.md", False, False, True, False, True, True),
    ("output/x.pptx", False, False, True, False, False, False),
    # 新布局
    ("Spark/报告/洞察分析/技术洞察报告_具身_20261015.md", True, False, True, False, False, False),
    ("Spark/报告/洞察分析/20260916 数据中心供电/CTO简报_欧洲数据中心供电_20260916.md", True, False, True, False, False, False),
    ("Spark/报告/洞察分析/20260904 计算终端AI通信趋势/综述_计算终端AI通信趋势_20260904.md", True, False, True, False, False, False),
    ("Spark/报告/洞察分析/20261018 跨园区/Scale Across Discussion at 2026 OCP Summit/x/transcript.md", False, False, True, False, False, False),
    ("Spark/报告/洞察分析/20261018 跨园区/来源/a.md", False, False, True, False, False, False),
    ("Spark/报告/洞察分析/20261015 主题/x.deck.html", False, False, True, False, False, False),
    ("Spark/报告/洞察分析/.hidden/a.md", False, False, True, False, False, False),
    ("Spark/报告/洞察分析/.a.md", False, False, True, False, False, False),
    ("Spark/报告/复盘/复盘_阅读_20261026-20261102.md", False, True, True, True, True, True),
    ("Spark/报告/复盘/旧的/r.md", False, False, True, False, True, True),
    ("Spark/报告/简报/简报_20261201.md", False, False, False, False, False, False),
    ("Spark/报告/简报/.cache/llm/x.md", False, False, True, False, False, False),
    ("Spark/报告/a.md", False, False, True, False, False, False),
    ("Spark/报告/.cleanup.json", False, False, True, False, False, False),
    # 不是报告
    ("Spark/信息/简报/简报_20261201.md", False, False, False, False, False, False),
    ("Spark/会议/X/notes/a.md", False, False, False, False, False, False),
    ("Spark/报告x/a.md", False, False, False, False, False, False),
    ("outputs/a.md", False, False, False, False, False, False),
]


@pytest.fixture(scope="module")
def swift():
    probe = build("output_layout_ios", ["Spark/PathRules.swift"], MAIN)
    return probe.run({"rels": RELS, "folder": FOLDER, "topics": TOPICS, "trees": TREES, "shelf": [c[0] for c in SHELF]})


def _py_folder(c):
    try:
        return ol.folder_name(c["date"], c["topic"], c["taken"])
    except ValueError:
        return None


def _py_clean(t):
    try:
        return ol.clean_topic(t)
    except ValueError:
        return None


def test_常量和电脑端一致(swift):
    assert swift["consts"] == [ol.LEGACY_REPORTS_DIRNAME, ol.REPORTS_DIR, ol.INSIGHT_DIR, ol.BRIEF_DIR, ol.REVIEW_DIR, ol.REPORTS_REL,
                               ol.REPORTS_REL + "/.layout"]
    assert swift["reserved"] and ol.REPORTS_DIR in layout.RESERVED_NAMES


def test_路径分类_两种布局(swift):
    for rel, got in zip(RELS, swift["kinds"]):
        assert got == [ol.report_kind(rel), ol.is_brief(rel), ol.is_report(rel), ol.is_reports_path(rel)], rel


def test_报告文件夹名(swift):
    for c, got in zip(FOLDER, swift["folder"]):
        assert got == _py_folder(c), c
    # 题面里的例子
    assert swift["folder"][0] == "20261015 具身智能对芯片的需求画像"
    assert swift["folder"][16] == "20260101 主题 2" and swift["folder"][17] == "20260101 Topic 3"
    assert swift["folder"][23] is None and swift["folder"][24] == "20260101 x 1000"
    assert all(len(n.encode("utf-8")) <= ol.FOLDER_MAX_BYTES for n in swift["folder"] if n)
    assert ol.folder_name(dt.date(2026, 10, 15), "具身智能对芯片的需求画像") == swift["folder"][0]


def test_主题清洗(swift):
    assert swift["clean"] == [_py_clean(t) for t in TOPICS]


def test_新老判断只看记号(swift):
    assert swift["layout"] == TREES_WANT


def test_书架列哪些_来源副本不算报告(swift):
    for c, got in zip(SHELF, swift["shelf"]):
        assert got == list(c[1:]), c[0]
    # 列出来的报告、复盘都是电脑端认的报告（insight / review）
    for c, got in zip(SHELF, swift["shelf"]):
        if got[0]:
            assert ol.report_kind(c[0]) == "insight", c[0]
        if got[1]:
            assert ol.report_kind(c[0]) == "review", c[0]
        if c[0].startswith(("output/", "Spark/报告/")) and not got[2]:
            assert ol.is_brief(c[0]), c[0]   # 新布局下只有简报还当材料


def test_已有的报告文件夹名(swift):
    assert swift["folders"] == sorted({"20260916 数据中心供电", "20260904 计算终端AI通信趋势", "20261018 跨园区", "20261015 主题", ".hidden"})
