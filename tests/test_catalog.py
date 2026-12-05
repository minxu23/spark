"""core/catalog.py：从处理记录认出文件夹里有什么，按 docs/认法对比.md 末尾「裁定」的 12 条和「补充裁定」的 6 条。

样例在 tests/catalog_samples.py（以后手机的对照测试读同一份）。每个样例跑两遍：直接喂普通数据给 describe，
和在 tmp_path 里建出文件夹再 scan。下面每条裁定另有按编号命名的测试，钉住那一条的结果。
补充裁定 3、5、6 落在阅读页、标签、搜索上，测试在 tests/test_reader_catalog.py。"""

import ast
import builtins
import dataclasses
import json
import os
import re
import subprocess
import sys

import pytest

from core import catalog
from tests.catalog_samples import FILE_DATES, HEADER_DAYS, SAMPLES, SHORTS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BY_PATH = {s["path"]: s for s in SAMPLES}
PLAIN_TEXT = "正文，没有文件头。\n"   # 样例里没写 texts 的文件建到磁盘上时的内容：没有标题、没有日期


def _name(sample: dict) -> str:
    return sample["path"].rsplit("/", 1)[-1]


def _headers(sample: dict) -> dict:
    return {p: catalog.parse_header(t) for p, t in (sample.get("texts") or {}).items()}


def _pure(sample: dict) -> catalog.Folder:
    return catalog.describe(_name(sample), sample["place"], sample["manifest"], sample["files"], _headers(sample))


def _as_dict(folder: catalog.Folder) -> dict:
    items = []
    for it in folder.items:
        d = dataclasses.asdict(it)
        d.pop("rank")
        d.pop("url")
        items.append(d)
    return {"kind": folder.kind, "visible": folder.visible, "count": catalog.shelf_count(folder),
            "items": items, "docs": [dataclasses.asdict(d) for d in folder.docs], "unfiled": folder.unfiled}


def _build(tmp_path, sample: dict) -> tuple[str, str]:
    """在 tmp_path/Spark 下建出样例文件夹。写了 texts 的文件写那段内容，别的写一行不带标题、日期的正文。"""
    spark = tmp_path / "Spark"
    folder = spark / sample["path"]
    folder.mkdir(parents=True)
    texts = sample.get("texts") or {}
    for rel in sample["files"]:
        p = folder / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(texts.get(rel, PLAIN_TEXT), encoding="utf-8")
    if sample["manifest"] is not None:
        (folder / ".manifest.json").write_text(json.dumps(sample["manifest"], ensure_ascii=False), encoding="utf-8")
    return str(folder), str(spark)


def _ids(folder: catalog.Folder) -> list[str]:
    return [i.id for i in folder.items]


def _paths(folder: catalog.Folder) -> list[str]:
    return [d.path for d in folder.docs]


def _item(folder: catalog.Folder, rid: str) -> catalog.Item:
    return next(i for i in folder.items if i.id == rid)


# ---------------------------------------------------------------- 样例整体

@pytest.mark.parametrize("sample", SAMPLES, ids=[s["path"] for s in SAMPLES])
def test_样例_纯数据喂给describe(sample):
    assert _as_dict(_pure(sample)) == sample["expect"]


@pytest.mark.parametrize("sample", SAMPLES, ids=[s["path"] for s in SAMPLES])
def test_样例_从磁盘scan(tmp_path, sample):
    folder, spark = _build(tmp_path, sample)
    assert catalog._place(folder, spark) == sample["place"]
    assert _as_dict(catalog.scan(folder, spark)) == sample["expect"]


def test_总表26个案例都有样例():
    covered = {c for s in SAMPLES for c in s["cases"]}
    assert covered == set(range(1, 27))


def test_补充裁定1_2_4都有样例():
    assert {d for s in SAMPLES for d in s.get("decisions", [])} >= {1, 2, 4}


def test_样例能原样转成JSON():
    data = {"samples": SAMPLES, "file_dates": FILE_DATES, "shorts": SHORTS, "header_days": HEADER_DAYS}
    assert json.loads(json.dumps(data, ensure_ascii=False)) == data


# ---------------------------------------------------------------- 第 1 条

def test_裁定1_没成功的行不列_文件在也不列():
    pod, summit, cast = (_pure(BY_PATH[p]) for p in ("PodShow", "SummitTyped", "信息跟进/Cast"))
    assert "p7" not in _ids(pod)
    assert "s3" not in _ids(summit)
    assert "b3" not in _ids(cast)


def test_裁定1_没成功的行写到的文件也不进散文档和未归档():
    pod, summit, cast = (_pure(BY_PATH[p]) for p in ("PodShow", "SummitTyped", "信息跟进/Cast"))
    assert not {"notes/20261107_失败.md", "speech/20261107_失败.md"} & set(pod.unfiled)
    assert "speech/003_失败场.md" not in summit.unfiled
    assert "20261015_失败文章.md" not in _paths(cast)


# ---------------------------------------------------------------- 第 2 条

def test_裁定2_成功但文件一个都不在的不列():
    assert "p8" not in _ids(_pure(BY_PATH["PodShow"]))
    assert "s4" not in _ids(_pure(BY_PATH["SummitTyped"]))


def test_裁定2_只有一部分文件在的照列_只带在的文件():
    assert _item(_pure(BY_PATH["PodShow"]), "p9").files == {"note": "notes/20261109_半缺.md"}


# ---------------------------------------------------------------- 第 3 条

def test_裁定3_子目录里没登记的文件进未归档_不当成一期():
    pod = _pure(BY_PATH["PodShow"])
    assert pod.unfiled == ["notes/20261107 Stray Note.md"]
    assert all("notes/20261107 Stray Note.md" not in i.files.values() for i in pod.items)


def test_裁定3_没有处理记录时子目录里的文件也进未归档():
    f = _pure(BY_PATH["NotesOnly"])
    assert f.unfiled == ["notes/20261111 手写.md"] and f.items == []


def test_裁定3_未归档只看三个子目录下直接的文件():
    f = catalog.describe("X", "top", {"entries": {}},
                         ["notes/a.md", "speech/b.md", "transcripts/c.md", "topics/d.md", "notes/sub/e.md",
                          "speech/.f.md", "notes/g.txt"])
    assert f.unfiled == ["notes/a.md", "speech/b.md", "transcripts/c.md"]


# ---------------------------------------------------------------- 第 4 条

def test_裁定4_英文整理稿并进同一期():
    pod = _pure(BY_PATH["PodShow"])
    assert _item(pod, "p6").files["speech_en"] == "speech/20261106_Bi_en.md"
    assert "speech/20261106_Bi_en.md" not in pod.unfiled
    assert sum("speech/20261106_Bi_en.md" in i.files.values() for i in pod.items) == 1


def test_裁定4_没成功的行写到的英文整理稿也不进未归档():
    m = {"entries": {"x": {"rank": 1, "ok": False, "entry": {"id": "x"},
                           "speech_en_relative_path": "speech/x_en.md"}}}
    assert catalog.describe("X", "top", m, ["speech/x_en.md"]).unfiled == []


# ---------------------------------------------------------------- 第 5 条

@pytest.mark.parametrize("name,want", FILE_DATES, ids=[n for n, _ in FILE_DATES])
def test_裁定5_文件名开头的日期(name, want):
    assert catalog.file_date(name) == want


def test_裁定5_没有publish_date时用主文件名的日期():
    pod = _pure(BY_PATH["PodShow"])
    assert _item(pod, "p2").date == "2026-11-02"
    assert _item(pod, "p3").date == "2026-11-20"
    assert _item(pod, "p3b").date == ""
    assert _ids(pod)[-1] == "p3b"   # 没日期的排在最后


def test_裁定5_publish_date优先于文件名():
    m = {"entries": {"x": {"rank": 1, "ok": True, "entry": {"id": "x", "publish_date": "20250101"},
                           "speech_relative_path": "speech/20261120_x.md"}}}
    assert catalog.describe("X", "top", m, ["speech/20261120_x.md"]).items[0].date == "2025-01-01"


# ---------------------------------------------------------------- 第 6 条

@pytest.mark.parametrize("entry,want", SHORTS, ids=[json.dumps(e, ensure_ascii=False) for e, _ in SHORTS])
def test_裁定6_简讯的认法(entry, want):
    assert catalog.is_short(entry) is want


def test_裁定6_所有种类的文件夹同一条():
    assert _item(_pure(BY_PATH["PodShow"]), "p5").short       # 播客，时长 120
    assert _item(_pure(BY_PATH["SummitTyped"]), "s2").short   # 会议，时长 120
    assert _item(_pure(BY_PATH["信息跟进/Cast"]), "c4").short  # 订阅，时长 120
    assert _item(_pure(BY_PATH["信息跟进/Cast"]), "c2").short  # 订阅，entry.short
    assert not _item(_pure(BY_PATH["PodShow"]), "p5b").short  # 180.5 秒


def test_裁定6_时长上限和流水线同一个数():
    assert catalog.SHORT_VIDEO_SECONDS == 180
    for rel in ("apps/summit/pipeline.py", "apps/summit/tracking.py"):
        with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
            m = re.search(r"^SHORT_VIDEO_SECONDS\s*=\s*(\d+)", f.read(), re.M)
        if m:
            assert int(m.group(1)) == catalog.SHORT_VIDEO_SECONDS, rel


# ---------------------------------------------------------------- 第 7 条

def test_裁定7_数量等于条目数加散文档数():
    for s in SAMPLES:
        f = _pure(s)
        assert catalog.shelf_count(f) == len(f.items) + len(f.docs), s["path"]
    assert catalog.shelf_count(_pure(BY_PATH["SummitTyped"])) == 3    # 2 个议题 + 附录.md
    assert catalog.shelf_count(_pure(BY_PATH["信息跟进/Cast"])) == 5  # 4 条 + 手写简报.md


def test_裁定7_没有条目时数散文档():
    assert catalog.shelf_count(_pure(BY_PATH["信息跟进/简报"])) == 2
    assert catalog.shelf_count(_pure(BY_PATH["EmptyM2"])) == 1


def test_裁定7_未归档不计入数量():
    pod = _pure(BY_PATH["PodShow"])
    assert pod.unfiled and catalog.shelf_count(pod) == 11   # 10 期 + 节目介绍.md，未归档那 1 个不算
    notes = _pure(BY_PATH["NotesOnly"])
    assert notes.visible and catalog.shelf_count(notes) == 0   # 只有未归档：上书架，数是 0


# ---------------------------------------------------------------- 第 8 条

def test_裁定8_标了删除的行隐藏_ok和文件都不看():
    cast = _pure(BY_PATH["信息跟进/Cast"])
    assert "b7" not in _ids(cast)                 # ok 为真、文件在，也隐藏
    assert "20261022_标了删除.md" not in _paths(cast)


def test_裁定8_删掉又放回的文件不冒成散文档():
    cast = _pure(BY_PATH["信息跟进/Cast"])
    assert "b5" not in _ids(cast)
    assert "20261020_删掉又回来.md" not in _paths(cast)
    assert "b6" not in _ids(cast)


# ---------------------------------------------------------------- 第 9 条

def test_裁定9_顶层没登记的文档所有种类都列():
    assert _paths(_pure(BY_PATH["SummitTyped"])) == ["附录.md"]
    assert _paths(_pure(BY_PATH["PodShow"])) == ["节目介绍.md"]
    assert _paths(_pure(BY_PATH["信息跟进/Cast"])) == ["手写简报.md"]


def test_裁定9_总览页和点开头的不算散文档():
    assert _paths(_pure(BY_PATH["LooseDocs"])) == ["笔记一.md"]   # LooseDocs.md、README.md、.隐藏.md 都不算
    assert "PodShow.md" not in _paths(_pure(BY_PATH["PodShow"]))


# ---------------------------------------------------------------- 第 10 条

def test_裁定10_只有总览页的文件夹不显示():
    f = _pure(BY_PATH["OnlySum"])
    assert f.visible is False and catalog.shelf_count(f) == 0
    assert _pure(BY_PATH["EmptyM1"]).visible is False


def test_裁定10_有别的文档就显示_数法和别的文件夹一样():
    loose, empty2 = _pure(BY_PATH["LooseDocs"]), _pure(BY_PATH["EmptyM2"])
    assert loose.visible and catalog.shelf_count(loose) == len(loose.docs) == 1
    assert empty2.visible and catalog.shelf_count(empty2) == len(empty2.docs) == 1


def test_上书架只有一条规则_有处理记录没合格行但有散文档的也上():
    f = _pure(BY_PATH["FailedWithDoc"])
    assert f.items == [] and _paths(f) == ["说明.md"] and f.visible is True
    assert _pure(BY_PATH["AllFailed"]).visible is False   # 只有总览页和没成功的文件：不上
    m = {"content_type": "series", "entries": {}}
    assert catalog.describe("X", "top", m, ["X.md", "notes/a.md"]).visible is True   # 只有未归档：上
    assert catalog.describe("X", "top", None, ["X.md", "notes/a.md"]).visible is True
    assert catalog.describe("X", "topic", m, ["X.md", "a.md"]).visible is False      # 专题文件夹永远不上


def test_裁定10_没有处理记录的种类():
    assert _pure(BY_PATH["OnlySum"]).kind == "other"
    assert _pure(BY_PATH["信息跟进/简报"]).kind == "track"
    assert _pure(BY_PATH["EmptyM2"]).kind == "summit"   # 有处理记录、没写 content_type


# ---------------------------------------------------------------- 第 11 条

def test_裁定11_订阅里按行分文章和单集():
    cast = _pure(BY_PATH["信息跟进/Cast"])
    assert _item(cast, "c0").kind == "article" and _item(cast, "c0").files == {"article": "20261101_一篇文章.md"}
    c1 = _item(cast, "c1")
    assert c1.kind == "episode" and c1.files["transcript"] == "transcripts/20261102_播客.md"


def test_裁定11_订阅里只有relative_path在子目录的也是单集():
    assert _item(_pure(BY_PATH["信息跟进/Cast"]), "c4").kind == "episode"


def test_裁定11_播客文件夹里顶层的relative_path仍是文字记录():
    p10 = _item(_pure(BY_PATH["PodShow"]), "p10")
    assert p10.kind == "episode" and p10.files == {"transcript": "20261010_平铺.md"}


# ---------------------------------------------------------------- 第 12 条与分组大会

def test_裁定12_分组大会的一场只在大会下上书架():
    conf, topic = _pure(BY_PATH["BigConf"]), _pure(BY_PATH["BigConf/TopicX"])
    assert conf.visible and _ids(conf) == ["G1"]
    assert topic.visible is False and _ids(topic) == ["G1"]   # 直接打开专题文件夹时照样能列


def test_分组大会_位置按路径认(tmp_path):
    spark = tmp_path / "Spark"
    assert catalog._place(str(spark / "BigConf" / "TopicX"), str(spark)) == "topic"
    assert catalog._place(str(spark / "BigConf"), str(spark)) == "top"
    assert catalog._place(str(spark / "信息跟进" / "Cast"), str(spark)) == "track"


# ---------------------------------------------------------------- 其他边界

# ---------------------------------------------------------------- 补充裁定 1：没有日期的文章用文件头的日期

def test_补充裁定1_文章没有日期时用文件头的日期():
    f = _pure(BY_PATH["信息跟进/无日期订阅"])
    assert _item(f, "a1").date == "2026-09-20"   # 剪藏写法：published
    assert _item(f, "a2").date == "2026-09-24"   # 旧写法：「- 收录时间：」
    assert _item(f, "a3").date == "2026-09-01"   # 记录里有 publish_date：文件头不算
    assert _item(f, "a4").date == ""
    assert _ids(f)[:3] == ["a2", "a1", "a3"]     # 补上日期后按日期排进去


def test_补充裁定1_单集不看文件头():
    assert _item(_pure(BY_PATH["信息跟进/无日期订阅"]), "e1").date == ""


def test_补充裁定1_文件名有日期时不看文件头():
    m = {"entries": {"a": {"rank": 1, "ok": True, "entry": {"id": "a"}, "relative_path": "20261102_a.md"}}}
    h = {"20261102_a.md": catalog.parse_header("---\npublished: 2020-01-01\n---\n")}
    assert catalog.describe("X", "track", m, ["20261102_a.md"], h).items[0].date == "2026-11-02"


def test_补充裁定1_文件头的优先次序():
    h = catalog.parse_header("---\nclipped: 2026-09-22\ndate: 2026-09-21\npublished: 2026-09-20\n---\n")
    assert h["dates"] == ["2026-09-20", "2026-09-21", "2026-09-22"]
    old = catalog.parse_header("# T\n\n- 收录时间：2026年09月24日\n- 发布时间：2026年09月23日，08:00（UTC+8）\n")
    assert old["dates"][0].startswith("2026年09月23日")   # 发布在收录前面


@pytest.mark.parametrize("raw,want", HEADER_DAYS, ids=[r or "空" for r, _ in HEADER_DAYS])
def test_补充裁定1_文件头的日期写法(raw, want):
    assert catalog.header_day(raw) == want


def test_补充裁定1_scan只读要用的文件头(tmp_path, monkeypatch):
    """scan 只读两种文件的开头：没日期的文章、散文档。有日期的条目、单集一概不读。"""
    sample = BY_PATH["信息跟进/无日期订阅"]
    folder, spark = _build(tmp_path, sample)
    real_open = builtins.open
    opened = []

    def watched(file, *a, **kw):
        if str(file).endswith(".md"):
            opened.append(os.path.relpath(str(file), folder))
        return real_open(file, *a, **kw)

    monkeypatch.setattr(builtins, "open", watched)
    catalog.scan(folder, spark)
    assert sorted(opened) == sorted(["新写法.md", "旧写法.md", "哪都没有.md"])


# ---------------------------------------------------------------- 补充裁定 2：同一天的先后

def test_补充裁定2_信息跟进同一天后处理的在前_再按标题A到Z():
    assert _ids(_pure(BY_PATH["信息跟进/同日订阅"])) == ["m", "z", "y", "w", "x", "n"]


def test_补充裁定2_信息跟进不看发表时刻():
    # 同一天、同一个 rank：发表时刻反着写，照样按标题 A→Z
    m = {"entries": {
        "a": {"rank": 1, "ok": True, "entry": {"id": "a", "title": "A 早", "publish_date": "20261101",
                                               "publish_at": "2026-11-01T08:00:00+00:00"}, "speech_relative_path": "speech/a.md"},
        "b": {"rank": 1, "ok": True, "entry": {"id": "b", "title": "B 晚", "publish_date": "20261101",
                                               "publish_at": "2026-11-01T20:00:00+00:00"}, "speech_relative_path": "speech/b.md"},
        "c": {"rank": 3, "ok": True, "entry": {"id": "c", "title": "前一天", "publish_date": "20261031"},
              "speech_relative_path": "speech/c.md"}}}
    f = catalog.describe("X", "track", m, ["speech/a.md", "speech/b.md", "speech/c.md"])
    assert _ids(f) == ["a", "b", "c"]


def test_补充裁定2_会议播客照原来的排法():
    """会议、播客不用补充裁定 2：有时刻的在前、时刻晚的在前，再 rank 大的在前、标题 Z→A（同 cf5917f 的 _episodes）。"""
    assert _ids(_pure(BY_PATH["SameDayTalks"])) == ["s4", "s5", "s7", "s6", "s2", "s3", "s1", "s8"]
    s = BY_PATH["SameDayTalks"]
    for kind in ("series", None):   # 播客、没有处理记录种类的会议同一条
        m = dict(s["manifest"], content_type=kind) if kind else {"entries": s["manifest"]["entries"]}
        assert _ids(catalog.describe("X", "top", m, s["files"])) == ["s4", "s5", "s7", "s6", "s2", "s3", "s1", "s8"]
    # 同一份处理记录放进信息跟进：按补充裁定 2
    assert _ids(catalog.describe("X", "track", s["manifest"], s["files"])) == \
        ["s7", "s6", "s5", "s4", "s3", "s2", "s1", "s8"]


def test_补充裁定2_会议没日期的按文件名的键():
    m = {"entries": {k: {"rank": r, "ok": True, "entry": {"id": k}, "speech_relative_path": p}
                     for k, r, p in (("a", 1, "speech/010_b.md"), ("b", 2, "speech/002_Z.md"), ("c", 3, "speech/002_a-x.md"))}}
    f = catalog.describe("X", "top", m, ["speech/010_b.md", "speech/002_Z.md", "speech/002_a-x.md"])
    assert _ids(f) == ["c", "b", "a"]   # (002, "ax") < (002, "z") < (010, "b")


@pytest.mark.parametrize("at,want", [
    ("2026-11-01T09:00:00-08:00", (True, 1793552400.0)),
    ("2026-11-01T17:00:00Z", (True, 1793552400.0)),
    ("2026-11-01T17:00:00.5+0000", (True, 1793552400.0)),
    ("2026-11-01T23:00:00", (False, 0.0)),
    ("2026-11-02T01:00:00+00:00", (False, 0.0)),      # 和 publish_date 不是同一天
    ("2026-11-01T25:00:00+00:00", (False, 0.0)),
    ("2026-11-01T09:00:00+15:00", (False, 0.0)),
    ("", (False, 0.0)),
])
def test_补充裁定2_会议的发表时刻(at, want):
    assert catalog._instant_key({"publish_date": "20261101", "publish_at": at}) == want


def test_补充裁定2_跟本机时区无关():
    """两种排法换几个时区跑，结果一样。"""
    code = ("import json, sys; sys.path.insert(0, '.'); from core import catalog; from tests.catalog_samples import SAMPLES;"
            "print(json.dumps([[i.id for i in catalog.describe(s['path'].rsplit('/', 1)[-1], s['place'], s['manifest'],"
            " s['files']).items] for s in SAMPLES if 2 in s.get('decisions', [])]))")
    got = set()
    for tz in ("UTC", "Asia/Shanghai", "America/Los_Angeles", "Pacific/Kiritimati"):
        env = dict(os.environ, TZ=tz)
        got.add(subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True,
                               check=True).stdout.strip())
    assert got == {json.dumps([["m", "z", "y", "w", "x", "n"], ["s4", "s5", "s7", "s6", "s2", "s3", "s1", "s8"]])}


def test_补充裁定2_catalog不用时区和时钟():
    with open(catalog.__file__, encoding="utf-8") as f:
        src = f.read()
    for bad in (".timestamp(", "datetime.now", "astimezone", "doctime.entry_published", "doctime.parse", "time.time", "localtime"):
        assert bad not in src, bad


# ---------------------------------------------------------------- 补充裁定 4：散文档的标题和日期

def test_补充裁定4_散文档标题_文件头title_再第一个标题_再文件名():
    docs = {d.path: d for d in _pure(BY_PATH["LooseTitles"]).docs}
    assert docs["20261105_带日期.md"].title == "文件头标题"
    assert docs["头里有日期.md"].title == "头日期"
    assert docs["只有标题行.md"].title == "第一行 标题"
    assert docs["无名.md"].title == "无名"


def test_补充裁定4_散文档日期_文件名优先_再文件头():
    docs = {d.path: d for d in _pure(BY_PATH["LooseTitles"]).docs}
    assert docs["20261105_带日期.md"].date == "2026-11-05"   # 文件头写的 2026-01-01 不算
    assert docs["头里有日期.md"].date == "2026-10-01"
    assert docs["同日甲.md"].date == "2026-10-01"            # 带时刻的取写着的那天
    assert docs["只有标题行.md"].date == "" and docs["无名.md"].date == ""


def test_补充裁定4_散文档的顺序():
    assert _paths(_pure(BY_PATH["LooseTitles"])) == ["20261105_带日期.md", "同日甲.md", "头里有日期.md",
                                                     "只有标题行.md", "无名.md"]


def test_补充裁定4_不给文件头时标题用文件名():
    f = catalog.describe("X", "top", None, ["20261105_带日期.md"])
    assert dataclasses.asdict(f.docs[0]) == {"path": "20261105_带日期.md", "title": "带日期", "date": "2026-11-05"}


# ---------------------------------------------------------------- 文件夹清单

def test_哪些文件夹归catalog认(tmp_path):
    spark = tmp_path / "Spark"
    for d in ("A", "A/notes", "A/旧版产物/speech", "A/T1", "信息跟进/Feed", "信息跟进/简报", "剪藏", "论文", "笔记",
              ".hidden", "A/.backup"):
        (spark / d).mkdir(parents=True, exist_ok=True)
    (spark / "A" / "T1" / ".manifest.json").write_text("{}", encoding="utf-8")
    (spark / "A" / ".backup" / ".manifest.json").write_text("{}", encoding="utf-8")
    assert list(catalog.folders(str(spark))) == [("A", "top"), ("A/T1", "topic"), ("信息跟进/Feed", "track"),
                                                 ("信息跟进/简报", "track")]
    for rel, want in (("A", "top"), ("A/T1", "topic"), ("A/notes", None), ("A/旧版产物", None),
                      ("A/旧版产物/speech", None), ("信息跟进", None), ("信息跟进/Feed", "track"), ("剪藏", None),
                      ("笔记", None), (".hidden", None)):
        assert catalog.place(str(spark / rel), str(spark)) == want, rel


def test_不归catalog认的第一层文件夹和别的模块一致():
    from core import clips, jottings, layout
    from core import output_layout
    assert set(catalog.OTHER_TOP_DIRS) == ({d.rsplit("/", 1)[-1] for d in clips.CLIP_DIRS} | {jottings.DIRNAME}
                                           | {output_layout.REPORTS_DIR} | {layout.VAULT_DIRNAME})
    from core import track_translate
    assert catalog.BRIEF_DIRNAME == track_translate.BRIEF_DIRNAME
    assert catalog.TRACK_DIRNAME == track_translate.TRACK_DIR.rsplit("/", 1)[-1]


def test_条目带原文链接():
    m = {"entries": {"a": {"rank": 1, "ok": True, "entry": {"id": "a", "url": "https://x.test/a"}, "relative_path": "a.md"},
                     "b": {"rank": 2, "ok": True, "entry": {"id": "b", "url": "javascript:x"}, "relative_path": "b.md"}}}
    f = catalog.describe("X", "track", m, ["a.md", "b.md"])
    assert _item(f, "a").url == "https://x.test/a" and _item(f, "b").url == ""


def test_scan处理记录坏了_broken_ok时当没有处理记录(tmp_path):
    folder = tmp_path / "Spark" / "Bad"
    folder.mkdir(parents=True)
    (folder / ".manifest.json").write_text("{坏", encoding="utf-8")
    (folder / "a.md").write_text("x", encoding="utf-8")
    f = catalog.scan(str(folder), str(tmp_path / "Spark"), broken_ok=True)
    assert f.kind == "other" and _paths(f) == ["a.md"]


def test_同一个文件被两行写到_只归前面那一行():
    m = {"entries": {
        "a": {"rank": 1, "ok": True, "entry": {"id": "a", "title": "A"}, "speech_relative_path": "speech/x.md"},
        "b": {"rank": 2, "ok": True, "entry": {"id": "b", "title": "B"}, "speech_relative_path": "speech/x.md"}}}
    assert _ids(catalog.describe("X", "top", m, ["speech/x.md"])) == ["a"]


def test_路径跑出文件夹的当作不在():
    m = {"entries": {
        "a": {"rank": 1, "ok": True, "entry": {"id": "a"}, "speech_relative_path": "../别处/x.md"},
        "b": {"rank": 2, "ok": True, "entry": {"id": "b"}, "speech_relative_path": "/abs/x.md"}}}
    assert catalog.describe("X", "top", m, ["../别处/x.md", "/abs/x.md"]).items == []


def test_处理记录形状不对时当没有行():
    f = catalog.describe("X", "top", {"entries": ["坏的"]}, ["a.md"])
    assert f.kind == "summit" and f.items == [] and _paths(f) == ["a.md"]


def test_scan不读条目文件的内容(tmp_path, monkeypatch):
    """条目的标题、日期只看处理记录和文件名：只有散文档（这里是节目介绍.md）的开头会被读。"""
    folder, spark = _build(tmp_path, BY_PATH["PodShow"])
    for p in BY_PATH["PodShow"]["files"]:
        with open(os.path.join(folder, p), "w", encoding="utf-8") as f:
            f.write("---\ntitle: 正文里的另一个标题\n播出: 2020-01-01\n---\n# 正文里的另一个标题\n")
    real_open = builtins.open

    def guarded(file, *a, **kw):
        if str(file).endswith(".md") and os.path.basename(str(file)) != "节目介绍.md":
            raise AssertionError(f"读了文件内容：{file}")
        return real_open(file, *a, **kw)

    monkeypatch.setattr(builtins, "open", guarded)
    f = catalog.scan(folder, spark)
    assert _item(f, "p3b").title == "Plain Title" and _item(f, "p3b").date == ""   # 不取正文里的「# 」和 播出


def test_scan处理记录坏了照样报错(tmp_path):
    folder = tmp_path / "Spark" / "Bad"
    folder.mkdir(parents=True)
    (folder / ".manifest.json").write_text("{坏", encoding="utf-8")
    with pytest.raises(catalog.core_manifest.ManifestCorrupt):
        catalog.scan(str(folder), str(tmp_path / "Spark"))


def test_catalog不导入apps下的东西():
    with open(catalog.__file__, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names.append(node.module or "")
    assert not [n for n in names if n == "apps" or n.startswith("apps.")]
    out = subprocess.run([sys.executable, "-c",
                          "import sys, core.catalog; print([m for m in sys.modules if m == 'apps' or m.startswith('apps.')])"],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    assert out == "[]"
