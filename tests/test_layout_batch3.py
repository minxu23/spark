"""笔记库分层第 3 批：阅读页、笔记洞察、工具脚本两种布局都认（老平铺、新分层：会议/ 播客/ 信息/）。
数据全建在 tmp_path 里，不碰真的笔记库和 ~/.spark。"""

import json
import os
import urllib.parse

import pytest

from apps.notes2insight import search as n2i_search
from apps.reader import server as reader
from core import layout
from tools import backfill_summit_dates as bf
from tools import migrate_feed_articles as mfa
from tools import migrate_times as mt
from tools import search_bench

import spark


def _w(path, text="# x\n"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _mf(folder, rows, ct=None):
    d = {"entries": rows}
    if ct:
        d["content_type"] = ct
    _w(os.path.join(folder, ".manifest.json"), json.dumps(d, ensure_ascii=False))


def _row(rid, title, **paths):
    return {"rank": 1, "ok": True, "entry": {"id": rid, "title": title, "publish_date": "20261101"}, **paths}


def _track_name(layered):
    return layout.TRACK_DIRNAME if layered else layout.LEGACY_TRACK_DIRNAME


def _build(tmp_path, layered: bool):
    sp = tmp_path / "Spark"
    conf = sp / ("会议" if layered else "") / "Conf"
    pod = sp / ("播客" if layered else "") / "Pod"
    track = sp / _track_name(layered) / "订阅甲"
    _w(conf / "Conf.md", "# Conf\n")
    _w(conf / "speech" / "20261101_甲.md", "# 甲\n")
    _mf(conf, {"a": _row("a", "甲", speech_relative_path="speech/20261101_甲.md")}, "summit")
    _w(pod / "Pod.md", "# Pod\n")
    _w(pod / "speech" / "20261101_乙.md", "# 乙\n")
    _mf(pod, {"b": _row("b", "乙", speech_relative_path="speech/20261101_乙.md")}, "series")
    _w(track / "20261101_文章.md", "---\ntitle: 文章\n---\n\n# 文章\n")
    _mf(track, {"t": _row("t", "文章", relative_path="20261101_文章.md")})
    return sp


@pytest.fixture(params=[False, True], ids=["flat", "layered"])
def lay(request, tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path))
    monkeypatch.setenv("SPARK_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(reader, "_CATALOG_CACHE", {})
    _build(tmp_path, request.param)
    return request.param, tmp_path


def _client():
    from werkzeug.test import Client
    return Client(spark.application)


# ---------------------------------------------------------------- 阅读页

def test_reader_event_folder_only_for_summit_folders(lay):
    layered, _ = lay
    conf = "会议/Conf" if layered else "Conf"
    pod = "播客/Pod" if layered else "Pod"
    assert reader._event_folder(conf) == os.path.realpath(os.path.join(reader._root(), *conf.split("/")))
    assert reader._event_folder(pod) is None
    assert reader._event_folder(f"{_track_name(layered)}/订阅甲") is None
    assert reader._event_folder(_track_name(layered)) is None
    assert reader._event_folder("剪藏") is None
    assert reader._event_folder("../Conf") is None
    if layered:
        assert reader._event_folder("会议") is None   # 容器本身不是会议
        assert reader._event_folder("Conf") is None   # 新布局下根目录没有 Conf


def test_reader_log_read_kind(lay, monkeypatch):
    layered, _ = lay
    seen = []
    monkeypatch.setattr(reader.core_readlog, "record_desktop", lambda rel, kind: seen.append((rel, kind)))
    root = reader._root()
    reader._log_read(os.path.join(root, _track_name(layered), "订阅甲", "20261101_文章.md"))
    reader._log_read(os.path.join(root, "会议" if layered else "", "Conf", "speech", "20261101_甲.md"))
    assert [k for _, k in seen] == ["article", "speech"]


def test_reader_note_origin_show_label(lay):
    layered, _ = lay
    pre = "播客/" if layered else ""
    assert reader._note_origin(f"Spark/{pre}Pod/speech/x.md", "# t\n")[1] == "Pod・整理稿"
    # 信息文章：出处没写就用订阅名（core/clips），两种布局一样
    assert reader._note_origin(f"Spark/{_track_name(layered)}/订阅甲/20261101_文章.md", "# t\n")[1] == "订阅甲"


def test_reader_wikilink_finds_show_home(lay):
    layered, tmp = lay
    root = str(tmp / "Spark")
    here = os.path.join(root, "Elsewhere")
    os.makedirs(here)
    assert reader._wikilink_target("Pod", here) == os.path.join(root, "播客" if layered else "", "Pod", "Pod.md")


def test_reader_shelf_and_pages_render(lay):
    layered, _ = lay
    c = _client()
    assert c.get("/read/").status_code == 200
    shows = {s["rel"] for s in c.get("/read/api/library").get_json()["shows"]}
    want = {"会议/Conf", "播客/Pod", "信息/订阅甲"} if layered else {"Conf", "Pod", "信息跟进/订阅甲"}
    assert shows == want
    for rel in want | ({"会议", "播客", "信息"} if layered else {"信息跟进"}):
        assert c.get("/read/f/" + urllib.parse.quote(rel) + "/").status_code == 200, rel


def test_reader_event_block_for_summit_only(lay):
    layered, _ = lay
    root = reader._root()
    conf = "会议/Conf" if layered else "Conf"
    pod = "播客/Pod" if layered else "Pod"
    with reader.app.test_request_context("/"):
        assert "event-dates" in reader._event_block(os.path.join(root, *conf.split("/")), conf)
        assert reader._event_block(os.path.join(root, *pod.split("/")), pod) == ""


# ---------------------------------------------------------------- 笔记洞察

def test_n2i_source_key_groups_by_show():
    assert n2i_search._source_key("Spark/Dwarkesh/notes") == "Spark/Dwarkesh"
    assert n2i_search._source_key("Spark/信息跟进/a16z") == "Spark/信息跟进"   # 老布局行为不变
    assert n2i_search._source_key("Spark/播客/Dwarkesh/notes") == "Spark/播客/Dwarkesh"
    assert n2i_search._source_key("Spark/播客/Other/notes") != n2i_search._source_key("Spark/播客/Dwarkesh/speech")
    assert n2i_search._source_key("Spark/会议/GTC/speech") == "Spark/会议/GTC"
    assert n2i_search._source_key("Spark/播客/Dwarkesh/notes") == n2i_search._source_key("Spark/播客/Dwarkesh/speech")


# ---------------------------------------------------------------- 工具脚本

def test_backfill_summit_folders(tmp_path):
    _build(tmp_path / "flat", False)
    assert [os.path.basename(f) for f in bf.summit_folders(str(tmp_path / "flat"))] == ["Conf"]
    root = tmp_path / "lay"
    _build(root, True)
    got = bf.summit_folders(str(root))
    assert [os.path.relpath(f, str(root / "Spark")) for f in got] == ["会议/Conf"]
    assert bf.summit_folders(str(root), ["Conf"]) == got
    assert bf.summit_folders(str(root), ["会议/Conf"]) == got
    assert bf.summit_folders(str(root), ["Pod"]) == []


@pytest.mark.parametrize("layered", [False, True])
def test_migrate_feed_articles_scope(tmp_path, layered):
    _build(tmp_path, layered)
    track = _track_name(layered)
    _w(str(tmp_path / "Spark" / track / "简报" / "20261101_简报.md"))
    assert mfa.feed_files(str(tmp_path)) == [f"Spark/{track}/订阅甲/20261101_文章.md"]
    mfa.build(str(tmp_path))   # 不抛


@pytest.mark.parametrize("layered", [False, True])
def test_migrate_times_show_folders(tmp_path, layered):
    _build(tmp_path, layered)
    pre = ["Spark/会议/Conf", "Spark/播客/Pod"] if layered else ["Spark/Conf", "Spark/Pod"]
    assert sorted(mt._show_folders(str(tmp_path))) == sorted(pre + [f"Spark/{_track_name(layered)}/订阅甲"])


@pytest.mark.parametrize("layered", [False, True])
def test_search_bench_generate_layout(tmp_path, layered):
    search_bench.generate(40, str(tmp_path), seed=1, layered=layered)
    tops = set(os.listdir(tmp_path / "Spark"))
    if layered:
        assert {"播客", "会议", "信息"} <= tops and "信息跟进" not in tops
        assert layout.is_layered(str(tmp_path / "Spark"))
    else:
        assert "信息跟进" in tops and "播客" not in tops and "会议" not in tops
