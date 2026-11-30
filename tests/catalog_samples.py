"""core/catalog.py 的样例文件夹：输入（位置、处理记录、文件清单）和裁定后应有的结果。

整份是普通数据（只有 dict、list、str、int、float、bool、None），能原样转成 JSON，
以后手机 Library.swift 的对照测试读同一份。tests/test_catalog.py 逐个跑它。

每个样例：
- path：相对 Spark 目录的位置（决定 place 和文件夹名）；place：track / top / topic；
- manifest：.manifest.json 的内容，没有这个文件是 None；files：文件夹里的文件（相对这个文件夹）；
- texts（可以没有）：文件 → 文件开头的内容。没写的文件当作没有文件头（建到磁盘上时写一行不带标题、日期的正文）。
  describe 的文件头用 catalog.parse_header(texts[文件])；手机的对照测试同样先解析再喂；
- cases：对应 docs/认法对比.md 总表里的第几行；decisions：对应「补充裁定」的第几条；
- expect：kind、visible、count（shelf_count）、items（顺序就是书架上的顺序；每条 id、title、kind、files、date、short）、
  docs（顺序就是列表里的顺序；每篇 path、title、date）、unfiled。
"""

from __future__ import annotations


def _row(rid: str, rank: int, *, ok: bool = True, title: str = "", publish_date: str | None = None,
         duration: float | int | None = None, short: bool | None = None, source_type: str | None = None,
         **paths: object) -> dict:
    entry: dict = {"id": rid, "title": title}
    if publish_date is not None:
        entry["publish_date"] = publish_date
    if duration is not None:
        entry["duration"] = duration
    if short is not None:
        entry["short"] = short
    if source_type is not None:
        entry["source_type"] = source_type
    row: dict = {"rank": rank, "entry": entry, "ok": ok}
    row.update(paths)
    return row


def _item(rid: str, title: str, files: dict, date: str = "", *, kind: str = "episode", short: bool = False) -> dict:
    return {"id": rid, "title": title, "kind": kind, "files": files, "date": date, "short": short}


def _doc(path: str, title: str, date: str = "") -> dict:
    return {"path": path, "title": title, "date": date}


def _entries(*rows: dict) -> dict:
    return {r["entry"]["id"]: r for r in rows}


# ---------------------------------------------------------------- 会议

SUMMIT_TYPED = {
    "path": "SummitTyped", "place": "top", "cases": [1, 6, 7, 14, 19],
    "manifest": {"content_type": "summit", "entries": _entries(
        _row("s1", 1, title="主题演讲", publish_date="20261001", duration=1800,
             relative_path="transcripts/001_主题演讲.md", speech_relative_path="speech/001_主题演讲.md",
             note_relative_path="notes/001_主题演讲.md"),
        _row("s2", 2, title="短片", publish_date="20261002", duration=120, speech_relative_path="speech/002_短片.md"),
        _row("s3", 3, ok=False, title="失败场", publish_date="20261003", speech_relative_path="speech/003_失败场.md"),
        _row("s4", 4, title="缺文件场", publish_date="20261004", speech_relative_path="speech/004_缺文件场.md"),
    )},
    "files": ["SummitTyped.md", "附录.md", "transcripts/001_主题演讲.md", "speech/001_主题演讲.md",
              "notes/001_主题演讲.md", "speech/002_短片.md", "speech/003_失败场.md"],
    "expect": {
        "kind": "summit", "visible": True, "count": 3,   # 2 个议题 + 附录.md
        "items": [
            _item("s2", "短片", {"speech": "speech/002_短片.md"}, "2026-10-02", short=True),
            _item("s1", "主题演讲", {"note": "notes/001_主题演讲.md", "speech": "speech/001_主题演讲.md",
                                   "transcript": "transcripts/001_主题演讲.md"}, "2026-10-01"),
        ],
        "docs": [_doc("附录.md", "附录")], "unfiled": [],
    },
}

SUMMIT_NO_TYPE = {
    "path": "SummitNoType", "place": "top", "cases": [2],
    "manifest": {"entries": _entries(
        _row("a", 2, title="B 场", relative_path="transcripts/002_B.md"),
        _row("b", 1, title="A 场", relative_path="transcripts/001_A.md"),
    )},
    "files": ["transcripts/002_B.md", "transcripts/001_A.md"],
    "expect": {
        "kind": "summit", "visible": True, "count": 2,
        # 没有日期的按主文件名从小到大：001 在 002 前面
        "items": [_item("b", "A 场", {"transcript": "transcripts/001_A.md"}),
                  _item("a", "B 场", {"transcript": "transcripts/002_B.md"})],
        "docs": [], "unfiled": [],
    },
}

# ---------------------------------------------------------------- 播客

POD_SHOW = {
    "path": "PodShow", "place": "top", "cases": [3, 6, 7, 8, 9, 10, 11, 13, 16, 17],
    "manifest": {"content_type": "series", "entries": _entries(
        _row("p1", 1, title="第一期", publish_date="20261101", duration=3600,
             note_relative_path="notes/20261101_第一期.md", speech_relative_path="speech/20261101_第一期.md",
             relative_path="transcripts/20261101_第一期.md"),
        _row("p2", 2, title="第二期", duration=3000, note_relative_path="notes/20261102_第二期.md"),
        _row("p3", 3, title="无分隔", duration=3000, speech_relative_path="speech/20261120NoSep.md"),
        _row("p3b", 4, title="", duration=3000, speech_relative_path="speech/Plain Title.md"),
        _row("p4", 5, title="简讯一", publish_date="20261103", duration=40, short=True,
             speech_relative_path="speech/20261103_简讯一.md"),
        _row("p5", 6, title="两分钟", publish_date="20261104", duration=120,
             speech_relative_path="speech/20261104_两分钟.md"),
        _row("p5b", 7, title="三分钟半", publish_date="20261105", duration=180.5,
             speech_relative_path="speech/20261105_三分钟半.md"),
        _row("p6", 8, title="双语", publish_date="20261106", duration=3000,
             note_relative_path="notes/20261106_Bi.md", speech_relative_path="speech/20261106_Bi.md",
             speech_en_relative_path="speech/20261106_Bi_en.md"),
        _row("p7", 9, ok=False, title="失败", publish_date="20261107",
             note_relative_path="notes/20261107_失败.md", speech_relative_path="speech/20261107_失败.md"),
        _row("p8", 10, title="丢了", publish_date="20261108", speech_relative_path="speech/20261108_丢了.md"),
        _row("p9", 11, title="半缺", publish_date="20261109", duration=3000,
             note_relative_path="notes/20261109_半缺.md", speech_relative_path="speech/20261109_半缺.md"),
        _row("p10", 12, title="平铺", publish_date="20261010", duration=3000, relative_path="20261010_平铺.md"),
    )},
    "files": ["PodShow.md", "README.md", "节目介绍.md", "20261010_平铺.md",
              "notes/20261101_第一期.md", "speech/20261101_第一期.md", "transcripts/20261101_第一期.md",
              "notes/20261102_第二期.md", "speech/20261120NoSep.md", "speech/Plain Title.md",
              "speech/20261103_简讯一.md", "speech/20261104_两分钟.md", "speech/20261105_三分钟半.md",
              "notes/20261106_Bi.md", "speech/20261106_Bi.md", "speech/20261106_Bi_en.md",
              "notes/20261107_失败.md", "speech/20261107_失败.md", "notes/20261109_半缺.md",
              "notes/20261107 Stray Note.md"],
    "expect": {
        "kind": "series", "visible": True, "count": 11,   # 10 期 + 节目介绍.md；未归档不算
        "items": [
            _item("p3", "无分隔", {"speech": "speech/20261120NoSep.md"}, "2026-11-20"),
            _item("p9", "半缺", {"note": "notes/20261109_半缺.md"}, "2026-11-09"),
            _item("p6", "双语", {"note": "notes/20261106_Bi.md", "speech": "speech/20261106_Bi.md",
                               "speech_en": "speech/20261106_Bi_en.md"}, "2026-11-06"),
            _item("p5b", "三分钟半", {"speech": "speech/20261105_三分钟半.md"}, "2026-11-05"),
            _item("p5", "两分钟", {"speech": "speech/20261104_两分钟.md"}, "2026-11-04", short=True),
            _item("p4", "简讯一", {"speech": "speech/20261103_简讯一.md"}, "2026-11-03", short=True),
            _item("p2", "第二期", {"note": "notes/20261102_第二期.md"}, "2026-11-02"),
            _item("p1", "第一期", {"note": "notes/20261101_第一期.md", "speech": "speech/20261101_第一期.md",
                                "transcript": "transcripts/20261101_第一期.md"}, "2026-11-01"),
            _item("p10", "平铺", {"transcript": "20261010_平铺.md"}, "2026-10-10"),
            _item("p3b", "Plain Title", {"speech": "speech/Plain Title.md"}),
        ],
        "docs": [_doc("节目介绍.md", "节目介绍")], "unfiled": ["notes/20261107 Stray Note.md"],
    },
}

# ---------------------------------------------------------------- 信息订阅

CAST = {
    "path": "信息跟进/Cast", "place": "track", "cases": [4, 5, 6, 12, 15, 18, 20, 21],
    "manifest": {"entries": _entries(
        _row("c0", 1, title="一篇文章", publish_date="20261101", duration=0, source_type="rss",
             relative_path="20261101_一篇文章.md"),
        _row("c1", 2, title="播客一期", publish_date="20261102", duration=3600,
             note_relative_path="notes/20261102_播客.md", speech_relative_path="speech/20261102_播客.md",
             relative_path="transcripts/20261102_播客.md"),
        _row("c2", 3, title="短视频", publish_date="20261103", duration=50, short=True,
             speech_relative_path="speech/20261103_短视频.md"),
        _row("c4", 4, title="两分钟视频", publish_date="20261104", duration=120,
             relative_path="transcripts/20261104_两分钟.md"),
        _row("b3", 5, ok=False, title="失败文章", publish_date="20261015", source_type="rss",
             relative_path="20261015_失败文章.md"),
        {**_row("b5", 6, ok=False, title="删掉又回来", publish_date="20261020", source_type="rss",
                relative_path=""), "no_content": True, "deleted": True, "deleted_path": "20261020_删掉又回来.md"},
        {**_row("b6", 7, ok=False, title="进了废纸篓", publish_date="20261021", source_type="rss",
                relative_path=""), "no_content": True, "deleted": True, "deleted_path": "20261021_进了废纸篓.md"},
        {**_row("b7", 8, ok=True, title="标了删除", publish_date="20261022", source_type="rss",
                relative_path="20261022_标了删除.md"), "deleted": True},
    )},
    "files": ["Cast.md", "手写简报.md", "20261101_一篇文章.md", "notes/20261102_播客.md", "speech/20261102_播客.md",
              "transcripts/20261102_播客.md", "speech/20261103_短视频.md", "transcripts/20261104_两分钟.md",
              "20261015_失败文章.md", "20261020_删掉又回来.md", "20261022_标了删除.md"],
    "expect": {
        "kind": "track", "visible": True, "count": 5,   # 4 条 + 手写简报.md
        "items": [
            _item("c4", "两分钟视频", {"transcript": "transcripts/20261104_两分钟.md"}, "2026-11-04", short=True),
            _item("c2", "短视频", {"speech": "speech/20261103_短视频.md"}, "2026-11-03", short=True),
            _item("c1", "播客一期", {"note": "notes/20261102_播客.md", "speech": "speech/20261102_播客.md",
                                  "transcript": "transcripts/20261102_播客.md"}, "2026-11-02"),
            _item("c0", "一篇文章", {"article": "20261101_一篇文章.md"}, "2026-11-01", kind="article"),
        ],
        "docs": [_doc("手写简报.md", "手写简报")], "unfiled": [],
    },
}

BRIEFS = {
    "path": "信息跟进/简报", "place": "track", "cases": [26],
    "manifest": None,
    "files": ["20261030.md", "20261029.md"],
    "expect": {"kind": "track", "visible": True, "count": 2, "items": [],
               "docs": [_doc("20261030.md", "20261030", "2026-10-30"), _doc("20261029.md", "20261029", "2026-10-29")], "unfiled": []},
}

# ---------------------------------------------------------------- 没有处理记录、空处理记录

EMPTY_NO_MD = {
    "path": "EmptyM1", "place": "top", "cases": [23],
    "manifest": {"entries": {}}, "files": [],
    "expect": {"kind": "summit", "visible": False, "count": 0, "items": [], "docs": [], "unfiled": []},
}

EMPTY_ONE_MD = {
    "path": "EmptyM2", "place": "top", "cases": [24],
    "manifest": {"entries": {}}, "files": ["散文.md"],
    "expect": {"kind": "summit", "visible": True, "count": 1, "items": [], "docs": [_doc("散文.md", "散文")], "unfiled": []},
}

ONLY_SUMMARY = {
    "path": "OnlySum", "place": "top", "cases": [25],
    "manifest": None, "files": ["OnlySum.md"],
    "expect": {"kind": "other", "visible": False, "count": 0, "items": [], "docs": [], "unfiled": []},
}

LOOSE_DOCS = {
    "path": "LooseDocs", "place": "top", "cases": [],
    "manifest": None, "files": ["LooseDocs.md", "README.md", "笔记一.md", ".隐藏.md"],
    "expect": {"kind": "other", "visible": True, "count": 1, "items": [], "docs": [_doc("笔记一.md", "笔记一")], "unfiled": []},
}

NOTES_ONLY = {
    "path": "NotesOnly", "place": "top", "cases": [],
    "manifest": None, "files": ["notes/20261111 手写.md"],
    # 只有未归档：上书架，数是 0（未归档单独一栏，不计入）
    "expect": {"kind": "other", "visible": True, "count": 0, "items": [], "docs": [],
               "unfiled": ["notes/20261111 手写.md"]},
}

FAILED_WITH_DOC = {
    "path": "FailedWithDoc", "place": "top", "cases": [],
    "manifest": {"content_type": "series", "entries": _entries(
        _row("f1", 1, ok=False, title="没成", speech_relative_path="speech/20261101_没成.md"))},
    "files": ["FailedWithDoc.md", "说明.md", "speech/20261101_没成.md"],
    # 有处理记录、没有一行合格，另有散文档：上书架
    "expect": {"kind": "series", "visible": True, "count": 1, "items": [], "docs": [_doc("说明.md", "说明")], "unfiled": []},
}

ALL_FAILED = {
    "path": "AllFailed", "place": "top", "cases": [],
    "manifest": {"content_type": "series", "entries": _entries(
        _row("f1", 1, ok=False, title="没成", speech_relative_path="speech/20261101_没成.md"))},
    "files": ["AllFailed.md", "speech/20261101_没成.md"],
    "expect": {"kind": "series", "visible": False, "count": 0, "items": [], "docs": [], "unfiled": []},
}

# ---------------------------------------------------------------- 分组大会：同一场记在大会和专题两份处理记录里

BIG_CONF = {
    "path": "BigConf", "place": "top", "cases": [22],
    "manifest": {"content_type": "summit", "entries": _entries(
        _row("G1", 1, title="分组一场", publish_date="20261010", duration=1800,
             speech_relative_path="TopicX/speech/20261010_G1.md", note_relative_path="TopicX/notes/20261010_G1.md"))},
    "files": ["BigConf.md", "TopicX/TopicX.md", "TopicX/speech/20261010_G1.md", "TopicX/notes/20261010_G1.md"],
    "expect": {
        "kind": "summit", "visible": True, "count": 1,
        "items": [_item("G1", "分组一场", {"note": "TopicX/notes/20261010_G1.md",
                                         "speech": "TopicX/speech/20261010_G1.md"}, "2026-10-10")],
        "docs": [], "unfiled": [],
    },
}

TOPIC_X = {
    "path": "BigConf/TopicX", "place": "topic", "cases": [22],
    "manifest": {"content_type": "summit", "collection": {"conference_title": "BigConf", "group_title": "TopicX"},
                 "entries": _entries(
                     _row("G1", 1, title="分组一场", publish_date="20261010", duration=1800,
                          speech_relative_path="speech/20261010_G1.md", note_relative_path="notes/20261010_G1.md"))},
    "files": ["TopicX.md", "speech/20261010_G1.md", "notes/20261010_G1.md"],
    "expect": {
        "kind": "summit", "visible": False, "count": 1,
        "items": [_item("G1", "分组一场", {"note": "notes/20261010_G1.md", "speech": "speech/20261010_G1.md"},
                        "2026-10-10")],
        "docs": [], "unfiled": [],
    },
}

# ---------------------------------------------------------------- 文件名的 Unicode 写法：处理记录里是 NFC，磁盘上列出来是 NFD

UNICODE = {
    "path": "Unicode", "place": "top", "cases": [],
    "manifest": {"content_type": "series", "entries": _entries(
        _row("u1", 1, title="咖啡", publish_date="20261101", duration=3000, speech_relative_path="speech/café.md"))},
    "files": ["speech/café.md"],
    "expect": {"kind": "series", "visible": True, "count": 1,
               "items": [_item("u1", "咖啡", {"speech": "speech/café.md"}, "2026-11-01")],
               "docs": [], "unfiled": []},
}

# ---------------------------------------------------------------- 补充裁定 1：没有日期的文章用文件头的日期

FEED_UNDATED = {
    "path": "信息跟进/无日期订阅", "place": "track", "cases": [], "decisions": [1],
    "manifest": {"entries": _entries(
        _row("a1", 1, title="新写法", source_type="rss", relative_path="新写法.md"),
        _row("a2", 2, title="旧写法", source_type="rss", relative_path="旧写法.md"),
        _row("a3", 3, title="记录里有日期", publish_date="20260901", source_type="rss", relative_path="有日期.md"),
        _row("a4", 4, title="哪都没有", source_type="rss", relative_path="哪都没有.md"),
        _row("e1", 5, title="没日期的单集", duration=3000, speech_relative_path="speech/没日期的单集.md"),
    )},
    "files": ["无日期订阅.md", "新写法.md", "旧写法.md", "有日期.md", "哪都没有.md", "speech/没日期的单集.md"],
    "texts": {
        # 剪藏写法：--- 之间的 published（clipped 在它后面）
        "新写法.md": "---\ntitle: \"新写法\"\npublished: 2026-09-20\nclipped: 2026-09-22\n---\n\n# 新写法\n",
        # 没有文件头的旧写法：「- 收录时间：」一行
        "旧写法.md": "# 旧写法\n\n- 来源：某订阅\n- 收录时间：2026年09月24日\n- 原文链接：https://example.com/a\n",
        # 记录里有 publish_date：不看文件头
        "有日期.md": "---\npublished: 2026-01-01\n---\n\n# 有日期\n",
        "哪都没有.md": "# 哪都没有\n\n正文。\n",
        # 单集不看文件头
        "speech/没日期的单集.md": "---\n播出: 2026-09-30\n---\n\n# 没日期的单集\n",
    },
    "expect": {
        "kind": "track", "visible": True, "count": 5,
        "items": [
            _item("a2", "旧写法", {"article": "旧写法.md"}, "2026-09-24", kind="article"),
            _item("a1", "新写法", {"article": "新写法.md"}, "2026-09-20", kind="article"),
            _item("a3", "记录里有日期", {"article": "有日期.md"}, "2026-09-01", kind="article"),
            # 没有日期的排在最后，按主文件名：「哪」U+54EA 在「没」U+6CA1 前面
            _item("a4", "哪都没有", {"article": "哪都没有.md"}, kind="article"),
            _item("e1", "没日期的单集", {"speech": "speech/没日期的单集.md"}),
        ],
        "docs": [], "unfiled": [],
    },
}

# ---------------------------------------------------------------- 补充裁定 2：同一天的先后

def _at(row: dict, publish_at: str) -> dict:
    row["entry"]["publish_at"] = publish_at
    return row


SAME_DAY = {
    "path": "信息跟进/同日订阅", "place": "track", "cases": [], "decisions": [2],
    "manifest": {"entries": _entries(
        # publish_at 故意和处理顺序反着写（还有一个不带时差的）：排序不看它
        _at(_row("x", 1, title="B 第一个处理", publish_date="20261101", speech_relative_path="speech/x.md"),
            "2026-11-01T23:00:00"),
        _at(_row("y", 3, title="C 同批", publish_date="20261101", speech_relative_path="speech/y.md"),
            "2026-11-01T01:00:00+00:00"),
        _row("z", 3, title="A 同批", publish_date="20261101", speech_relative_path="speech/z.md"),
        _row("w", 2, title="Z 第二个处理", publish_date="20261101", speech_relative_path="speech/w.md"),
        _row("n", 0, title="前一天", publish_date="20261031", speech_relative_path="speech/n.md"),
        _row("m", 9, title="后一天", publish_date="20261102", speech_relative_path="speech/m.md"),
    )},
    "files": ["speech/x.md", "speech/y.md", "speech/z.md", "speech/w.md", "speech/n.md", "speech/m.md"],
    "expect": {
        "kind": "track", "visible": True, "count": 6,
        "items": [
            _item("m", "后一天", {"speech": "speech/m.md"}, "2026-11-02"),
            # 同一天：rank 大的在前；rank 一样（3）的按标题 A→Z
            _item("z", "A 同批", {"speech": "speech/z.md"}, "2026-11-01"),
            _item("y", "C 同批", {"speech": "speech/y.md"}, "2026-11-01"),
            _item("w", "Z 第二个处理", {"speech": "speech/w.md"}, "2026-11-01"),
            _item("x", "B 第一个处理", {"speech": "speech/x.md"}, "2026-11-01"),
            _item("n", "前一天", {"speech": "speech/n.md"}, "2026-10-31"),
        ],
        "docs": [], "unfiled": [],
    },
}

# 会议、播客不用补充裁定 2：同一天的先后照原来的阅读页（cf5917f 的 _episodes）。
SAME_DAY_TALKS = {
    "path": "SameDayTalks", "place": "top", "cases": [], "decisions": [2],
    "manifest": {"content_type": "summit", "entries": _entries(
        _row("s1", 1, title="Opening", publish_date="20261101", speech_relative_path="speech/001_Opening.md"),
        _row("s2", 2, title="Keynote B", publish_date="20261101", speech_relative_path="speech/002_Keynote B.md"),
        _row("s3", 2, title="Keynote A", publish_date="20261101", speech_relative_path="speech/003_Keynote A.md"),
        _at(_row("s4", 3, title="Panel", publish_date="20261101", speech_relative_path="speech/004_Panel.md"),
            "2026-11-01T09:00:00-08:00"),     # 17:00Z
        _at(_row("s5", 4, title="Fireside", publish_date="20261101", speech_relative_path="speech/005_Fireside.md"),
            "2026-11-01T23:30:00+08:00"),     # 15:30Z
        _at(_row("s6", 5, title="Naive", publish_date="20261101", speech_relative_path="speech/006_Naive.md"),
            "2026-11-01T23:00:00"),           # 不带时差：不算时刻
        _at(_row("s7", 6, title="Other Day", publish_date="20261101", speech_relative_path="speech/007_Other Day.md"),
            "2026-11-02T01:00:00+00:00"),     # 写着的那天和 publish_date 对不上：不算时刻
        _row("s8", 0, title="Day Before", publish_date="20261031", speech_relative_path="speech/008_Day Before.md"),
    )},
    "files": ["speech/001_Opening.md", "speech/002_Keynote B.md", "speech/003_Keynote A.md", "speech/004_Panel.md",
              "speech/005_Fireside.md", "speech/006_Naive.md", "speech/007_Other Day.md", "speech/008_Day Before.md"],
    "expect": {
        "kind": "summit", "visible": True, "count": 8,
        "items": [
            # 有时刻的在前，时刻晚的在前（按绝对时刻：17:00Z 晚于 15:30Z）
            _item("s4", "Panel", {"speech": "speech/004_Panel.md"}, "2026-11-01"),
            _item("s5", "Fireside", {"speech": "speech/005_Fireside.md"}, "2026-11-01"),
            # 只有日期的：rank 大的在前；rank 一样（2）的标题 Z→A
            _item("s7", "Other Day", {"speech": "speech/007_Other Day.md"}, "2026-11-01"),
            _item("s6", "Naive", {"speech": "speech/006_Naive.md"}, "2026-11-01"),
            _item("s2", "Keynote B", {"speech": "speech/002_Keynote B.md"}, "2026-11-01"),
            _item("s3", "Keynote A", {"speech": "speech/003_Keynote A.md"}, "2026-11-01"),
            _item("s1", "Opening", {"speech": "speech/001_Opening.md"}, "2026-11-01"),
            _item("s8", "Day Before", {"speech": "speech/008_Day Before.md"}, "2026-10-31"),
        ],
        "docs": [], "unfiled": [],
    },
}

# ---------------------------------------------------------------- 补充裁定 4：散文档的标题和日期

LOOSE_TITLES = {
    "path": "LooseTitles", "place": "top", "cases": [], "decisions": [4],
    "manifest": None,
    "files": ["LooseTitles.md", "20261105_带日期.md", "只有标题行.md", "头里有日期.md", "同日甲.md", "无名.md"],
    "texts": {
        # 文件名有日期：日期用文件名的，标题用文件头的 title
        "20261105_带日期.md": "---\ntitle: \"文件头标题\"\ndate: 2026-01-01\n---\n\n# 正文标题\n",
        # 没有文件头：标题用第一个「# 」（去掉 ** == ` 这些格式符号），没有日期
        "只有标题行.md": "# **第一行** 标题\n\n正文。\n",
        # 文件头没有 title：标题用「# 」；日期用文件头的 date
        "头里有日期.md": "---\ndate: 2026-10-01\n---\n\n# 头日期\n",
        "同日甲.md": "---\ntitle: 乙\n播出: 2026-10-01T08:00:00+08:00\n---\n",
        # 没写的「无名.md」：标题用文件名
    },
    "expect": {
        "kind": "other", "visible": True, "count": 5, "items": [],
        "docs": [
            _doc("20261105_带日期.md", "文件头标题", "2026-11-05"),
            # 同一天按标题：「乙」U+4E59 在「头」U+5934 前面
            _doc("同日甲.md", "乙", "2026-10-01"),
            _doc("头里有日期.md", "头日期", "2026-10-01"),
            # 没日期的排后面，按路径
            _doc("只有标题行.md", "第一行 标题"),
            _doc("无名.md", "无名"),
        ],
        "unfiled": [],
    },
}

SAMPLES: list[dict] = [SUMMIT_TYPED, SUMMIT_NO_TYPE, POD_SHOW, CAST, BRIEFS, EMPTY_NO_MD, EMPTY_ONE_MD,
                       ONLY_SUMMARY, LOOSE_DOCS, NOTES_ONLY, ALL_FAILED, FAILED_WITH_DOC, BIG_CONF, TOPIC_X, UNICODE,
                       FEED_UNDATED, SAME_DAY, SAME_DAY_TALKS, LOOSE_TITLES]

# 文件头里的日期写法（补充裁定 1、4，catalog.header_day）：写法 → 应得的日期
HEADER_DAYS: list[list[str]] = [
    ["2026-09-24", "2026-09-24"],
    ["2026-09-24T08:00:00+08:00", "2026-09-24"],
    ["2026-09-24T23:30:00-08:00", "2026-09-24"],   # 只取写着的那天，不换算时区
    ["2026-9-4", "2026-09-04"],
    ["\"2026-09-24\"", "2026-09-24"],
    ["2026年09月24日", "2026-09-24"],
    ["2026年9月4日，21:42（UTC+8）", "2026-09-04"],
    ["20260924", "2026-09-24"],
    ["2026-02-30", ""],
    ["2026年13月01日", ""],
    ["September 24, 2026", ""],
    ["", ""],
]

# 文件名日期（第 5 条）：文件名 → 应得的日期
FILE_DATES: list[list[str]] = [
    ["20261120_标题.md", "2026-11-20"],
    ["20261120 标题.md", "2026-11-20"],
    ["20261120NoSep.md", "2026-11-20"],
    ["20261120.md", "2026-11-20"],
    ["speech/20261120-标题.md", "2026-11-20"],
    ["20261301.md", ""],
    ["20260230_标题.md", ""],
    ["123456789 x.md", ""],
    ["202611201_标题.md", ""],
    ["001_开场.md", ""],
    ["标题 20261120.md", ""],
]

# 简讯（第 6 条）：entry → 应得的结果
SHORTS: list[list] = [
    [{"short": True, "duration": 3600, "source_type": "rss"}, True],
    [{"duration": 180.0}, True],
    [{"duration": 180}, True],
    [{"duration": 120.5}, True],
    [{"duration": 180.5}, False],
    [{"duration": 0}, False],
    [{}, False],
    [{"duration": None}, False],
    [{"duration": 120, "source_type": "rss"}, False],
    [{"duration": -5}, False],
    [{"duration": "abc"}, False],
]
