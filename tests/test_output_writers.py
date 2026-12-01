"""output/ 整理第 2 批（docs/output目录整理方案.md §2.1、§5.2）：写文件的地方按布局走。
每条在三种库上跑：老布局（真库现在的样子）、只有空的 Spark/报告/（没有迁移标记，不能切）、迁移过（有 Spark/报告/.layout）。
笔记库都建在 tmp_path，不碰真库和 ~/.spark。不联网、不调模型。"""

import datetime as dt
import json
import os
import pathlib

import pytest

from apps.notes2insight import output_paths, youtube_import
from core import output_layout as ol
from core import remote_tasks as rt
from core import review, settings, sync_apply, vault

DAY = dt.date(2026, 12, 1)


def _mk(root, *rels):
    for rel in rels:
        (root / rel).mkdir(parents=True, exist_ok=True)


def _mark(root):
    p = root / "Spark" / "报告" / ol.LAYOUT_MARKER
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(ol.marker_content()), encoding="utf-8")


def _build(tmp_path, kind):
    root = tmp_path / kind
    _mk(root, "output/复盘", "Spark/信息/简报", "Spark/信息/AI", "Spark/会议/X")
    if kind in ("stray", "new"):
        _mk(root, "Spark/报告/洞察分析", "Spark/报告/简报", "Spark/报告/复盘")
    if kind == "new":
        _mark(root)
    return root


@pytest.fixture(params=["old", "stray", "new"])
def lib(request, tmp_path, monkeypatch):
    root = _Lib(_build(tmp_path, request.param))
    monkeypatch.setenv("SPARK_VAULT", str(root))
    monkeypatch.setenv("SPARK_SETTINGS_FILE", str(tmp_path / "home" / "settings.json"))
    root.kind = request.param
    return root


class _Lib(pathlib.Path):
    """库根目录，带上是哪一种库（kind）。"""
    kind = ""


def _is_new(lib):
    return lib.kind == "new"


# ---------------------------------------------------------------- 设置、复盘目录

def test_notes_默认输出目录(lib):
    want = lib / "Spark" / "报告" / "洞察分析" if _is_new(lib) else lib / "output"
    assert settings.output_dir("notes") == str(want)


def test_复盘目录(lib):
    want = lib / "Spark" / "报告" / "复盘" if _is_new(lib) else lib / "output" / "复盘"
    assert review.out_dir() == str(want)


def test_复盘写进当前布局(lib, monkeypatch):
    monkeypatch.setattr(review, "_notify", lambda *a: None)
    path = review._write("reading", "标题", ["范围：x"], "正文", "复盘_阅读_x.md")
    assert os.path.dirname(path) == review.out_dir()
    assert os.path.isfile(path)
    if lib.kind == "stray":
        assert os.listdir(lib / "Spark" / "报告" / "复盘") == []   # 没迁移不往空的 Spark/报告/ 写


@pytest.mark.parametrize("rel,ok", [
    ("output/复盘/a.md", True),
    ("output/复盘/sub/a.md", True),
    ("Spark/报告/复盘/a.md", True),
    ("output/复盘/a.txt", False),
    ("output/复盘/../a.md", False),
    ("output/a.md", False),
    ("Spark/报告/洞察分析/a.md", False),
    ("Spark/报告/复盘/.a.md", False),
])
def test_is_review_path_两种布局都认(rel, ok, tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(_build(tmp_path, "new")))
    assert review.is_review_path(rel) is ok


@pytest.mark.parametrize("kind", ["old", "stray"])
def test_is_review_path_没迁移不收新布局(kind, tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(_build(tmp_path, kind)))
    assert not review.is_review_path("Spark/报告/复盘/a.md")
    assert review.is_review_path("output/复盘/a.md")


def test_review_reader_url(lib):
    from apps.review import server as review_server
    path = os.path.join(review.out_dir(), "复盘_阅读_x.md")
    url = review_server._reader_url(path)
    if _is_new(lib):
        assert url == "/read/f/%E6%8A%A5%E5%91%8A/%E5%A4%8D%E7%9B%98/%E5%A4%8D%E7%9B%98_%E9%98%85%E8%AF%BB_x.md"
    else:
        assert url.startswith("/read/r/%E5%A4%8D%E7%9B%98/")


# ---------------------------------------------------------------- 笔记洞察：报告文件夹（§5.2）

def test_报告文件夹_按布局(lib):
    out = settings.output_dir("notes")
    got = output_paths.report_directory(out, "具身智能", today=DAY)
    if _is_new(lib):
        assert got == os.path.join(out, "20261201 具身智能")
    else:
        assert got == os.path.join(out, "具身智能")   # 老写法：topic_directory


def test_新布局_资料先导入_报告进同一个文件夹(tmp_path):
    root = _build(tmp_path, "new")
    out = str(root / "Spark" / "报告" / "洞察分析")
    with youtube_import.storage(None):
        mat = youtube_import.materials_directory(out, "具身智能")
    assert os.path.basename(mat) == f"{dt.date.today():%Y%m%d} 具身智能"
    os.makedirs(os.path.join(mat, "某个视频"))
    (root / "Spark/报告/洞察分析" / os.path.basename(mat) / "某个视频" / "transcript.md").write_text("x", encoding="utf-8")
    # 第二天出报告：进先导入资料的那个文件夹，不另建
    assert output_paths.report_directory(out, "具身智能", today=dt.date.today() + dt.timedelta(days=1)) == mat


def test_新布局_同主题有两个只有资料的文件夹_用日期最近的(tmp_path):
    root = _build(tmp_path, "new")
    out = root / "Spark" / "报告" / "洞察分析"
    _mk(out, "20261120 具身智能", "20261125 具身智能", "20261128 别的主题", "20261126 具身智能扩展")
    assert output_paths.report_directory(str(out), "具身智能", today=DAY) == str(out / "20261125 具身智能")


def test_新布局_文件夹里已有报告_加号(tmp_path):
    root = _build(tmp_path, "new")
    out = root / "Spark" / "报告" / "洞察分析"
    _mk(out, "20261201 具身智能")
    (out / "20261201 具身智能" / "技术洞察报告_x_20261201.md").write_text("# x", encoding="utf-8")
    assert output_paths.report_directory(str(out), "具身智能", today=DAY) == str(out / "20261201 具身智能 2")
    _mk(out, "20261201 具身智能 2")
    (out / "20261201 具身智能 2" / "技术洞察报告_y_20261201.md").write_text("# y", encoding="utf-8")
    assert output_paths.report_directory(str(out), "具身智能", today=DAY) == str(out / "20261201 具身智能 3")
    # 「 2」里只有资料、没报告时也会被选中
    (out / "20261201 具身智能 2" / "技术洞察报告_y_20261201.md").unlink()
    assert output_paths.report_directory(str(out), "具身智能", today=DAY) == str(out / "20261201 具身智能 2")


def test_新布局_空主题报错(tmp_path):
    root = _build(tmp_path, "new")
    with pytest.raises(ValueError, match="分析主题"):
        output_paths.report_directory(str(root / "Spark" / "报告" / "洞察分析"), "  ", today=DAY)


def test_设置里改过的输出目录_照旧(tmp_path):
    _build(tmp_path, "new")
    custom = tmp_path / "别处"
    assert output_paths.report_directory(str(custom), "具身智能", today=DAY) == str(custom / "具身智能")


def test_pipeline_写进报告文件夹(tmp_path, monkeypatch):
    """pipeline.run 的写盘一段：迁移过写进「YYYYMMDD 主题」，没迁移写进「主题」（模型全换成假的）。"""
    from apps.notes2insight import pipeline
    for kind in ("old", "stray", "new"):
        root = _build(tmp_path, kind)
        out = str(root / "Spark" / "报告" / "洞察分析") if kind == "new" else str(root / "output")
        monkeypatch.setattr(pipeline.vault, "scan", lambda r: [{"path": "a.md", "title": "A", "date": "", "chars": 10}])
        monkeypatch.setattr(pipeline, "digest_all", lambda cfg, refs, p: [setattr(r, "digest", "d") for r in refs])
        monkeypatch.setattr(pipeline, "build_framework", lambda cfg, refs, p: "")
        monkeypatch.setattr(pipeline, "parse_framework", lambda f: ("标题", "", []))
        monkeypatch.setattr(pipeline, "compose", lambda *a: {})
        monkeypatch.setattr(pipeline, "assemble", lambda *a: ("# 报告\n", "技术洞察报告_标题_20261201.md"))
        monkeypatch.setattr(pipeline.search_index, "note_changed", lambda p: None)
        cfg = pipeline.RunConfig(vault_root=str(root), notes=["a.md"], output_dir=out, topic="具身智能")
        res = pipeline.run(cfg)
        folder = os.path.basename(os.path.dirname(res["path"]))
        today = dt.date.today().strftime("%Y%m%d")
        assert folder == (f"{today} 具身智能" if kind == "new" else "具身智能"), kind


# ---------------------------------------------------------------- 手机交来的报告、复盘

@pytest.mark.parametrize("path", ["output/复盘/a.md", "output/RSI/a.md", "output/a.md",
                                  "Spark/报告/复盘/a.md", "Spark/报告/洞察分析/a.md", "Spark/报告/洞察分析/20261201 x/a.md"])
def test_save_path_ok_新旧都认(path):
    assert sync_apply.save_path_ok(path)


@pytest.mark.parametrize("path", ["Spark/报告/a.md", "Spark/报告/简报/a.md", "Spark/报告/别的/a.md",
                                  "Spark/报告/.layout", "Spark/报告/洞察分析/.x/a.md", "Spark/报告/复盘/a.txt"])
def test_save_path_ok_报告根下别的地方不收(path):
    assert not sync_apply.save_path_ok(path)


@pytest.mark.parametrize("path,ok", [
    ("output/复盘/a.md", True), ("Spark/报告/复盘/a.md", True),
    ("output/复盘/sub/a.md", False), ("Spark/报告/复盘/sub/a.md", False),
    ("Spark/报告/洞察分析/a.md", False), ("output/a.md", False),
])
def test_delete_path_ok_两种复盘目录(path, ok, tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(_build(tmp_path, "new")))
    assert sync_apply.delete_path_ok(path) is ok


@pytest.mark.parametrize("kind", ["old", "stray"])
def test_delete_path_ok_没迁移不收新布局(kind, tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(_build(tmp_path, kind)))
    assert not sync_apply.delete_path_ok("Spark/报告/复盘/a.md")
    assert sync_apply.delete_path_ok("output/复盘/a.md")


def test_手机交来的复盘_落到当前布局(lib):
    """老版手机写 output/复盘/、新版手机写 Spark/报告/复盘/：电脑都按自己现在的布局落盘。"""
    want_dir = "Spark/报告/复盘" if _is_new(lib) else "output/复盘"
    for i, phone in enumerate(("output/复盘", "Spark/报告/复盘")):
        t = rt.parse_task({"type": "save", "path": f"{phone}/复盘_阅读_{i}.md", "content": f"# 复盘 {i}\n"})
        assert t["path"] == f"{want_dir}/复盘_阅读_{i}.md"
        rt.save_file(t)
        assert (lib / want_dir / f"复盘_阅读_{i}.md").read_text(encoding="utf-8") == f"# 复盘 {i}\n"
    if not _is_new(lib):
        assert not list((lib / "Spark").glob("报告/复盘/*.md"))


def test_手机交来的报告_落到当前布局(lib):
    t = rt.parse_task({"type": "save", "path": "output/RSI/技术洞察报告_RSI_20261103.md", "content": "# 报告\n"})
    want = "Spark/报告/洞察分析/RSI/技术洞察报告_RSI_20261103.md" if _is_new(lib) else "output/RSI/技术洞察报告_RSI_20261103.md"
    assert t["path"] == want
    rt.save_file(t)
    assert (lib / want).is_file()


def test_手机删复盘_两种写法(lib, tmp_path, monkeypatch):
    monkeypatch.setattr(rt, "trash_dir", lambda: str(tmp_path / "Trash"))
    d = lib / ("Spark/报告/复盘" if _is_new(lib) else "output/复盘")
    (d / "复盘_x.md").write_text("# x\n", encoding="utf-8")
    phone = "output/复盘/复盘_x.md" if _is_new(lib) else "Spark/报告/复盘/复盘_x.md"   # 故意用另一种写法
    out = rt.delete_file(rt.parse_task({"type": "delete", "path": phone}))
    assert "废纸篓" in out and not (d / "复盘_x.md").exists()


def test_别名表先于兜底(tmp_path, monkeypatch):
    """迁移过：别名表 files 精确对照把报告送进「YYYYMMDD 主题」文件夹；兜底的 to_layout 不再改它。"""
    from core import vault_moves
    root = _build(tmp_path, "new")
    monkeypatch.setenv("SPARK_VAULT", str(root))
    table = vault_moves.normalize({"version": 1, "files": {
        "output/技术洞察报告_x_20261015.md": "Spark/报告/洞察分析/20261015 x/技术洞察报告_x_20261015.md"}})
    monkeypatch.setattr(vault_moves, "load", lambda path=None: table)
    t = rt.parse_task({"type": "save", "path": "output/技术洞察报告_x_20261015.md", "content": "# x\n",
                       "replace": True, "base": "0" * 64})
    assert t["path"] == "Spark/报告/洞察分析/20261015 x/技术洞察报告_x_20261015.md"


def test_复盘任务的默认回执(lib):
    assert rt.output_layout.reports_rel(str(lib)) == ("Spark/报告" if _is_new(lib) else "output")


# ---------------------------------------------------------------- output_layout 第 2 批的新函数

@pytest.mark.parametrize("rel,new_form,old_form", [
    ("output/复盘/a.md", "Spark/报告/复盘/a.md", "output/复盘/a.md"),
    ("output/a.md", "Spark/报告/洞察分析/a.md", "output/a.md"),
    ("output/RSI/a.md", "Spark/报告/洞察分析/RSI/a.md", "output/RSI/a.md"),
    ("Spark/报告/洞察分析/20261201 x/a.md", "Spark/报告/洞察分析/20261201 x/a.md", "output/20261201 x/a.md"),
    ("Spark/信息/简报/b.md", "Spark/报告/简报/b.md", "Spark/信息/简报/b.md"),
    ("Spark/报告/简报/b.md", "Spark/报告/简报/b.md", "Spark/信息/简报/b.md"),
    ("Spark/剪藏/c.md", "Spark/剪藏/c.md", "Spark/剪藏/c.md"),
    ("output/.cleanup.json", "output/.cleanup.json", "output/.cleanup.json"),
    ("Spark/报告/a.md", "Spark/报告/a.md", "Spark/报告/a.md"),
])
def test_to_layout(rel, new_form, old_form):
    assert ol.to_layout(rel, True) == new_form
    assert ol.to_layout(rel, False) == old_form


@pytest.mark.parametrize("rel", ["output\\a.md", "/output/x.md", "output//a.md", "output\\复盘\\a.md",
                                 "Spark\\信息\\简报\\b.md"])
def test_to_layout_不规整的路径原样返回(rel):
    """反斜杠、开头的「/」、空段：不换布局、不改正，沙盒检查照旧拒绝。"""
    assert ol.to_layout(rel, True) == rel
    assert ol.to_layout(rel, False) == rel
    assert not sync_apply.save_path_ok(ol.to_layout(rel, True))


def test_to_layout_老布局的信息跟进():
    assert ol.to_layout("Spark/报告/简报/b.md", False, "信息跟进") == "Spark/信息跟进/简报/b.md"


def test_in_new_reports(tmp_path):
    root = _build(tmp_path, "stray")
    insight = root / "Spark" / "报告" / "洞察分析"
    assert not ol.in_new_reports(str(insight))
    _mark(root)
    assert ol.in_new_reports(str(insight))
    assert ol.in_new_reports(str(insight / "20261201 x"))
    assert ol.in_new_reports(str(root / "Spark" / "报告"))
    assert not ol.in_new_reports(str(root / "output"))
    assert not ol.in_new_reports(str(root / "Spark"))


def test_topic_folders():
    names = ["20261120 具身智能", "20261125 具身智能 2", "20261125 具身智能", "20261126 具身智能扩展",
             "具身智能", "2026112 具身智能", "20261125 具身智能 x", "20261201 别的"]
    assert ol.topic_folders(names, "具身智能") == [
        ("20261125", "20261125 具身智能 2"), ("20261125", "20261125 具身智能"), ("20261120", "20261120 具身智能")]
    assert ol.topic_folders(["20261125 a_b"], "a/b") == [("20261125", "20261125 a_b")]   # 同样清洗后比较


def test_topic_folders_带号只在有不带号的同名文件夹时才算重名():
    assert ol.topic_folders(["20261201 AI 2"], "AI") == []
    assert ol.topic_folders(["20261201 AI 2"], "AI 2") == [("20261201", "20261201 AI 2")]
    assert ol.topic_folders(["20261201 AI", "20261201 AI 2"], "AI") == [
        ("20261201", "20261201 AI 2"), ("20261201", "20261201 AI")]
    # 不带号的是另一天的，不算
    assert ol.topic_folders(["20261130 AI", "20261201 AI 2"], "AI") == [("20261130", "20261130 AI")]
    assert ol.topic_folders(["20261201 AI", "20261201 AI 2"], "AI 2") == [("20261201", "20261201 AI 2")]


@pytest.mark.parametrize("rel,ok", [
    ("output/复盘/a.md", True), ("Spark/报告/复盘/a.md", True), ("output/复盘/s/a.md", False),
    ("output/复盘/a.txt", False), ("Spark/报告/复盘/.a.md", False), ("output/a.md", False),
])
def test_is_review_file(rel, ok):
    assert ol.is_review_file(rel) is ok
