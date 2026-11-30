"""阅读页（书架、文件夹列表、数量）、标签、搜索的分类换成 core/catalog 以后（B7b-2），补充裁定 1–6 落到页面和接口上的样子。

catalog 自己的规则在 tests/test_catalog.py；这里只看接上以后：数和行数对得上、标签的范围、搜索不缩小。
所有数据建在 tmp_path 里（SPARK_VAULT、SPARK_HOME 都指过去），不碰真的笔记库和 ~/.spark。"""

import json
import os
import urllib.parse

import pytest

from apps.reader import server as reader
from core import search_index as core_search
from core import tags

import spark


def _write(path, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _manifest(folder, rows: dict, content_type: str | None = None) -> None:
    data: dict = {"entries": rows}
    if content_type:
        data["content_type"] = content_type
    _write(os.path.join(folder, ".manifest.json"), json.dumps(data, ensure_ascii=False))


def _row(rid: str, rank: int, title: str, publish_date: str | None = None, **paths) -> dict:
    entry = {"id": rid, "title": title}
    if publish_date:
        entry["publish_date"] = publish_date
    return {"rank": rank, "ok": True, "entry": entry, **paths}


@pytest.fixture
def lib(tmp_path, monkeypatch):
    """一个小笔记库：播客（2 期 + 1 篇散文档 + 1 篇未归档）、会议和它的一个专题、订阅（旧写法没日期的文章 + 单集）、
    简报、没有处理记录的文件夹、会议下没有处理记录的「旧版产物」。"""
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path))
    monkeypatch.setenv("SPARK_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(reader, "_CATALOG_CACHE", {})
    spark_dir = tmp_path / "Spark"

    pod = spark_dir / "Pod"
    _write(pod / "Pod.md", "# Pod\n")
    _write(pod / "notes" / "20261101 甲.md", "# 甲\n")
    _write(pod / "speech" / "20261101_甲.md", "# 甲\n\nHello 甲.\n")
    _write(pod / "speech" / "20261101_乙.md", "# 乙\n")
    _write(pod / "notes" / "20261020 手写.md", "# 手写的一篇\n")                       # 未归档
    _write(pod / "节目介绍.md", "---\ntitle: 节目介绍页\ndate: 2026-10-05\n---\n# 别的标题\n")   # 散文档
    _manifest(pod, {"a": _row("a", 1, "A 甲", "20261101", note_relative_path="notes/20261101 甲.md",
                              speech_relative_path="speech/20261101_甲.md"),
                    "b": _row("b", 2, "B 乙", "20261101", speech_relative_path="speech/20261101_乙.md")}, "series")

    conf = spark_dir / "Conf"
    _write(conf / "Conf.md", "# Conf\n")
    _write(conf / "TopicX" / "TopicX.md", "# TopicX\n")
    _write(conf / "TopicX" / "speech" / "20261010_G1.md", "# G1\n")
    _write(conf / "TopicX" / "topics" / "专题页.md", "# 专题页\n\nunique-topic-word\n")
    _manifest(conf, {"g1": _row("g1", 1, "大会记的标题", "20261010", speech_relative_path="TopicX/speech/20261010_G1.md")},
              "summit")
    _manifest(conf / "TopicX", {"g1": _row("g1", 1, "分组一场", "20261010", speech_relative_path="speech/20261010_G1.md")},
              "summit")
    _write(conf / "旧版产物" / "speech" / "001_旧的.md", "# 旧的\n")
    _write(conf / "附录.md", "# 附录\n")

    feed = spark_dir / "信息跟进" / "订阅甲"
    _write(feed / "订阅甲.md", "# 订阅甲\n")
    _write(feed / "旧写法文章.md", "# 旧写法文章\n\n- 来源：订阅甲\n- 收录时间：2026年09月24日\n\n## 小结\n\n**一句话**\n")
    _write(feed / "20261101_新文章.md", '---\ntitle: "新文章"\npublished: 2026-11-01\ntags: ["a"]\n---\n\n# 新文章\n')
    _write(feed / "speech" / "20261102_一期.md", "# 一期\n")
    _manifest(feed, {"o": _row("o", 1, "旧写法文章", relative_path="旧写法文章.md"),
                     "n": _row("n", 2, "新文章", "20261101", relative_path="20261101_新文章.md"),
                     "e": _row("e", 3, "一期", "20261102", speech_relative_path="speech/20261102_一期.md")})

    _write(spark_dir / "信息跟进" / "简报" / "20261030 简报.md", "# 简报一\n")
    _write(spark_dir / "Loose" / "Loose.md", "# Loose\n")
    _write(spark_dir / "Loose" / "随手.md", "# 随手一篇\n")
    return tmp_path


def _client():
    from werkzeug.test import Client
    return Client(spark.application)


def _get(c, path):
    return c.get(urllib.parse.quote(path, safe="/?=&"))


def _shows(c) -> dict:
    return {s["rel"]: s for s in c.get("/read/api/library").get_json()["shows"]}


# ---------------------------------------------------------------- 补充裁定 3：数量

def test_补充裁定3_书架上的数等于点进去的行数_单位按种类(lib):
    c = _client()
    shows = _shows(c)
    assert set(shows) == {"Pod", "Conf", "信息跟进/订阅甲", "信息跟进/简报", "Loose"}   # 专题不上书架
    want = {"Pod": "3 期", "Conf": "2 个议题", "信息跟进/订阅甲": "2 篇 · 1 期", "信息跟进/简报": "1 篇", "Loose": "1 篇"}
    for rel, label in want.items():
        assert shows[rel]["count"] == label, rel
        items = _get(c, f"/read/api/items?place={rel}").get_json()["items"]
        assert len(items) == shows[rel]["n"] == int(label.split(" ")[0]) + (1 if "·" in label else 0), rel
    assert {s["kind"] for s in shows.values()} == {"series", "summit", "track", "other"}


def test_补充裁定3_未归档不算进数_单独给出(lib):
    c = _client()
    got = _get(c, "/read/api/items?place=Pod").get_json()
    assert len(got["items"]) == 3
    assert [i["id"] for i in got["unfiled"]] == ["Pod/notes/20261020 手写.md"]
    page = _get(c, "/read/f/Pod/").get_data(as_text=True)
    assert '单集<span class="count">3 期</span>' in page and "未归档" in page and "手写的一篇" in page


def test_补充裁定3_首页和文件夹页写同一个数(lib):
    c = _client()
    home = _get(c, "/read/").get_data(as_text=True)
    assert "3 期 · " in home and "2 个议题 · " in home and "Loose" in home
    conf = _get(c, "/read/f/Conf/").get_data(as_text=True)
    assert '议题<span class="count">2 个议题</span>' in conf
    feeds = _get(c, "/read/f/信息跟进/").get_data(as_text=True)
    assert "2 篇 · 1 期" in feeds


# ---------------------------------------------------------------- 补充裁定 1、2、4 接到阅读页上

def test_补充裁定1_订阅里没日期的文章用文件头的日期(lib):
    c = _client()
    items = {i["title"]: i for i in _get(c, "/read/api/items?place=信息跟进/订阅甲").get_json()["items"]}
    assert items["旧写法文章"]["date"] == "2026-09-24"
    page = _get(c, "/read/f/信息跟进/订阅甲/").get_data(as_text=True)
    assert '<span class="date">2026-09-24</span>' in page


def test_补充裁定2_同一天后处理的在前(lib):
    items = _get(_client(), "/read/api/items?place=Pod").get_json()["items"]
    assert [i["title"] for i in items[:2]] == ["B 乙", "A 甲"]


def test_补充裁定4_散文档的标题和日期(lib):
    items = _get(_client(), "/read/api/items?place=Pod").get_json()["items"]
    doc = items[-1]
    assert (doc["title"], doc["date"], doc["id"]) == ("节目介绍页", "2026-10-05", "Pod/节目介绍.md")


def test_星标稍后再读记在catalog认的主文件上(lib):
    assert reader._episode_target(str(lib / "Spark" / "Pod" / "speech" / "20261101_甲.md")).endswith("notes/20261101 甲.md")
    assert reader._episode_target(str(lib / "Spark" / "Pod" / "notes" / "20261020 手写.md")).endswith("20261020 手写.md")


# ---------------------------------------------------------------- 补充裁定 5：标签

def _tag_items(lib) -> dict:
    return {it["path"]: it for it in tags.all_items(str(lib))}


def test_补充裁定5_标签含散文档和未归档(lib):
    got = _tag_items(lib)
    assert "Pod/节目介绍.md" in got and got["Pod/节目介绍.md"]["title"] == "节目介绍页"
    assert "Pod/notes/20261020 手写.md" in got
    assert "Conf/附录.md" in got and "Loose/随手.md" in got


def test_补充裁定5_简报和没有处理记录的旧版产物不进标签(lib):
    got = _tag_items(lib)
    assert not [p for p in got if p.startswith("信息跟进/简报/")]
    assert not [p for p in got if "旧版产物" in p]


def test_补充裁定5_同一个文件只进一条_来源写专题名(lib):
    groups = tags._episode_groups(str(lib))
    files = [f for g in groups for f in g["files"]]
    assert len(files) == len(set(files))
    g1 = [it for it in tags.all_items(str(lib)) if it["path"].endswith("20261010_G1.md")]
    # 专题文件夹先认：标题、处理记录行用专题那一份
    assert len(g1) == 1 and g1[0]["source"] == "TopicX" and g1[0]["title"] == "分组一场"


def test_补充裁定5_一期的几个文件是一条_标题日期按catalog(lib):
    got = _tag_items(lib)
    ep = got["Pod/notes/20261101 甲.md"]
    assert (ep["title"], ep["date"], ep["type"]) == ("A 甲", "2026-11-01", "episode")
    assert "Pod/speech/20261101_甲.md" not in got
    assert got["信息跟进/订阅甲/旧写法文章.md"]["date"] == "2026-09-24"


# ---------------------------------------------------------------- 补充裁定 6：搜索

def test_补充裁定6_搜索不缩小_分类按catalog_别的照旧(lib, monkeypatch):
    def no_index(*a, **k):
        raise core_search.IndexUnavailable()

    monkeypatch.setattr(core_search, "search_docs", no_index)
    c = _client()
    found = {i["id"]: i for i in _get(c, "/read/api/search?q=unique-topic-word").get_json()["items"]}
    assert found["Conf/TopicX/topics/专题页.md"]["files"][0]["label"] == "专题"     # catalog 不认：照旧 kind_of
    found = {i["id"]: i for i in _get(c, "/read/api/search?q=Pod").get_json()["items"]}
    assert found["Pod/Pod.md"]["files"][0]["label"] == "总览页"                       # 总览页照样搜得到
    found = {i["id"]: i for i in _get(c, "/read/api/search?q=甲").get_json()["items"]}
    assert found["Pod/notes/20261101 甲.md"]["files"][0]["label"] == "单集小结"
    assert found["Pod/speech/20261101_甲.md"]["files"][0]["label"] == "整理稿"


def test_补充裁定6_索引命中的分类_catalog认的文件按角色(lib, monkeypatch):
    spark_dir = lib / "Spark"
    hits = [{"abs": str(spark_dir / "信息跟进" / "订阅甲" / "speech" / "20261102_一期.md"), "kind": "整理稿", "snippet": ""},
            {"abs": str(spark_dir / "Conf" / "旧版产物" / "speech" / "001_旧的.md"), "kind": "整理稿", "snippet": ""},
            {"abs": str(spark_dir / "信息跟进" / "订阅甲" / "旧写法文章.md"), "kind": "会议资料", "snippet": ""}]
    monkeypatch.setattr(core_search, "search_docs", lambda q, n: hits)
    got = _get(_client(), "/read/api/search?q=x").get_json()["items"]
    assert len(got) == 3                                                 # 一条不少
    assert [i["files"][0]["label"] for i in got] == ["整理稿", "整理稿", "信息文章"]
