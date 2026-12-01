"""output/ 整理第 1 批（docs/output目录整理方案.md §2、§5.2）：core/output_layout 的新老判断、目录、路径分类、文件夹取名，
以及 core/vault.reports_dir 两种布局。笔记库都建在 tmp_path，不碰真库和 ~/.spark。不联网、不调模型。"""

import datetime as dt
import os
import unicodedata

import pytest

from core import layout, output_layout as ol, review, vault


def _mk(root, *rels):
    for rel in rels:
        (root / rel).mkdir(parents=True, exist_ok=True)


@pytest.fixture
def old_vault(tmp_path):
    """真库现在的样子：output/ 在库根，简报在 Spark/信息/简报/。"""
    root = tmp_path / "old"
    _mk(root, "output/复盘", "Spark/信息/简报", "Spark/信息/AI", "Spark/会议/X")
    return root


@pytest.fixture
def legacy_vault(tmp_path):
    """更老的样子：平铺，信息订阅在 信息跟进/。"""
    root = tmp_path / "legacy"
    _mk(root, "output", "Spark/信息跟进/简报", "Spark/Dwarkesh")
    return root


def _mark(root):
    """迁移工具（第 6 批）最后一步写的标记 Spark/报告/.layout。"""
    p = root / "Spark" / "报告" / ol.LAYOUT_MARKER
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"version": 1}', encoding="utf-8")


@pytest.fixture
def new_vault(tmp_path):
    root = tmp_path / "new"
    _mk(root, "output", "Spark/报告/洞察分析", "Spark/报告/简报", "Spark/报告/复盘", "Spark/信息/AI", "Spark/会议/X")
    _mark(root)
    return root


def test_常量和别的模块一致():
    assert ol.LEGACY_REPORTS_DIRNAME == vault.REPORTS_DIRNAME
    assert ol.SPARK_DIRNAME == vault.SPARK_DIRNAME
    assert ol.REPORTS_DIR == layout.REPORTS_DIRNAME and ol.REPORTS_DIR in layout.OTHER_TOP_DIRS
    assert ol.REPORTS_DIR in layout.RESERVED_NAMES
    assert ol.BRIEF_DIR == layout.BRIEF_DIRNAME
    assert ol.REVIEW_DIR == review.OUT_SUBDIR
    assert (ol.INSIGHT_DIR, ol.BRIEF_DIR, ol.REVIEW_DIR) == ("洞察分析", "简报", "复盘")


# ---------------------------------------------------------------- 目录：两种布局

def test_老布局_一切照旧(old_vault):
    r = str(old_vault)
    assert not ol.is_new_layout(r)
    assert ol.reports_rel(r) == "output"
    assert ol.reports_root(r) == os.path.join(r, "output")
    assert ol.insight_root(r) == os.path.join(r, "output")          # 报告照旧平铺在 output/
    assert ol.review_dir(r) == os.path.join(r, "output", "复盘")
    assert ol.brief_dir(r) == os.path.join(r, "Spark", "信息", "简报")
    assert vault.reports_dir(r) == os.path.join(r, "output")


def test_更老布局_简报在信息跟进(legacy_vault):
    r = str(legacy_vault)
    assert ol.reports_root(r) == os.path.join(r, "output")
    assert ol.brief_dir(r) == os.path.join(r, "Spark", "信息跟进", "简报")


def test_库是空的_也是老布局(tmp_path):
    r = str(tmp_path / "empty")
    assert ol.reports_root(r) == os.path.join(r, "output")
    assert ol.brief_dir(r) == os.path.join(r, "Spark", "信息跟进", "简报")   # 同 tracking 原来的写法（layout.track_dirname）


def test_新布局(new_vault):
    r = str(new_vault)
    assert ol.is_new_layout(r)
    assert ol.reports_rel(r) == "Spark/报告"
    assert ol.reports_root(r) == os.path.join(r, "Spark", "报告")
    assert ol.insight_root(r) == os.path.join(r, "Spark", "报告", "洞察分析")
    assert ol.review_dir(r) == os.path.join(r, "Spark", "报告", "复盘")
    assert ol.brief_dir(r) == os.path.join(r, "Spark", "报告", "简报")
    assert vault.reports_dir(r) == os.path.join(r, "Spark", "报告")


def test_空的Spark报告_不切换(old_vault):
    """只有一个空的或别人建的 Spark/报告/（没有迁移标记）：一切照旧走 output/。"""
    r = str(old_vault)
    _mk(old_vault, "Spark/报告/洞察分析", "Spark/报告/简报", "Spark/报告/复盘")
    assert not ol.is_new_layout(r)
    assert vault.reports_dir(r) == os.path.join(r, "output")
    assert ol.insight_root(r) == os.path.join(r, "output")
    assert ol.brief_dir(r) == os.path.join(r, "Spark", "信息", "简报")


def test_现查_写了标记才切到新布局(old_vault):
    r = str(old_vault)
    _mk(old_vault, "Spark/报告")
    assert vault.reports_dir(r).endswith("output")
    _mark(old_vault)
    assert ol.marker_path(r) == os.path.join(r, "Spark", "报告", ".layout")
    assert vault.reports_dir(r) == os.path.join(r, "Spark", "报告")
    assert ol.brief_dir(r) == os.path.join(r, "Spark", "报告", "简报")
    os.remove(ol.marker_path(r))   # 撤回（--undo 第一步删标记）：马上切回老布局
    assert vault.reports_dir(r).endswith("output")


def test_标记是文件夹不算(old_vault):
    _mk(old_vault, "Spark/报告/.layout")
    assert not ol.is_new_layout(str(old_vault))


def test_marker_content():
    assert ol.marker_content() == {"version": 1, "layout": "Spark/报告"}


def test_Spark报告是文件不算新布局(old_vault):
    (old_vault / "Spark" / "报告").write_text("x", encoding="utf-8")
    assert not ol.is_new_layout(str(old_vault))


def test_vault_reports_dir_不传库用设置里的库(old_vault, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(old_vault))
    assert vault.reports_dir() == os.path.join(str(old_vault), "output")
    _mk(old_vault, "Spark/报告")
    assert vault.reports_dir() == os.path.join(str(old_vault), "output")
    _mark(old_vault)
    assert vault.reports_dir() == os.path.join(str(old_vault), "Spark", "报告")


def test_brief_dir_in_订阅目录不在库里(tmp_path):
    spark = tmp_path / "app-output"
    assert ol.brief_dir_in(str(spark)) == os.path.join(str(spark), "信息跟进", "简报")
    _mk(spark, "会议/X")
    assert ol.brief_dir_in(str(spark)) == os.path.join(str(spark), "信息", "简报")
    _mk(spark, "报告")
    assert ol.brief_dir_in(str(spark)) == os.path.join(str(spark), "信息", "简报")   # 没标记不切
    (spark / "报告" / ".layout").write_text("{}", encoding="utf-8")
    assert ol.brief_dir_in(str(spark)) == os.path.join(str(spark), "报告", "简报")


# ---------------------------------------------------------------- 只看路径的分类

@pytest.mark.parametrize("rel,kind", [
    ("Spark/报告/简报/简报_20261201.md", "brief"),
    ("Spark/信息/简报/简报_20261201.md", "brief"),
    ("Spark/信息跟进/简报/简报_20261201.md", "brief"),
    ("Spark/报告/简报/.cache/llm/x.json", ""),
    ("Spark/信息/简报", ""),
    ("Spark/报告/简报", ""),
    ("Spark/信息/AI/a.md", ""),
    ("Spark/报告/复盘/r.md", "review"),
    ("output/复盘/r.md", "review"),
    ("output/复盘", ""),
    ("Spark/报告/洞察分析/a.md", "insight"),
    ("Spark/报告/洞察分析/20261015 主题/a.deck.html", "insight"),
    ("Spark/报告/洞察分析", ""),
    ("Spark/报告/别的/a.md", ""),
    ("Spark/报告/a.md", ""),
    ("Spark/报告", ""),
    ("output/技术洞察报告_x_20260913.md", "insight"),
    ("output/Scale Across Discussion at 2026 OCP Summit/x/transcript.md", "insight"),
    ("output/.cleanup.json", ""),
    ("output/.organization-backups/a.md", ""),
    ("output", ""),
    ("Spark/会议/X/notes/a.md", ""),
    ("outputs/a.md", ""),
    ("", ""),
])
def test_report_kind(rel, kind):
    assert ol.report_kind(rel) == kind
    assert ol.is_brief(rel) == (kind == "brief")
    assert ol.is_report(rel) == (kind in ("insight", "review"))


def test_路径分类_NFD和反斜杠也认():
    nfd = unicodedata.normalize("NFD", "Spark/报告/洞察分析/Café/a.md")
    assert ol.report_kind(nfd) == "insight"
    assert ol.is_brief("Spark\\报告\\简报\\a.md")


def test_is_reports_path():
    assert ol.is_reports_path("output") and ol.is_reports_path("output/a.md")
    assert ol.is_reports_path("Spark/报告") and ol.is_reports_path("Spark/报告/简报/a.md")
    assert not ol.is_reports_path("Spark/信息/简报/a.md") and not ol.is_reports_path("Spark/报告x/a.md")
    assert not ol.is_reports_path("output/.cleanup.json")


# ---------------------------------------------------------------- 报告文件夹名「YYYYMMDD 主题」

@pytest.mark.parametrize("date,topic,want", [
    ("20261015", "具身智能对芯片的需求画像", "20261015 具身智能对芯片的需求画像"),
    ("20261018", "跨园区AI训练的scale across工程路线", "20261018 跨园区AI训练的scale across工程路线"),
    (dt.date(2026, 9, 16), "数据中心供电", "20260916 数据中心供电"),
    (dt.datetime(2026, 9, 4, 23, 59), "计算终端AI通信趋势", "20260904 计算终端AI通信趋势"),
    ("20260101", "  a/b:c?  ", "20260101 a_b_c_"),
    ("20260101", "..主题..", "20260101 主题"),
])
def test_文件夹名(date, topic, want):
    assert ol.folder_name(date, topic) == want


def test_文件夹名_确认过的10个名字都能取出来():
    # 方案 §1.2 的表：日期 + 主题（主题里的 _ 由迁移工具换成空格后再传进来）
    names = ["20260904 计算终端AI通信趋势", "20260905 长时程AI与RSI等四个方向", "20260913 RSI从叙事走向工程实践",
             "20260913 分阶段发布与截断验证", "20260916 数据中心供电", "20260917 从算力囤积到RL扩展法则",
             "20260918 AI智能体长时程运行的工程约束", "20261015 RSI已走到哪一步", "20261015 具身智能对芯片的需求画像",
             "20261018 跨园区AI训练的scale across工程路线"]
    taken: list[str] = []
    for n in names:
        date, topic = n.split(" ", 1)
        got = ol.folder_name(date, topic, taken)
        assert got == n
        taken.append(got)


def test_文件夹名_重名接数字_比较不分大小写和NFC():
    assert ol.folder_name("20260101", "主题", ["20260101 主题"]) == "20260101 主题 2"
    assert ol.folder_name("20260101", "主题", ["20260101 主题", "20260101 主题 2"]) == "20260101 主题 3"
    assert ol.folder_name("20260101", "Topic", ["20260101 TOPIC"]) == "20260101 Topic 2"
    nfd = unicodedata.normalize("NFD", "20260101 Café")
    assert ol.folder_name("20260101", "Café", [nfd]) == "20260101 Café 2"
    assert ol.folder_name("20260102", "主题", ["20260101 主题"]) == "20260102 主题"


def test_文件夹名_150字节上限_后缀不被截掉():
    long = "长" * 100
    got = ol.folder_name("20260101", long)
    assert len(got.encode("utf-8")) <= 150 and got.startswith("20260101 长")
    dup = ol.folder_name("20260101", long, [got])
    assert len(dup.encode("utf-8")) <= 150 and dup.endswith(" 2")


def test_文件夹名_重名到上限抛错(monkeypatch):
    monkeypatch.setattr(ol, "MAX_NUMBER", 3)
    with pytest.raises(ValueError):
        ol.folder_name("20260101", "主题", ["20260101 主题", "20260101 主题 2", "20260101 主题 3"])


@pytest.mark.parametrize("date", ["2026-01-01", "2026010", "20261301", "20260230", "", None, "２０２６０１０１"])
def test_文件夹名_日期不对抛错(date):
    with pytest.raises(ValueError):
        ol.folder_name(date, "主题")


@pytest.mark.parametrize("topic", ["", "   ", " . ", None])
def test_文件夹名_主题为空抛错(topic):
    with pytest.raises(ValueError):
        ol.folder_name("20260101", topic)
