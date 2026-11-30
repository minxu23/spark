"""core/catalog.py 的样例文件夹：输入（位置、处理记录、文件清单）和裁定后应有的结果。

整份是普通数据（只有 dict、list、str、int、float、bool、None），能原样转成 JSON，
以后手机 Library.swift 的对照测试读同一份。tests/test_catalog.py 逐个跑它。

每个样例：
- path：相对 Spark 目录的位置（决定 place 和文件夹名）；place：track / top / topic；
- manifest：.manifest.json 的内容，没有这个文件是 None；files：文件夹里的文件（相对这个文件夹）；
- cases：对应 docs/认法对比.md 总表里的第几行；
- expect：kind、visible、count（shelf_count）、items（顺序就是书架上的顺序；每条 id、title、kind、files、date、short）、docs、unfiled。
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
        "docs": ["附录.md"], "unfiled": [],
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
        "docs": ["节目介绍.md"], "unfiled": ["notes/20261107 Stray Note.md"],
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
        "docs": ["手写简报.md"], "unfiled": [],
    },
}

BRIEFS = {
    "path": "信息跟进/简报", "place": "track", "cases": [26],
    "manifest": None,
    "files": ["20261030.md", "20261029.md"],
    "expect": {"kind": "track", "visible": True, "count": 2, "items": [],
               "docs": ["20261029.md", "20261030.md"], "unfiled": []},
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
    "expect": {"kind": "summit", "visible": True, "count": 1, "items": [], "docs": ["散文.md"], "unfiled": []},
}

ONLY_SUMMARY = {
    "path": "OnlySum", "place": "top", "cases": [25],
    "manifest": None, "files": ["OnlySum.md"],
    "expect": {"kind": "other", "visible": False, "count": 0, "items": [], "docs": [], "unfiled": []},
}

LOOSE_DOCS = {
    "path": "LooseDocs", "place": "top", "cases": [],
    "manifest": None, "files": ["LooseDocs.md", "README.md", "笔记一.md", ".隐藏.md"],
    "expect": {"kind": "other", "visible": True, "count": 1, "items": [], "docs": ["笔记一.md"], "unfiled": []},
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
    "expect": {"kind": "series", "visible": True, "count": 1, "items": [], "docs": ["说明.md"], "unfiled": []},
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

SAMPLES: list[dict] = [SUMMIT_TYPED, SUMMIT_NO_TYPE, POD_SHOW, CAST, BRIEFS, EMPTY_NO_MD, EMPTY_ONE_MD,
                       ONLY_SUMMARY, LOOSE_DOCS, NOTES_ONLY, ALL_FAILED, FAILED_WITH_DOC, BIG_CONF, TOPIC_X, UNICODE]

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
