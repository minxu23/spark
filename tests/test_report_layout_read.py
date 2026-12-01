"""output/ 整理第 3 批（docs/output目录整理方案.md §2.3）：读的一侧——阅读页、检索、讨论、笔记洞察的素材挑选，
老布局（output/）和新布局（Spark/报告/）都认。笔记库和 ~/.spark 都建在 tmp_path，不碰真库。不联网、不调模型。"""

import json
import os
import sys
import urllib.parse

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import spark
from apps.notes2insight import activity as n2i_activity
from apps.notes2insight import vault as n2i_vault
from apps.reader import server as reader
from core import discuss, output_layout, search_index

DECK = ('<!doctype html><html><body><div id="stage"></div></body></html>')


def _w(root, rel, text="# T\n\n正文。\n"):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SPARK_SEARCH_INDEX", str(tmp_path / "home" / "idx.sqlite"))
    return tmp_path / "home"


@pytest.fixture
def old(tmp_path, monkeypatch, home):
    """老布局：output/ 在库根，简报在 Spark/信息/简报/。"""
    root = tmp_path / "old"
    monkeypatch.setenv("SPARK_VAULT", str(root))
    _w(root, "output/报告A.md", "# 报告A\n\n推理成本。\n")
    _w(root, "output/报告A.deck.html", DECK)
    _w(root, "output/复盘/复盘1.md", "# 复盘1\n\n内容。\n")
    _w(root, "output/Scale/来源/x.md", "# 来源\n\n副本。\n")
    _w(root, "Spark/信息/简报/20261001 简报.md", "# 简报\n\n简报内容。\n")
    _w(root, "Spark/Show/notes/20260110 第一期.md", "# 第一期\n\n正文。\n")
    return root


@pytest.fixture
def new(tmp_path, monkeypatch, home):
    """新布局：Spark/报告/{洞察分析,简报,复盘}。开关按「Spark/报告/ 在」判断（第 2 批会换成迁移标记，这里钉死）。"""
    root = tmp_path / "new"
    monkeypatch.setenv("SPARK_VAULT", str(root))
    monkeypatch.setattr(output_layout, "is_new_layout",
                        lambda r: os.path.isdir(os.path.join(r, "Spark", "报告")))
    _w(root, "Spark/报告/洞察分析/技术洞察报告_A_20261001.md", "# 报告A\n\n推理成本。\n")
    _w(root, "Spark/报告/洞察分析/技术洞察报告_A_20261001.deck.html", DECK)
    _w(root, "Spark/报告/洞察分析/20261018 跨园区/技术洞察报告_B.md", "# 报告B\n\n跨园区。\n")
    _w(root, "Spark/报告/洞察分析/20261018 跨园区/来源/x.md", "# 来源\n\n副本。\n")
    _w(root, "Spark/报告/复盘/复盘1.md", "# 复盘1\n\n内容。\n")
    _w(root, "Spark/报告/简报/20261001 简报.md", "# 简报\n\n简报内容。\n")
    _w(root, "Spark/Show/notes/20260110 第一期.md", "# 第一期\n\n正文。\n")
    return root


def _client():
    from werkzeug.test import Client
    return Client(spark.application)


def _get(c, path):
    return c.get(urllib.parse.quote(path, safe="/?=&"))


# ---------------------------------------------------------------- 检索：种类和来源副本

@pytest.mark.parametrize("rel,kind", [
    ("output/报告A.md", "报告"),
    ("output/复盘/复盘1.md", "复盘"),
    ("Spark/信息/简报/20261001 简报.md", "简报"),
    ("Spark/信息跟进/简报/20261001 简报.md", "简报"),
    ("Spark/报告/洞察分析/x.md", "报告"),
    ("Spark/报告/洞察分析/20261018 主题/y.md", "报告"),
    ("Spark/报告/复盘/复盘1.md", "复盘"),
    ("Spark/报告/简报/20261001 简报.md", "简报"),
    ("Spark/Show/notes/e.md", "单集小结"),
])
def test_kind_of_两种布局(rel, kind):
    assert search_index.kind_of(rel) == kind


def test_来源副本只在新布局排除():
    assert search_index.is_source_copy("Spark/报告/洞察分析/20261018 主题/来源/x.md")
    assert not search_index.is_source_copy("Spark/报告/洞察分析/20261018 主题/y.md")
    assert not search_index.is_source_copy("Spark/报告/洞察分析/y.md")
    assert not search_index.is_source_copy("Spark/报告/简报/a/b/c.md")
    assert not search_index.is_source_copy("output/Scale/来源/x.md"), "老布局照旧全进"


def _indexed(root):
    return {rel for rel, _f, _s in search_index.walk_markdown(str(root))}


def test_索引_新布局_来源副本不进_简报和复盘进(new):
    paths = _indexed(new)
    assert "Spark/报告/洞察分析/20261018 跨园区/技术洞察报告_B.md" in paths
    assert "Spark/报告/简报/20261001 简报.md" in paths and "Spark/报告/复盘/复盘1.md" in paths
    assert not any("来源" in p for p in paths)


def test_索引_老布局_不变(old):
    paths = _indexed(old)
    assert "output/Scale/来源/x.md" in paths and "Spark/信息/简报/20261001 简报.md" in paths


def test_索引_补几篇也跳过来源副本(new):
    idx = search_index.SearchIndex(str(new.parent / "i.sqlite"), str(new))
    idx.refresh()
    extra = _w(new, "Spark/报告/洞察分析/20261018 跨园区/来源/z.md", "# z\n\n内容\n")
    assert idx.index_paths([str(extra)]) == 0
    idx.close()


# ---------------------------------------------------------------- 讨论

def test_讨论_来源和链接(old, new):
    assert discuss._origin("output/报告A.md", {}) == "报告"
    assert discuss._origin("Spark/报告/洞察分析/x.md", {}) == "报告"
    assert discuss._origin("Spark/报告/简报/a.md", {}) == "简报"
    assert discuss._origin("Spark/信息/简报/a.md", {}) == "简报"
    assert discuss.source_url("output/报告A.md").startswith("/read/r/")
    assert discuss.source_url("Spark/报告/简报/a b.md") == "/read/f/%E6%8A%A5%E5%91%8A/%E7%AE%80%E6%8A%A5/a%20b.md"


def test_讨论_简报是材料_报告和复盘不是():
    assert "简报" not in discuss.SKIP_KINDS
    assert {"报告", "复盘"} <= set(discuss.SKIP_KINDS)


# ---------------------------------------------------------------- 阅读页：老布局不变

def test_阅读页_老布局_照旧(old):
    c = _client()
    page = _get(c, "/read/").get_data(as_text=True)
    assert "笔记洞察报告" in page and "/read/r/" in page
    assert _get(c, "/read/r/报告A.md").status_code == 200
    assert _get(c, "/read/r/报告A.deck.html").status_code == 200
    with reader.app.test_request_context("/"):
        items = reader._report_items(set())
    assert {i["show"] for i in items} == {"报告"} and len(items) == 3   # 老布局：副本照列
    files = {os.path.relpath(p, str(old)) for p in reader._search_files()}
    assert "output/Scale/来源/x.md" in files and "Spark/信息/简报/20261001 简报.md" in files


# ---------------------------------------------------------------- 阅读页：新布局

def test_阅读页_新布局_书架和列表(new):
    c = _client()
    page = _get(c, "/read/").get_data(as_text=True)
    assert page.count("笔记洞察报告") == 1 and "信息简报" in page and "/read/r/" not in page
    assert 'href="/read/f/%E6%8A%A5%E5%91%8A/"' in page, "报告根在 /f/报告/"
    row = page.split("笔记洞察报告")[1].split("</li>")[0]
    assert "3 篇" in row, "洞察分析 2 篇（不算来源副本）+ 复盘 1 篇，简报另算"
    assert "1 篇" in page.split("信息简报")[1].split("</li>")[0]
    lst = _get(c, "/read/f/报告/简报/").get_data(as_text=True)
    assert "简报" in lst and "20261001" in lst
    lst = _get(c, "/read/f/报告/洞察分析/").get_data(as_text=True)
    assert "报告A" in lst and "演示" in lst


def test_阅读页_新布局_文件和演示在_f_下(new):
    c = _client()
    assert _get(c, "/read/f/报告/洞察分析/技术洞察报告_A_20261001.md").status_code == 200
    r = _get(c, "/read/f/报告/洞察分析/技术洞察报告_A_20261001.deck.html")
    page = r.get_data(as_text=True)
    assert r.status_code == 200 and "deck-annotate.js" in page, "新位置的演示也注入标注脚本"
    assert 'data-deck="报告/洞察分析/技术洞察报告_A_20261001.deck.html"' in page


def test_阅读页_新布局_老地址_r_按别名表跳转(new, home):
    table = {"version": 1, "moved_at": "", "prefixes": {"output/复盘/": "Spark/报告/复盘/"}, "files": {
        "output/技术洞察报告_A_20261001.md": "Spark/报告/洞察分析/技术洞察报告_A_20261001.md",
        "output/技术洞察报告_B.md": "Spark/报告/洞察分析/20261018 跨园区/技术洞察报告_B.md"}}
    (home / "state").mkdir(parents=True)
    (home / "state" / "vault-moves.json").write_text(json.dumps(table, ensure_ascii=False), encoding="utf-8")
    c = _client()
    r = _get(c, "/read/r/技术洞察报告_B.md")
    assert r.status_code == 302
    assert urllib.parse.unquote(r.headers["Location"]).endswith("/read/f/报告/洞察分析/20261018 跨园区/技术洞察报告_B.md")
    r = _get(c, "/read/r/复盘/复盘1.md")   # 前缀表
    assert urllib.parse.unquote(r.headers["Location"]).endswith("/read/f/报告/复盘/复盘1.md")
    r = _get(c, "/read/r/技术洞察报告_A_20261001.deck.html")   # 演示跟着同名报告走
    assert urllib.parse.unquote(r.headers["Location"]).endswith("/read/f/报告/洞察分析/技术洞察报告_A_20261001.deck.html")
    assert _get(c, "/read/r/").status_code == 302
    assert _get(c, "/read/r/不存在.md").status_code == 404


def test_阅读页_新布局_没有别名表时按子目录找(new):
    c = _client()
    r = _get(c, "/read/r/技术洞察报告_A_20261001.md")
    assert r.status_code == 302 and urllib.parse.unquote(r.headers["Location"]).endswith("/read/f/报告/洞察分析/技术洞察报告_A_20261001.md")
    r = _get(c, "/read/r/复盘/复盘1.md")
    assert urllib.parse.unquote(r.headers["Location"]).endswith("/read/f/报告/复盘/复盘1.md")


def test_阅读页_新布局_列表和检索(new):
    with reader.app.test_request_context("/"):
        items = reader._report_items(set())
    shows = {i["id"]: i["show"] for i in items}
    assert shows["报告/简报/20261001 简报.md"] == "简报"
    assert shows["报告/复盘/复盘1.md"] == "报告"
    assert not any("来源" in k for k in shows), "来源副本不列"
    files = [os.path.relpath(p, str(new)) for p in reader._search_files()]
    assert len(files) == len(set(files)), "报告根在 Spark/ 里面，不重复走"
    assert not any("来源" in f for f in files)
    assert "Spark/报告/简报/20261001 简报.md" in files


def test_阅读页_新布局_笔记出处和改名(new):
    full = str(new / "Spark/报告/复盘/复盘1.md")
    assert reader._note_origin("Spark/报告/复盘/复盘1.md", "# 复盘1")[1] == "复盘"
    assert reader._note_origin("Spark/报告/简报/a.md", "# a")[1] == "简报"
    assert reader._note_origin("Spark/报告/洞察分析/a.md", "# a")[1] == "报告"
    assert reader._note_origin("output/复盘/a.md", "# a")[1] == "复盘"
    assert reader._retitle_ok(full)
    assert not reader._retitle_ok(str(new / "Spark/报告/洞察分析/技术洞察报告_A_20261001.md"))


def test_阅读页_新布局_划线和演示高亮记回报告(new):
    deck, report = reader._deck_report("报告/洞察分析/技术洞察报告_A_20261001.deck.html")
    assert deck.endswith(".deck.html") and report.endswith("技术洞察报告_A_20261001.md")


# ---------------------------------------------------------------- 笔记洞察：素材和已有报告

def test_检索排除_老布局和新布局(old, new):
    assert n2i_vault.search_exclusions(str(old), str(old / "output")) == "output"
    assert n2i_vault.search_exclusions(str(old), str(old.parent / "elsewhere")) == ""
    assert n2i_vault.search_exclusions(str(old), str(old)) == ""
    ex = n2i_vault.search_exclusions(str(new), str(new / "Spark/报告"))
    assert ex == ("Spark/报告/洞察分析", "Spark/报告/复盘")
    assert n2i_vault.is_excluded("Spark/报告/洞察分析/20261018 跨园区/来源", ex)
    assert n2i_vault.is_excluded("Spark/报告/复盘", ex)
    assert not n2i_vault.is_excluded("Spark/报告/简报", ex), "简报留着当素材"
    assert not n2i_vault.is_excluded("Spark/Show/notes", ex)
    assert n2i_vault.search_exclusions(str(new), str(new / "Spark/报告/洞察分析")) == "Spark/报告/洞察分析"


def test_检索_新布局_简报进素材_报告和复盘不进(new):
    notes = n2i_vault.scan(str(new), use_cache=False)
    ex = n2i_vault.search_exclusions(str(new), str(new / "Spark/报告"))
    kept = {n["path"] for n in notes if not n2i_vault.is_excluded(n["folder"], ex)}
    assert "Spark/报告/简报/20261001 简报.md" in kept
    assert not any("洞察分析" in p or "复盘" in p for p in kept)


def test_已有报告目录_新布局看洞察分析(new, old):
    assert n2i_vault.report_scan_dir(str(new / "Spark/报告"), str(new)) == str(new / "Spark/报告/洞察分析")
    assert n2i_vault.report_scan_dir(str(old / "output"), str(old)) == str(old / "output")
    assert n2i_vault.report_scan_dir("", str(new)) == ""


def test_近期活动_新布局读洞察分析不读简报(new, home, monkeypatch):
    monkeypatch.setattr(n2i_activity, "load_history", lambda: [])
    now = os.path.getmtime(new / "Spark/报告/洞察分析/技术洞察报告_A_20261001.md") + 10
    lines = n2i_activity.recent_activity(str(new / "Spark/报告"), now=now, load_subs=lambda: [])
    assert any("技术洞察报告_A_20261001" in ln for ln in lines)
    assert any("技术洞察报告_B" in ln for ln in lines)
    assert not any("简报" in ln for ln in lines)
