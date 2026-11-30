"""core/catalog.py：从处理记录认出文件夹里有什么，按 docs/认法对比.md 末尾「裁定」的 12 条。

样例在 tests/catalog_samples.py（以后手机的对照测试读同一份）。每个样例跑两遍：直接喂普通数据给 describe，
和在 tmp_path 里建出文件夹再 scan。下面每条裁定另有按编号命名的测试，钉住那一条的结果。"""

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
from tests.catalog_samples import FILE_DATES, SAMPLES, SHORTS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BY_PATH = {s["path"]: s for s in SAMPLES}


def _name(sample: dict) -> str:
    return sample["path"].rsplit("/", 1)[-1]


def _pure(sample: dict) -> catalog.Folder:
    return catalog.describe(_name(sample), sample["place"], sample["manifest"], sample["files"])


def _as_dict(folder: catalog.Folder) -> dict:
    items = []
    for it in folder.items:
        d = dataclasses.asdict(it)
        d.pop("rank")
        items.append(d)
    return {"kind": folder.kind, "visible": folder.visible, "count": catalog.shelf_count(folder),
            "items": items, "docs": folder.docs, "unfiled": folder.unfiled}


def _build(tmp_path, sample: dict) -> tuple[str, str]:
    """在 tmp_path/Spark 下建出样例文件夹。文件正文的标题故意和文件名不一样，看认法有没有去读内容。"""
    spark = tmp_path / "Spark"
    folder = spark / sample["path"]
    folder.mkdir(parents=True)
    for rel in sample["files"]:
        p = folder / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("---\n播出: 2020-01-01\n---\n# 正文里的另一个标题\n", encoding="utf-8")
    if sample["manifest"] is not None:
        (folder / ".manifest.json").write_text(json.dumps(sample["manifest"], ensure_ascii=False), encoding="utf-8")
    return str(folder), str(spark)


def _ids(folder: catalog.Folder) -> list[str]:
    return [i.id for i in folder.items]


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


def test_样例能原样转成JSON():
    data = {"samples": SAMPLES, "file_dates": FILE_DATES, "shorts": SHORTS}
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
    assert "20261015_失败文章.md" not in cast.docs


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
    for rel in ("apps/summit2md/pipeline.py", "apps/summit2md/tracking.py"):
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
    assert "20261022_标了删除.md" not in cast.docs


def test_裁定8_删掉又放回的文件不冒成散文档():
    cast = _pure(BY_PATH["信息跟进/Cast"])
    assert "b5" not in _ids(cast)
    assert "20261020_删掉又回来.md" not in cast.docs
    assert "b6" not in _ids(cast)


# ---------------------------------------------------------------- 第 9 条

def test_裁定9_顶层没登记的文档所有种类都列():
    assert _pure(BY_PATH["SummitTyped"]).docs == ["附录.md"]
    assert _pure(BY_PATH["PodShow"]).docs == ["节目介绍.md"]
    assert _pure(BY_PATH["信息跟进/Cast"]).docs == ["手写简报.md"]


def test_裁定9_总览页和点开头的不算散文档():
    assert _pure(BY_PATH["LooseDocs"]).docs == ["笔记一.md"]   # LooseDocs.md、README.md、.隐藏.md 都不算
    assert "PodShow.md" not in _pure(BY_PATH["PodShow"]).docs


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
    assert f.items == [] and f.docs == ["说明.md"] and f.visible is True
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

def test_排序_有日期的新的在前_同一天按发表时刻():
    m = {"entries": {
        "a": {"rank": 1, "ok": True, "entry": {"id": "a", "title": "早", "publish_date": "20261101",
                                               "publish_at": "2026-11-01T08:00:00+00:00"}, "speech_relative_path": "speech/a.md"},
        "b": {"rank": 2, "ok": True, "entry": {"id": "b", "title": "晚", "publish_date": "20261101",
                                               "publish_at": "2026-11-01T20:00:00+00:00"}, "speech_relative_path": "speech/b.md"},
        "c": {"rank": 3, "ok": True, "entry": {"id": "c", "title": "前一天", "publish_date": "20261031"},
              "speech_relative_path": "speech/c.md"}}}
    f = catalog.describe("X", "top", m, ["speech/a.md", "speech/b.md", "speech/c.md"])
    assert _ids(f) == ["b", "a", "c"]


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
    assert f.kind == "summit" and f.items == [] and f.docs == ["a.md"]


def test_scan不读md文件的内容(tmp_path, monkeypatch):
    folder, spark = _build(tmp_path, BY_PATH["PodShow"])
    real_open = builtins.open

    def guarded(file, *a, **kw):
        if str(file).endswith(".md"):
            raise AssertionError(f"读了文件内容：{file}")
        return real_open(file, *a, **kw)

    monkeypatch.setattr(builtins, "open", guarded)
    f = catalog.scan(folder, spark)
    assert _item(f, "p3b").title == "Plain Title"   # 标题取文件名，不取正文里的「# 」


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
