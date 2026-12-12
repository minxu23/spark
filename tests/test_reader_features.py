"""手机阅读页的功能开关（apps/mobile-ios/Spark/ReaderFeatures.swift）和功能表（apps/mobile-ios/阅读功能表.md）逐格一致。
用 swiftc 把开关文件单独编出来，每个种类打印一行开关，和表比对：加功能、改开关必须同时改表。"""

import json
import os
import re
import shutil
import subprocess

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "apps", "mobile-ios")
SRC = os.path.join(ROOT, "Spark", "ReaderFeatures.swift")
PLACE = os.path.join(ROOT, "Spark", "ReaderPlace.swift")
RULES = os.path.join(ROOT, "Spark", "PathRules.swift")
# isClipFormat 复用 AgentFileOps.feedFileBacked，探针要带上它和它的依赖
FILE_OPS = [os.path.join(ROOT, f) for f in ("Spark/AgentFileOps.swift", "Spark/AgentOps.swift", "Spark/AgentTools.swift",
            "Spark/OrganizeRules.swift", "Spark/RemarkOps.swift", "Spark/RemarkIndex.swift", "Shared/DocTime.swift")]
TABLE = os.path.join(ROOT, "阅读功能表.md")

MAIN = r'''
print((["种类"] + ReaderFeatures.columns.map { $0.0 } + ["链接叫法"]).joined(separator: "|"))
for k in ReaderKind.allCases {
    let f = ReaderFeatures.of(k)
    print(([k.label] + ReaderFeatures.columns.map { $0.1(f) } + [ReaderFeatures.linkCell(k)]).joined(separator: "|"))
}
'''


def _table():
    rows = []
    with open(TABLE, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line.startswith("|") or line.startswith("|---"):
                continue
            rows.append([c.strip() for c in line.strip("|").split("|")])
    return rows


@pytest.fixture(scope="module")
def probe(tmp_path_factory):
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    d = tmp_path_factory.mktemp("reader_features")
    main = d / "main.swift"
    main.write_text(MAIN, encoding="utf-8")
    exe = d / "probe"
    r = subprocess.run(["swiftc", "-o", str(exe), SRC, str(main)], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    out = subprocess.run([str(exe)], capture_output=True, text=True, timeout=30, check=True).stdout
    return [ln.split("|") for ln in out.strip().split("\n")]


def test_表头和开关一致(probe):
    assert _table()[0] == probe[0]


def test_功能表逐格一致(probe):
    table = {r[0]: r for r in _table()[1:]}
    got = {r[0]: r for r in probe[1:]}
    assert sorted(table) == sorted(got), "种类不一致"
    header = probe[0]
    diffs = [f"{kind} / {header[i]}：表里写「{table[kind][i]}」，代码是「{v}」"
             for kind, row in got.items() for i, v in enumerate(row) if i < len(table[kind]) and table[kind][i] != v]
    assert not diffs, "\n".join(diffs)
    assert all(len(table[k]) == len(header) for k in table), "有的行格子数不对"


def test_没有的都写了原因(probe):
    # 每个有「没有」的列，表下面都要有这一列的原因
    text = open(TABLE, encoding="utf-8").read()
    reasons = text.split("## 「没有」的原因", 1)[1]
    header = probe[0]
    for i, col in enumerate(header[1:-1], start=1):
        if any(r[i] == "没有" for r in probe[1:]):
            assert f"\n{col}\n" in reasons, f"「{col}」列有「没有」，表下面没写原因"


def test_阅读视图不直接看路径():
    # 路径判断只在 ReaderPlace 里调；阅读外壳和两个入口不直接调
    for name in ("ReaderShell.swift", "ReaderView.swift"):
        src = open(os.path.join(ROOT, "Spark", name), encoding="utf-8").read()
        for fn in ("Clips.isClip", "DocEdit.editable", "DocEdit.annotatable", "Jottings.isJotting", "Vault.canDelete"):
            assert fn not in src, f"{name} 里直接调了 {fn}"


# ---------------------------------------------------------------- 路径 → 种类 → 收窄后的开关
# 期望值按重构前（提交 8484fd9 的 ReaderView.swift）两个外壳的行为写：
#   文档（DocReaderView）：做笔记 = annotatable；星标 = isClip || annotatable；改名称 = editable；继续追问 = editable && !isClip；
#     删除 = canDelete；语言切换、翻译、重写摘要、图片、剪藏整理、原网页 = isClip；编辑随手记 = isJotting；没进电脑提示总有。
#   单集（ReaderView）：做笔记 = 文件读到了 && annotatable；星标、原文链接每个页签都有（信息里叫原网页）；
#     小结页签读到之前显示处理记录；整理稿有语言切换（原来在阅读设置里）和未译段数提示；要下载的稿子有流量确认；文字记录有说明条。
#   稍后再读：星标为有、而且路径能做笔记（不能做笔记的路径，比如隐藏文件夹、摘录.md，有星标没有稍后再读）。
# 只有允许的变化 b（单集各页签也显示「手机这版没进电脑」提示）在下面单独加上（B）。

CLIP_ALL = "做笔记,星标,稍后再读,改名称,删除,语言切换,翻译成中文,重写摘要,没进电脑提示,图片重下和删图,剪藏整理,相关推荐,原文链接"
CLIP_NO_NOTES = "星标,改名称,删除,语言切换,翻译成中文,重写摘要,没进电脑提示,剪藏整理,相关推荐,原文链接"   # 图片操作挂在笔记上，原来也没有
PAPER_ALL = CLIP_ALL + ",追问"            # 论文：开关和剪藏一样，多一个追问
PAPER_NO_NOTES = CLIP_NO_NOTES + ",追问"
PLAIN = "做笔记,星标,稍后再读,没进电脑提示"
B = ",没进电脑提示"   # 允许的变化 b

DOC_CASES = [
    ("Spark/剪藏/20261101_文章.md", "剪藏", CLIP_ALL, "原网页"),
    # 点开头的不算剪藏式文档（两端一致：core/clips.clip_folder、PathRules.clipFolderOf）
    ("Spark/剪藏/.隐藏.md", "总览页", "没进电脑提示", "—"),
    ("Spark/剪藏/摘录.md", "剪藏", CLIP_NO_NOTES, "原网页"),
    ("Spark/剪藏/索引.md", "总览页", "没进电脑提示", "—"),
    ("Spark/剪藏/子文件夹/x.md", "会议资料", PLAIN, "—"),
    ("Spark/笔记/20261101 想法.md", "随手记", "做笔记,星标,稍后再读,删除,编辑随手记,没进电脑提示", "—"),
    ("Spark/笔记/索引.md", "随手记", "删除,编辑随手记,没进电脑提示", "—"),
    ("Spark/笔记/摘录.md", "随手记", "删除,编辑随手记,没进电脑提示", "—"),
    ("Spark/笔记/笔记.md", "随手记", "删除,编辑随手记,没进电脑提示", "—"),
    ("output/复盘/复盘_阅读_20261026-20261102.md", "复盘", "做笔记,星标,稍后再读,改名称,删除,继续追问,没进电脑提示", "—"),
    ("output/复盘/旧的/复盘_阅读_20261001-20261008.md", "复盘", "做笔记,星标,稍后再读,改名称,继续追问,没进电脑提示", "—"),
    ("output/复盘/索引.md", "复盘", "改名称,删除,继续追问,没进电脑提示", "—"),
    ("output/技术洞察报告_AI_20261101.md", "报告", PLAIN, "—"),
    ("output/AI/技术洞察报告_AI_20261101.md", "报告", PLAIN, "—"),
    ("Spark/信息跟进/简报/20261101.md", "简报", PLAIN, "—"),
    ("Spark/Dwarkesh/Dwarkesh.md", "总览页", "没进电脑提示", "—"),
    ("Spark/某会议/议程资料.md", "会议资料", PLAIN, "—"),
    ("Spark/剪藏/x.txt", "总览页", "没进电脑提示", "—"),
    # 论文：剪藏式文档，开关和剪藏一样，多一个追问
    ("Spark/论文/20261101_论文.md", "论文", PAPER_ALL, "原网页"),
    ("Spark/论文/摘录.md", "论文", PAPER_NO_NOTES, "原网页"),
    ("Spark/论文/索引.md", "总览页", "没进电脑提示", "—"),
    ("Spark/论文/.隐藏.md", "总览页", "没进电脑提示", "—"),
    ("Spark/论文/子文件夹/x.md", "会议资料", PLAIN, "—"),
    ("Spark/论文集/x.md", "会议资料", PLAIN, "—"),
    ("output/复盘/x.pdf", "总览页", "没进电脑提示", "—"),
    # 信息文章当文档打开（没有处理记录行的零散文章）：照旧按简报认；能改名、删除的路径，简报这个种类本来没有这两项
    ("Spark/信息跟进/博客/20261101_文章.md", "简报", PLAIN, "—"),
    # 报告新布局 Spark/报告/（docs/output目录整理方案.md §2.4）：跟老位置同一套开关
    ("Spark/报告/复盘/复盘_阅读_20261026-20261102.md", "复盘", "做笔记,星标,稍后再读,改名称,删除,继续追问,没进电脑提示", "—"),
    ("Spark/报告/复盘/旧的/复盘_阅读_20261001-20261008.md", "复盘", "做笔记,星标,稍后再读,改名称,继续追问,没进电脑提示", "—"),
    ("Spark/报告/洞察分析/技术洞察报告_AI_20261101.md", "报告", PLAIN, "—"),
    ("Spark/报告/洞察分析/20261101 AI/技术洞察报告_AI_20261101.md", "报告", PLAIN, "—"),
    ("Spark/报告/洞察分析/20261018 S/Scale/x/transcript.md", "报告", PLAIN, "—"),
    ("Spark/报告/简报/简报_20261201.md", "简报", PLAIN, "—"),
    ("Spark/信息/简报/简报_20261201.md", "简报", PLAIN, "—"),
    ("Spark/报告/简报/.cache/x.md", "总览页", "没进电脑提示", "—"),
]

# (页签, 路径, 在信息里, 文件读到了, 种类, 开关, 链接叫法)
EP_CASES = [
    ("note", "Spark/Dwarkesh/notes/20261101 一期.md", False, False, "处理记录里的小结", "星标,稍后再读,处理记录小结,原文链接", "原视频"),
    ("note", "Spark/Dwarkesh/notes/20261101 一期.md", False, True, "单集小结", "做笔记,星标,稍后再读,小结过滤,相关推荐,原文链接" + B, "原视频"),
    ("note", None, False, False, "处理记录里的小结", "星标,稍后再读,处理记录小结,原文链接", "原视频"),
    ("speech", "Spark/Dwarkesh/speech/20261101_一期.md", False, True, "整理稿",
     "做笔记,星标,稍后再读,语言切换,流量下载确认,未译段数提示,原文链接" + B, "原视频"),
    ("transcript", "Spark/Dwarkesh/transcripts/20261101_一期.md", False, True, "文字记录",
     "做笔记,星标,稍后再读,流量下载确认,文字记录说明条,原文链接" + B, "原视频"),
    ("speech", "Spark/Dwarkesh/.speech/20261101_一期.md", False, True, "整理稿",
     "星标,语言切换,流量下载确认,未译段数提示,原文链接" + B, "原视频"),
    ("note", "Spark/信息跟进/频道/notes/20261101 一期.md", True, False, "处理记录里的小结", "星标,稍后再读,处理记录小结,原文链接", "原网页"),
    ("note", "Spark/信息跟进/频道/notes/20261101 一期.md", True, True, "单集小结", "做笔记,星标,稍后再读,小结过滤,相关推荐,原文链接" + B, "原网页"),
    ("speech", "Spark/信息跟进/频道/speech/20261101_一期.md", True, True, "整理稿",
     "做笔记,星标,稍后再读,语言切换,流量下载确认,未译段数提示,原文链接" + B, "原网页"),
    ("article", "Spark/信息跟进/博客/20261101_文章.md", True, True, "信息文章（原文）", "做笔记,星标,稍后再读,语言切换,流量下载确认,未译段数提示,相关推荐,原文链接" + B, "原网页"),
    # 信息文章：小结、原文两个页签是同一个文件的两节（第 5 项是 section）。小结页签读到「## 小结」之前显示处理记录里的
    ("note", "Spark/信息跟进/博客/20261101_文章.md", True, False, "summary", "处理记录里的小结", "星标,稍后再读,处理记录小结,原文链接", "原网页"),
    ("note", "Spark/信息跟进/博客/20261101_文章.md", True, True, "summary", "信息文章（小结）", "做笔记,星标,稍后再读,没进电脑提示,相关推荐,原文链接", "原网页"),
    ("article", "Spark/信息跟进/博客/20261101_文章.md", True, True, "original", "信息文章（原文）", "做笔记,星标,稍后再读,语言切换,流量下载确认,未译段数提示,相关推荐,原文链接" + B, "原网页"),
    ("article", "Spark/信息跟进/博客/20261101_文章.md", True, False, "original", "信息文章（原文）", "做笔记,星标,稍后再读,语言切换,流量下载确认,未译段数提示,相关推荐,原文链接" + B, "原网页"),
    # 剪藏写法的信息文章按剪藏排成一页（第 5~7 项是 section、single、clipFormat）：开关和剪藏一样，读没读到都一样
    ("article", "Spark/信息跟进/博客/20261101_文章.md", True, True, None, True, True, "剪藏", CLIP_ALL, "原网页"),
    ("article", "Spark/信息跟进/博客/20261101_文章.md", True, False, None, True, True, "剪藏", CLIP_ALL, "原网页"),
    # 排成一页以后读到的是旧写法：关掉翻译、重写摘要、剪藏整理、图片
    ("article", "Spark/信息跟进/博客/20261101_文章.md", True, True, None, True, False, "剪藏",
     "做笔记,星标,稍后再读,改名称,删除,语言切换,没进电脑提示,相关推荐,原文链接", "原网页"),
    # single 只认信息里的原文页签：别的页签、不在信息里的照旧
    ("note", "Spark/信息跟进/博客/20261101_文章.md", True, True, "summary", True, True, "信息文章（小结）", "做笔记,星标,稍后再读,没进电脑提示,相关推荐,原文链接", "原网页"),
    ("article", "Spark/Dwarkesh/transcripts/20261101_一期.md", False, True, None, True, True, "信息文章（原文）",
     "做笔记,星标,稍后再读,语言切换,流量下载确认,未译段数提示,相关推荐,原文链接" + B, "原网页"),
]

PLACE_MAIN = r"""
import Foundation
func line(_ p: ReaderPlace) -> String {
    let on = ReaderFeatures.columns.filter { $0.1(p.features) == "有" }.map { $0.0 }.joined(separator: ",")
    return [p.kind.label, on, p.features.link == .none ? "—" : p.features.link.label].joined(separator: "|")
}
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]
out["docs"] = (input["docs"] as! [String]).map { line(ReaderPlace.doc($0)) }
out["episodes"] = (input["episodes"] as! [[Any]]).map { c -> String in
    let path = c[1] as? String
    let section = (c[4] as? String).flatMap(ArticleSection.init(rawValue:))
    return line(ReaderPlace.episodeTab(ReaderTab(rawValue: c[0] as! String)!, path: path, inFeed: c[2] as! Bool, fileLoaded: c[3] as! Bool,
                                       section: section, single: c[5] as! Bool, clipFormat: c[6] as! Bool))
}
out["single"] = (input["single"] as! [[Any]]).map { c in
    ReaderPlace.singleArticle(notePath: c[0] as? String, speechPath: c[1] as? String, articlePath: c[2] as? String, inFeed: c[3] as! Bool,
                              text: c[4] as? String)
}
out["clipFormat"] = (input["clipFormat"] as! [String]).map(ReaderPlace.isClipFormat)
out["split"] = (input["split"] as! [[Any]]).map { c in
    ReaderPlace.splitsArticle(notePath: c[0] as? String, speechPath: c[1] as? String, articlePath: c[2] as? String, inFeed: c[3] as! Bool)
}
out["view"] = (input["view"] as! [[String: Any]]).map { c -> Any in
    let heads = (c["heads"] as! [[Any]]).map { (index: $0[0] as! Int, text: $0[1] as! String) }
    let v = ReaderPlace.sectionView(heads, count: c["count"] as! Int, section: ArticleSection(rawValue: c["section"] as! String)!)
    return [v.range.map { [$0.lowerBound, $0.upperBound] } ?? NSNull(), v.split] as [Any]
}
out["lead"] = (input["lead"] as! [String]).map { ReaderPlace.sectionLead($0) ?? NSNull() as Any }
out["sharing"] = (input["sharing"] as! [[String: Any]]).map { c -> [String] in
    let pages = (c["pages"] as! [[Any]]).map { (tab: ReaderTab(rawValue: $0[0] as! String)!, path: $0[1] as? String) }
    return ReaderPlace.tabsSharing(pages, ReaderTab(rawValue: c["tab"] as! String)!).map(\.rawValue)
}
out["sections"] = (input["sections"] as! [[String: Any]]).map { c -> Any in
    let heads = (c["heads"] as! [[Any]]).map { (index: $0[0] as! Int, text: $0[1] as! String) }
    guard let r = ReaderPlace.articleSections(heads, count: c["count"] as! Int) else { return NSNull() }
    return [r.summary.lowerBound, r.summary.upperBound, r.original.lowerBound, r.original.upperBound]
}
out["star"] = (input["star"] as! [[Any]]).map { ReaderPlace.starPath($0.map { $0 as? String }) ?? "-" }
out["paperDocs"] = (input["paperDocs"] as! [[String]]).map { line(ReaderPlace.doc($0[0], tab: ReaderTab(rawValue: $0[1])!)) }
out["clipDocs"] = (input["clipDocs"] as! [String]).map { line(ReaderPlace.doc($0, clipFormat: true)) }
out["paperTabs"] = (input["paperTabs"] as! [[Bool]]).map { c -> [String] in
    let t = ReaderPlace.paperTabs(pdfHere: c[0], fromPDF: c[1])
    return t.tabs.map(\.rawValue) + ["start:" + t.start.rawValue]
}
out["paperSections"] = (input["paperSections"] as! [[String: Any]]).map { c -> Any in
    let heads = (c["heads"] as! [[Any]]).map { (index: $0[0] as! Int, text: $0[1] as! String) }
    guard let r = ReaderPlace.paperSections(heads, count: c["count"] as! Int, followUp: c["followUp"] as! Bool) else { return NSNull() }
    return [r.guide.map { [$0.lowerBound, $0.upperBound] }, [r.body.lowerBound, r.body.upperBound]] as [Any]
}
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
"""

# 信息文章分不分两节：(小结文件, 整理稿, 原文文件, 在信息里) → 分不分
SPLIT_CASES = [
    ([None, None, "Spark/信息跟进/博客/a.md", True], True),
    (["Spark/信息跟进/频道/notes/a.md", None, "Spark/信息跟进/频道/a.md", True], False),   # 按节目流程处理的订阅
    ([None, "Spark/信息跟进/频道/speech/a.md", None, True], False),
    ([None, None, "Spark/信息跟进/博客/a.md", False], False),
    ([None, None, None, True], False),
]

CLIP_TEXT = "---\ntitle: \"a\"\n---\n\n# a\n\n## 摘要\n\n一句\n\n## 正文\n\n正文\n"
OLD_TEXT = "# a\n\n- 来源：x\n\n## 小结\n\n**一句**\n\n## 原文\n\n正文\n"

# 按剪藏排成一页：(小结文件, 整理稿, 原文文件, 在信息里, 手机上的文件) → 是不是
SINGLE_CASES = [
    ([None, None, "Spark/信息跟进/博客/a.md", True, CLIP_TEXT], True),
    ([None, None, "Spark/信息跟进/博客/a.md", True, None], True),        # 文件不在手机上：照剪藏下载
    ([None, None, "Spark/信息跟进/博客/a.md", True, OLD_TEXT], False),   # 旧写法：照旧两个页签
    (["Spark/信息跟进/频道/notes/a.md", None, "Spark/信息跟进/频道/a.md", True, CLIP_TEXT], False),   # 节目流程（视频）不动
    ([None, None, "Spark/信息跟进/博客/a.md", False, CLIP_TEXT], False),
    ([None, None, "Spark/信息跟进/简报/a.md", True, CLIP_TEXT], False),   # 简报不是信息文章
    ([None, None, "Spark/信息跟进/博客/sub/a.md", True, CLIP_TEXT], False),
]

# 剪藏写法：有文件头，文件头后面有「## 正文」
CLIP_FORMAT_CASES = [
    (CLIP_TEXT, True),
    (CLIP_TEXT.replace("\n", "\r\n"), True),
    (OLD_TEXT, False),
    ("---\nstarred: true\n---\n\n" + OLD_TEXT, False),   # 旧写法加了星标
    ("# a\n\n## 正文\n\n正文\n", False),                 # 没有文件头
    ("---\ntitle: a\n## 正文\n", False),                    # 文件头没合上
    # 同电脑 core/remarks.locate（有文件头且不是旧写法）：原文之后引用的「## 正文」骗不了它；没有「## 正文」的新写法也算
    ("---\ntitle: \"a\"\n---\n\n# a\n\n## 小结\n\n**一句**\n\n## 原文\n\n正文\n\n## 正文\n\n引用\n", False),
    ("---\ntitle: \"a\"\n---\n\n# a\n\n只有几行字\n", True),
]

# 两节的范围：(二级标题, 块数) → [小结起, 小结止, 原文起, 原文止] 或 None
SECTION_CASES = [
    ({"heads": [[0, "小结"], [4, "原文"]], "count": 9}, [1, 4, 5, 9]),
    ({"heads": [[2, "小结"], [5, "原文"], [7, "小结"]], "count": 9}, [3, 5, 6, 9]),   # 原文里又有「小结」：按第一个
    ({"heads": [[0, "原文"], [3, "小结"]], "count": 6}, None),                        # 顺序反了
    ({"heads": [[0, "小结"]], "count": 6}, None),                                     # 没有原文
    ({"heads": [[3, "原文"]], "count": 6}, None),                                     # 没有小结
    ({"heads": [[0, "小结"], [1, "原文"]], "count": 6}, None),                        # 小结是空的
    ({"heads": [[0, "小结"], [3, "原文"]], "count": 4}, None),                        # 原文是空的
    ({"heads": [[0, "小结"], [2, "原文"], [1, "原文"]], "count": 6}, [1, 2, 3, 6]),
]

# 按节截取：(二级标题, 块数, 页签) → [要排的块范围或 None, 分没分成两节]
VIEW_CASES = [
    ({"heads": [[0, "小结"], [4, "原文"]], "count": 9, "section": "summary"}, [[1, 4], True]),
    ({"heads": [[0, "小结"], [4, "原文"]], "count": 9, "section": "original"}, [[5, 9], True]),
    ({"heads": [[3, "原文"]], "count": 6, "section": "summary"}, [None, False]),       # 分不成：小结用处理记录里的
    ({"heads": [[3, "原文"]], "count": 6, "section": "original"}, [[0, 6], False]),    # 分不成：原文排整个文件
]

# 小结一节开头整行加粗的一句话总结
LEAD_CASES = [
    ("# 标\n\n## 小结\n\n**一句话总结。**\n\n- 要点\n\n## 原文\n\n正文\n", "一句话总结。"),
    ("## 小结\n\n- 要点\n\n## 原文\n\n正文\n", None),                       # 第一行不是整行加粗
    ("## 小结\n\n**加粗**和别的字\n\n## 原文\n", None),                        # 只是开头加粗
    ("## 小结\n\n**一句话**\n", None),                                        # 没有原文一节（分不成两节）
]

# 改了、放弃了、读到了都一起重排的页签
SHARING_CASES = [
    ({"pages": [["note", "a.md"], ["article", "a.md"]], "tab": "note"}, ["note", "article"]),
    ({"pages": [["note", "a.md"], ["article", "a.md"]], "tab": "article"}, ["note", "article"]),
    ({"pages": [["note", "n.md"], ["speech", "s.md"]], "tab": "speech"}, ["speech"]),
    ({"pages": [["note", None], ["article", "a.md"]], "tab": "note"}, ["note"]),
]

STAR_CASES = [
    ([None, "Spark/X/speech/20261101_a.md", None, None], "Spark/X/speech/20261101_a.md"),          # 简讯：记在整理稿上
    (["Spark/X/notes/a.md", "Spark/X/speech/a.md", "Spark/X/transcripts/a.md", None], "Spark/X/notes/a.md"),
    (["Spark/X/.notes/a.md", "Spark/X/speech/a.md", None, None], "Spark/X/speech/a.md"),          # 不能做笔记的跳过
    ([None, None, None, None], "-"),
]


# 论文的页签：(路径, 页签) → 种类、开关。PDF 页签不做笔记，导读、原文是论文
PAPER_DOC_CASES = [
    ("Spark/论文/20261101_论文.md", "guide", "论文", PAPER_ALL, "原网页"),
    ("Spark/论文/20261101_论文.md", "paperBody", "论文", PAPER_ALL, "原网页"),
    ("Spark/论文/20261101_论文.md", "pdf", "论文（PDF）", "星标,稍后再读,改名称,删除,追问,原文链接", "原网页"),
    ("Spark/论文/摘录.md", "pdf", "论文（PDF）", "星标,改名称,删除,追问,原文链接", "原网页"),   # 不能做笔记的路径没有稍后再读
    ("Spark/剪藏/20261101_文章.md", "pdf", "剪藏", CLIP_ALL, "原网页"),                            # 剪藏不认页签
]

# 当文档打开、手机上的文件是剪藏写法（clipFormat）：信息文章认成剪藏（同从信息列表打开的一页）；别的路径不受影响
CLIP_DOC_CASES = [
    ("Spark/信息跟进/博客/20261101_文章.md", "剪藏", CLIP_ALL, "原网页"),
    ("Spark/信息跟进/简报/20261101.md", "简报", PLAIN, "—"),
    ("Spark/信息跟进/博客/博客.md", "总览页", "没进电脑提示", "—"),
    ("Spark/某会议/议程资料.md", "会议资料", PLAIN, "—"),
    ("Spark/剪藏/20261101_文章.md", "剪藏", CLIP_ALL, "原网页"),
]

# 页签和默认页签：(本机有 PDF, 从 PDF 取字) → 页签 + 默认
PAPER_TAB_CASES = [
    ([True, True], ["guide", "paperBody", "pdf", "start:pdf"]),
    ([True, False], ["guide", "paperBody", "pdf", "start:guide"]),
    ([False, True], ["guide", "paperBody", "start:guide"]),
    ([False, False], ["guide", "paperBody", "start:guide"]),
]

# 两个文字页签的块：(二级标题, 块数, 有没有存进来的追问) → [[导读的几段范围], 原文范围] 或 None
PAPER_SECTION_CASES = [
    ({"heads": [[0, "摘要"], [3, "正文"]], "count": 9, "followUp": False}, [[[1, 3]], [4, 9]]),
    ({"heads": [[0, "摘要"], [3, "正文"], [7, "追问"]], "count": 10, "followUp": True}, [[[1, 3], [7, 10]], [4, 7]]),
    ({"heads": [[0, "摘要"], [3, "正文"], [5, "追问"], [7, "追问"]], "count": 10, "followUp": True}, [[[1, 3], [7, 10]], [4, 7]]),
    ({"heads": [[0, "摘要"], [3, "正文"], [5, "追问"]], "count": 10, "followUp": False}, [[[1, 3]], [4, 10]]),   # 文章自己的「追问」小标题
    ({"heads": [[3, "正文"]], "count": 9, "followUp": False}, None),                                           # 没有摘要
    ({"heads": [[0, "正文"], [3, "摘要"]], "count": 9, "followUp": False}, None),                              # 顺序反了
    ({"heads": [[0, "摘要"], [1, "正文"]], "count": 2, "followUp": False}, [[[1, 1]], [2, 2]]),
]


@pytest.fixture(scope="module")
def place_out(tmp_path_factory):
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    d = tmp_path_factory.mktemp("reader_place")
    main = d / "main.swift"
    main.write_text(PLACE_MAIN, encoding="utf-8")
    exe = d / "probe"
    r = subprocess.run(["swiftc", "-o", str(exe), RULES, SRC, PLACE, *FILE_OPS, str(main)], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    payload = {"docs": [c[0] for c in DOC_CASES],
               "episodes": [list(c[:4]) + ([c[4], c[5], c[6]] if len(c) == 10 else [c[4] if len(c) == 8 else None, False, True])
                            for c in EP_CASES],
               "single": [c[0] for c in SINGLE_CASES], "clipFormat": [c[0] for c in CLIP_FORMAT_CASES],
               "star": [c[0] for c in STAR_CASES], "split": [c[0] for c in SPLIT_CASES], "sections": [c[0] for c in SECTION_CASES],
               "view": [c[0] for c in VIEW_CASES], "lead": [c[0] for c in LEAD_CASES], "sharing": [c[0] for c in SHARING_CASES],
               "paperDocs": [[c[0], c[1]] for c in PAPER_DOC_CASES], "paperTabs": [c[0] for c in PAPER_TAB_CASES],
               "paperSections": [c[0] for c in PAPER_SECTION_CASES], "clipDocs": [c[0] for c in CLIP_DOC_CASES]}
    p = subprocess.run([str(exe)], input=json.dumps(payload), capture_output=True, text=True, timeout=30, check=True)
    return json.loads(p.stdout)


REMARK_KINDS = {"剪藏", "论文", "论文（PDF）", "信息文章（原文）", "信息文章（小结）", "单集小结", "处理记录里的小结", "整理稿", "文字记录"}


def _norm(on):
    return ",".join(sorted(x for x in on.split(",") if x))


def _check(cases, got, label):
    diffs = []
    for c, g in zip(cases, got):
        kind, on, link = g.split("|")
        # 备注（I1 加的开关）：这些种类有，期望值是按重构前写的，不含它，这里补上
        want = (c[-3], _norm(c[-2] + (",备注" if c[-3] in REMARK_KINDS else "")), c[-1])
        if (kind, _norm(on), link) != want:
            diffs.append(f"{label} {c[:4] if label == '单集' else c[0]}：期望 {want}，代码是 {(kind, _norm(on), link)}")
    assert len(got) == len(cases)
    assert not diffs, "\n".join(diffs)


def test_文档路径的种类和开关(place_out):
    _check(DOC_CASES, place_out["docs"], "文档")


def test_单集页签的种类和开关(place_out):
    _check(EP_CASES, place_out["episodes"], "单集")


def test_剪藏写法的信息文章当文档打开(place_out):
    _check(CLIP_DOC_CASES, place_out["clipDocs"], "文档")
    view = open(os.path.join(ROOT, "Spark", "ReaderView.swift"), encoding="utf-8").read()
    assert "return .doc(path(t) ?? \"\", tab: t, clipFormat: feedClip)" in view and "ReaderPlace.isClipFormat(text)" in view


def test_剪藏写法的信息文章排成一页(place_out):
    assert place_out["single"] == [c[1] for c in SINGLE_CASES]
    assert place_out["clipFormat"] == [c[1] for c in CLIP_FORMAT_CASES]


def test_排成一页的接线():
    # 入口按手机上的文件判断；外壳一打开就挂笔记、每次重读（同文档）；阅读位置不用以前分两节时的块号；删除交文章文件
    view = open(os.path.join(ROOT, "Spark", "ReaderView.swift"), encoding="utf-8").read()
    assert "articleText: episode.articlePath.flatMap { probe.text($0, vault) }" in view   # 按路径和版本戳只读一次
    assert "pages: [Page(tab: .article, path: p, single: true)]" in view
    assert "func positionTab(_ t: ReaderTab) -> ReaderTab { single(t) ? .doc : t }" in view
    shell = open(os.path.join(ROOT, "Spark", "ReaderShell.swift"), encoding="utf-8").read()
    assert "if input.docLike { attachNotes(tab) }" in shell and "await load(tab, again: input.docLike)" in shell
    assert shell.count("tab: positionTab(t)") == 2
    assert shell.count("deleting = input.deletable") == 2 and "deleting = input.doc" not in shell
    # 文件读到了（在手机上）才给删除：没在手机上的删了进不了手机废纸篓
    assert "private var showDelete: Bool { features.delete && loaded[tab] != nil }" in shell
    assert "if showDelete {" in shell and "} else if showDelete {" in shell
    assert "await vault.fetchMissingImages(path: path, text: text)" in shell
    assert 'Button("再试一次") { Task { await load(tab, allowCellular: true, again: true, reportErrors: true) } }' in shell


def test_信息文章分两节(place_out):
    assert place_out["split"] == [c[1] for c in SPLIT_CASES]
    assert place_out["sections"] == [c[1] for c in SECTION_CASES]


def test_信息文章按节截取_一句话总结_一起重排的页签(place_out):
    assert place_out["view"] == [c[1] for c in VIEW_CASES]
    assert place_out["lead"] == [c[1] for c in LEAD_CASES]
    assert place_out["sharing"] == [c[1] for c in SHARING_CASES]


def test_信息文章两个页签共用一份笔记():
    # 同一个文件只建一个 DocNotes，任一页签上改了两个页签都重排；文件读到时同一个文件的页签一起排
    src = open(os.path.join(ROOT, "Spark", "ReaderShell.swift"), encoding="utf-8").read()
    assert "notes.values.first(where: { $0.path == path })" in src
    # 读到文件、笔记改了、放弃手机这一版：三处都按 tabs(sharing:) 一起重排
    assert src.count("input.tabs(sharing: t)") >= 2 and "let tabs = input.tabs(sharing: t)" in src
    assert "private var current: DocNotes? { features.notes ? notes[tab] : nil }" in src
    view = open(os.path.join(ROOT, "Spark", "ReaderView.swift"), encoding="utf-8").read()
    assert "Page(tab: .note, path: e.articlePath, section: .summary)" in view


def test_论文的页签_默认页签_两节的范围(place_out):
    _check(PAPER_DOC_CASES, place_out["paperDocs"], "论文页签")
    assert place_out["paperTabs"] == [c[1] for c in PAPER_TAB_CASES]
    assert place_out["paperSections"] == [c[1] for c in PAPER_SECTION_CASES]


def test_论文页签的接线():
    # 文档入口按 PaperRead 判断 PDF 在不在、是不是从 PDF 取字；外壳按 startTab 开页、PDF 页签盖一层 PDFView
    view = open(os.path.join(ROOT, "Spark", "ReaderView.swift"), encoding="utf-8").read()
    assert "ReaderPlace.paperTabs(pdfHere: paper.pdf != nil, fromPDF: paper.fromPDF)" in view
    assert "PaperRead.pdfKey(text)" in view and "PaperRead.fromPDF(text)" in view
    shell = open(os.path.join(ROOT, "Spark", "ReaderShell.swift"), encoding="utf-8").read()
    assert "input.startTab ?? input.pages.first?.tab" in shell
    # PDF 页签打开过就一直留着那块 PDFView（切走只藏起来，页码不丢）；没打开过不建
    assert "if pdfShown, let url = input.pdfURL" in shell and "if new == .pdf { pdfShown = true }" in shell
    assert "save(PaperRead.appending(text, turns: turns), tab: t)" in shell   # 存进本文走阅读页的保存（DocNotes / saveEdited）


def test_单集星标记在哪份稿子上(place_out):
    assert place_out["star"] == [c[1] for c in STAR_CASES]


def test_路径常量和原来的地方一致():
    # PathRules 里的文件夹常量和各处原来的常量必须一样
    rules = open(RULES, encoding="utf-8").read()

    def const(src, name):
        m = re.search(r'static let %s = "([^"]*)"' % name, src)
        assert m, name
        return m.group(1)

    def read(*p):
        return open(os.path.join(ROOT, *p), encoding="utf-8").read()

    assert const(rules, "clipFolder") == const(read("Shared", "Clipper.swift"), "folder")
    assert const(rules, "clipIndexName") == const(read("Spark", "Clips.swift"), "indexName")
    assert const(rules, "jottingFolder") == const(read("Spark", "Jottings.swift"), "folder")
    lib = read("Spark", "Library.swift")
    for a, b in (("sparkDir", "sparkDir"), ("trackDir", "trackDir"), ("reportsDir", "reportsDir"), ("reviewsDir", "reviewsDir")):
        assert const(rules, a) == const(lib, b), a


def test_路径规则只有一处():
    # Clips.isClip、Jottings.isJotting、DocEdit.annotatable / editable、Vault.canDelete 都转到 PathRules
    def read(name):
        return open(os.path.join(ROOT, "Spark", name), encoding="utf-8").read()

    assert "static func isClip(_ path: String) -> Bool { PathRules.isClip(path) }" in read("Clips.swift")
    assert "static func isJotting(_ path: String) -> Bool { PathRules.isJotting(path) }" in read("Jottings.swift")
    assert "static func editable(_ path: String) -> Bool { PathRules.editable(path) }" in read("DocEdits.swift")
    assert "static func annotatable(_ path: String) -> Bool { PathRules.annotatable(path) }" in read("DocEdits.swift")
    assert "static func canDelete(_ path: String) -> Bool { PathRules.canDelete(path) }" in read("Vault.swift")
    assert "reviewsDir" not in read("ReaderPlace.swift").replace("PathRules.reviewsDir", "")
