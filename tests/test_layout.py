"""core/layout：笔记库目录规则（笔记库分层方案 §2.1、§2.5、§2.6）。两种布局都要认；老布局的行为不变。
全部在临时目录里，不碰真库，不调模型。"""

import json
import os
import unicodedata

import pytest

from core import catalog, clips, discuss, jottings, layout, manifest, review, search_index, settings
from core import subscriptions_store as store
from core import tags, track_translate, vault


def _mk(root, *rels, manifest_for=()):
    for rel in rels:
        os.makedirs(os.path.join(root, *rel.split("/")), exist_ok=True)
    for rel in manifest_for:
        with open(os.path.join(root, *rel.split("/"), ".manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"entries": {}}, f)


@pytest.fixture
def old_spark(tmp_path):
    """老布局：节目在根目录，订阅在 信息跟进/。"""
    sp = str(tmp_path / "Spark")
    _mk(sp, "Dwarkesh/notes", "All-In Summit 2026/专题A", "信息跟进/a16z", "信息跟进/简报", "剪藏", "论文", "笔记",
        "旧版产物", manifest_for=("Dwarkesh", "All-In Summit 2026", "All-In Summit 2026/专题A", "信息跟进/a16z"))
    return sp


@pytest.fixture
def new_spark(tmp_path):
    """新布局：会议/、播客/、信息/。"""
    sp = str(tmp_path / "Spark")
    _mk(sp, "播客/Dwarkesh/notes", "会议/All-In Summit 2026/专题A", "信息/a16z", "信息/简报", "剪藏", "论文", "笔记",
        manifest_for=("播客/Dwarkesh", "会议/All-In Summit 2026", "会议/All-In Summit 2026/专题A", "信息/a16z"))
    return sp


# ---------------------------------------------------------------- 常量和别处一致

def test_常量跟各模块一致():
    assert layout.SPARK_DIRNAME == vault.SPARK_DIRNAME
    assert layout.MANIFEST_NAME == os.path.basename(manifest.path("/x"))
    from core import output_layout
    assert set(layout.OTHER_TOP_DIRS) == ({d.rsplit("/", 1)[-1] for d in clips.CLIP_DIRS} | {jottings.DIRNAME}
                                          | {output_layout.REPORTS_DIR} | {layout.VAULT_DIRNAME})
    from core import vault_box
    assert layout.VAULT_DIRNAME == vault_box.VAULT_DIR[1] and vault_box.VAULT_DIR[0] == layout.SPARK_DIRNAME
    assert set(layout.RESERVED_NAMES) == {"会议", "播客", "信息", "信息跟进", "剪藏", "论文", "笔记", "简报", "报告", "保险箱"}
    # 老名字的常量值不变（第 2 批的调用方还按它拼路径）
    assert store.TRACK_DIRNAME == catalog.TRACK_DIRNAME == "信息跟进"
    assert clips.FEED_DIR == track_translate.TRACK_DIR == "Spark/信息跟进"
    assert set(clips.FEED_DIRS) == set(track_translate.TRACK_DIRS) == {"Spark/信息", "Spark/信息跟进"}


# ---------------------------------------------------------------- 只看路径

@pytest.mark.parametrize("rel,layer,show", [
    ("播客/Dwarkesh/notes/x.md", "series", "播客/Dwarkesh"),
    ("会议/AI Ascent 2026/专题/speech/1.md", "summit", "会议/AI Ascent 2026"),
    ("信息/a16z/x.md", "track", "信息/a16z"),
    ("信息跟进/a16z/x.md", "track", "信息跟进/a16z"),
    ("Dwarkesh/notes/x.md", "legacy", "Dwarkesh"),
    ("Dwarkesh", "legacy", "Dwarkesh"),
    ("剪藏/x.md", "other", ""),
    ("播客", "series", ""),
    ("会议/.hidden/x.md", "summit", ""),
    (".tags.json", "", ""),
    ("", "", ""),
])
def test_layer_of_和_show_of(rel, layer, show):
    assert layout.layer_of(rel) == layer
    assert layout.show_of(rel) == show
    assert layout.show_label(rel) == (show.rsplit("/", 1)[-1] if show else "")


def test_spark_rel():
    assert layout.spark_rel("Spark/播客/X/a.md") == "播客/X/a.md"
    assert layout.spark_rel("Spark") == ""
    assert layout.spark_rel("output/x.md") is None
    assert layout.spark_rel("Sparkle/x") is None


def test_信息订阅文件夹和文章_新老名字都认():
    for top in ("信息", "信息跟进"):
        assert layout.is_track_folder(f"{top}/a16z")
        assert not layout.is_track_folder(f"{top}/简报")
        assert not layout.is_track_folder(f"{top}/.x")
        assert layout.is_track_article(f"{top}/a16z/x.md")
        assert not layout.is_track_article(f"{top}/a16z/a16z.md")
        assert not layout.is_track_article(f"{top}/简报/x.md")
        assert not layout.is_track_article(f"{top}/a16z/notes/x.md")
        assert clips.is_feed_article(f"Spark/{top}/a16z/x.md")
        assert clips.article_folder(f"Spark/{top}/a16z/x.md") == f"Spark/{top}/a16z"
        assert track_translate.is_article_path(f"Spark/{top}/a16z/x.md")
    assert not layout.is_track_folder("播客/a16z")
    assert not clips.is_feed_article("Spark/播客/a16z/x.md")
    assert not clips.is_feed_article("Spark/信息跟进//x.md")
    assert clips.is_feed_article("/Spark/信息跟进/a/x.md")   # 开头的斜杠照原来去掉


def test_classify_show():
    assert layout.classify_show({"content_type": "summit"}) == "summit"
    assert layout.classify_show({"content_type": "series", "event_dates": {"start": "x"}}) == "series"
    assert layout.classify_show({"event_dates": {"start": "2026-01-01"}}) == "summit"
    assert layout.classify_show({}) == "series"
    assert layout.classify_show(None) == "series"
    assert layout.default_parent("summit") == "会议"
    assert layout.default_parent("series") == layout.default_parent("podcast") == "播客"


# ---------------------------------------------------------------- 读磁盘：两种布局

def test_老布局_不分层_信息目录是信息跟进(old_spark, tmp_path):
    assert not layout.is_layered(old_spark)
    assert layout.track_dirname(old_spark) == "信息跟进"
    assert layout.default_show_root(old_spark, "summit") == old_spark
    assert layout.default_show_root(old_spark, "series") == old_spark
    # 旧版产物没有处理记录，不算节目；剪藏等保留名不算
    assert layout.show_dirs(old_spark) == ["All-In Summit 2026", "Dwarkesh"]
    assert layout.track_dirs(old_spark) == ["信息跟进/a16z"]
    assert layout.resolve_show(old_spark, "Dwarkesh") == "Dwarkesh"
    assert layout.resolve_show(old_spark, "没有") == ""
    assert layout.resolve_show(old_spark, "剪藏") == ""
    assert layout.resolve_show(old_spark, "../x") == ""
    # 空库：都不在时照老布局
    empty = str(tmp_path / "空")
    os.makedirs(empty)
    assert layout.track_dirname(empty) == "信息跟进"


def test_新布局_分层_信息目录是信息(new_spark):
    assert layout.is_layered(new_spark)
    assert layout.track_dirname(new_spark) == "信息"
    assert layout.default_show_root(new_spark, "summit") == os.path.join(new_spark, "会议")
    assert layout.default_show_root(new_spark, "series") == os.path.join(new_spark, "播客")
    assert layout.show_dirs(new_spark) == ["会议/All-In Summit 2026", "播客/Dwarkesh"]
    assert layout.track_dirs(new_spark) == ["信息/a16z"]
    assert layout.resolve_show(new_spark, "Dwarkesh") == "播客/Dwarkesh"
    assert layout.resolve_show(new_spark, "All-In Summit 2026") == "会议/All-In Summit 2026"
    assert layout.resolve_show(new_spark, "播客/Dwarkesh") == "播客/Dwarkesh"
    assert layout.resolve_show(new_spark, "播客/没有") == ""
    assert layout.resolve_show(new_spark, "信息/a16z") == ""


def test_只有播客层_信息还叫信息跟进时照实际的(tmp_path):
    sp = str(tmp_path / "Spark")
    _mk(sp, "播客/X", "信息跟进/a")
    assert layout.is_layered(sp)
    assert layout.track_dirname(sp) == "信息跟进"


# ---------------------------------------------------------------- 取名规则（§2.6）

def test_取名_去掉Videos_不重名就用():
    assert layout.show_name("SemiAnalysis - Videos", "podcast", set()) == "SemiAnalysis"
    assert layout.show_name("硅谷101 - Videos", "podcast", {"别的"}) == "硅谷101"


def test_取名_没有Videos_原样返回_重名也不管():
    assert layout.show_name("Lex Fridman", "podcast", {"Lex Fridman"}) == "Lex Fridman"
    assert layout.show_name("a16z", "track", {"a16z"}) == "a16z"
    assert layout.show_name("  x  ", "podcast", set()) == "  x  "
    # 只去末尾这一段，大小写照原样比
    assert layout.show_name("A - videos", "podcast", set()) == "A - videos"
    assert layout.show_name("A - Videos B", "podcast", set()) == "A - Videos B"
    assert layout.show_name(" - Videos", "podcast", set()) == " - Videos"


def test_取名_播客重名加Podcast_再重名接数字():
    assert layout.show_name("a16z - Videos", "podcast", {"a16z"}) == "a16z Podcast"
    assert layout.show_name("a16z - Videos", "series", {"a16z"}) == "a16z Podcast"
    assert layout.show_name("a16z - Videos", "podcast", {"a16z", "a16z Podcast"}) == "a16z Podcast 2"
    assert layout.show_name("a16z - Videos", "podcast", {"a16z", "a16z Podcast", "a16z Podcast 2"}) == "a16z Podcast 3"


def test_取名_信息和会议不加Podcast():
    assert layout.show_name("a16z - Videos", "track", {"a16z"}) == "a16z 2"
    assert layout.show_name("a16z - Videos", "summit", {"a16z", "a16z 2"}) == "a16z 3"
    assert layout.show_name("a16z - Videos", "track", set()) == "a16z"


def test_取名_比较不分大小写_NFC_NFD相同_按清洗后比():
    assert layout.show_name("A16Z - Videos", "podcast", {"a16z"}) == "A16Z Podcast"
    nfd = unicodedata.normalize("NFD", "Café")
    assert layout.show_name("Café - Videos", "podcast", {nfd}) == "Café Podcast"
    assert layout.show_name(nfd + " - Videos", "podcast", {"CAFÉ"}) == nfd + " Podcast"
    assert layout.show_name("AI: Insider - Videos", "podcast", {"AI Insider"}) == "AI: Insider Podcast"
    # 保留名也算已有的
    assert layout.show_name("播客 - Videos", "podcast", layout.taken_names("", [])) == "播客 Podcast"
    assert layout.show_name("信息跟进 - Videos", "track", layout.taken_names("", [])) == "信息跟进 2"


def test_taken_names_两种布局和订阅(old_spark, tmp_path):
    subs = [{"name": "某订阅", "folder": "/x/Spark/信息跟进/某订阅文件夹"}, {"name": "", "folder": ""}, "坏的"]
    got = layout.taken_names(old_spark, subs)
    assert {"Dwarkesh", "All-In Summit 2026", "a16z", "旧版产物", "某订阅", "某订阅文件夹"} <= got
    assert set(layout.RESERVED_NAMES) <= got
    assert "专题A" not in got and "notes" not in got
    new = str(tmp_path / "新" / "Spark")
    _mk(new, "会议/M", "播客/P", "信息/T", "老位置")
    assert {"M", "P", "T", "老位置"} <= layout.taken_names(new, [])


# ---------------------------------------------------------------- 订阅：默认位置和取名

@pytest.fixture
def store_file(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "STORE_PATH", str(tmp_path / "subscriptions.json"))


def test_default_folder_老布局不变(old_spark):
    assert store.default_folder(old_spark, "Dwarkesh", "podcast") == os.path.join(old_spark, "Dwarkesh")
    assert store.default_folder(old_spark, "AI: Insider", "track") == os.path.join(old_spark, "信息跟进", "AI Insider")


def test_default_folder_新布局(new_spark):
    assert store.default_folder(new_spark, "新节目", "podcast") == os.path.join(new_spark, "播客", "新节目")
    assert store.default_folder(new_spark, "新订阅", "track") == os.path.join(new_spark, "信息", "新订阅")
    # 设置给的分层默认目录（Spark/播客）：直接放在下面，不再套一层
    assert store.default_folder(os.path.join(new_spark, "播客"), "新节目", "podcast") == \
        os.path.join(new_spark, "播客", "新节目")


def test_add_老布局_没有Videos的名字行为不变(old_spark, store_file):
    p = store.add(url="https://y/1", name="Dwarkesh", category="", output_dir=old_spark,
                  source_type="youtube", kind="podcast")
    # 重名但原名没有「 - Videos」：照原来，跟已有节目共用文件夹
    assert (p["name"], p["folder"]) == ("Dwarkesh", os.path.join(old_spark, "Dwarkesh"))
    t = store.add(url="https://r/1", name="AI: Insider", category="", output_dir=old_spark, source_type="rss")
    assert (t["name"], t["folder"]) == ("AI: Insider", os.path.join(old_spark, "信息跟进", "AI Insider"))
    with pytest.raises(store.DuplicateSubscription):
        store.add(url="https://y/1", name="别的 - Videos", category="", output_dir=old_spark,
                  source_type="youtube", kind="podcast")
    assert [s["name"] for s in store.list_all()] == ["Dwarkesh", "AI: Insider"]


def test_add_Videos去掉_跟信息订阅重名加Podcast(old_spark, store_file):
    p = store.add(url="https://y/a16z", name="a16z - Videos", category="", output_dir=old_spark,
                  source_type="youtube", kind="podcast")
    assert (p["name"], p["folder"]) == ("a16z Podcast", os.path.join(old_spark, "a16z Podcast"))
    q = store.add(url="https://y/a16z-2", name="a16z - Videos", category="", output_dir=old_spark,
                  source_type="youtube", kind="podcast")
    assert q["name"] == "a16z Podcast 2"
    t = store.add(url="https://r/semi", name="SemiAnalysis - Videos", category="", output_dir=old_spark,
                  source_type="rss")
    assert (t["name"], t["folder"]) == ("SemiAnalysis", os.path.join(old_spark, "信息跟进", "SemiAnalysis"))


def test_add_新布局_播客进播客层_信息进信息(new_spark, store_file):
    p = store.add(url="https://y/a16z", name="a16z - Videos", category="", output_dir=new_spark,
                  source_type="youtube", kind="podcast")
    assert (p["name"], p["folder"]) == ("a16z Podcast", os.path.join(new_spark, "播客", "a16z Podcast"))
    # 输出目录是 Spark/播客（设置给的分层默认）时，已有名字照样从整个 Spark/ 算
    q = store.add(url="https://y/dw", name="Dwarkesh - Videos", category="", output_dir=os.path.join(new_spark, "播客"),
                  source_type="youtube", kind="podcast")
    assert (q["name"], q["folder"]) == ("Dwarkesh Podcast", os.path.join(new_spark, "播客", "Dwarkesh Podcast"))
    t = store.add(url="https://r/1", name="新订阅", category="", output_dir=new_spark, source_type="rss")
    assert t["folder"] == os.path.join(new_spark, "信息", "新订阅")


# ---------------------------------------------------------------- 设置的默认输出目录（§2.5）

def test_设置默认目录_老布局都是Spark_新布局按类型(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path))
    sp = tmp_path / "Spark"
    sp.mkdir()
    for m in ("summit", "podcast", "track"):
        assert settings.output_dir(m) == str(sp)
    assert settings.output_dir("notes") == str(tmp_path / "output")
    (sp / "播客").mkdir()
    assert settings.output_dir("summit") == str(sp / "会议")
    assert settings.output_dir("podcast") == str(sp / "播客")
    assert settings.output_dir("track") == str(sp)
    assert settings.describe()["fields"]["storage.podcast_output_dir"]["default"] == str(sp / "播客")
    # 用户填了的照用户的
    settings.save({"storage": {"summit_output_dir": str(tmp_path / "自定")}})
    assert settings.output_dir("summit") == str(tmp_path / "自定")


# ---------------------------------------------------------------- catalog：书架两种布局

def test_catalog_老布局不变(old_spark):
    assert list(catalog.folders(old_spark)) == [
        ("All-In Summit 2026", "top"), ("All-In Summit 2026/专题A", "topic"), ("Dwarkesh", "top"),
        ("信息跟进/a16z", "track"), ("信息跟进/简报", "track"), ("旧版产物", "top")]
    j = lambda *p: os.path.join(old_spark, *p)
    assert catalog.place(j("Dwarkesh"), old_spark) == "top"
    assert catalog.place(j("All-In Summit 2026", "专题A"), old_spark) == "topic"
    assert catalog.place(j("信息跟进", "a16z"), old_spark) == "track"
    assert catalog.place(j("剪藏"), old_spark) is None
    assert catalog.place(j("Dwarkesh", "notes"), old_spark) is None
    assert catalog.inputs(j("Dwarkesh"), old_spark)[1] == "top"


def test_catalog_新布局(new_spark):
    assert list(catalog.folders(new_spark)) == [
        ("会议/All-In Summit 2026", "top"), ("会议/All-In Summit 2026/专题A", "topic"),
        ("信息/a16z", "track"), ("信息/简报", "track"), ("播客/Dwarkesh", "top")]
    j = lambda *p: os.path.join(new_spark, *p)
    assert catalog.place(j("会议"), new_spark) is None
    assert catalog.place(j("播客"), new_spark) is None
    assert catalog.place(j("播客", "Dwarkesh"), new_spark) == "top"
    assert catalog.place(j("会议", "All-In Summit 2026"), new_spark) == "top"
    assert catalog.place(j("会议", "All-In Summit 2026", "专题A"), new_spark) == "topic"
    assert catalog.place(j("播客", "Dwarkesh", "notes"), new_spark) is None
    assert catalog.place(j("信息", "a16z"), new_spark) == "track"
    assert catalog.inputs(j("播客", "Dwarkesh"), new_spark)[:2] == ("Dwarkesh", "top")
    assert catalog.inputs(j("会议", "All-In Summit 2026", "专题A"), new_spark)[1] == "topic"
    assert catalog.inputs(j("信息", "a16z"), new_spark)[1] == "track"


# ---------------------------------------------------------------- 检索分类、讨论来源、复盘来源

@pytest.mark.parametrize("top", ["信息", "信息跟进"])
def test_search_index_kind_of_信息新老名字(top):
    assert search_index.kind_of(f"Spark/{top}/a16z/20260101_x.md") == "信息文章"
    assert search_index.kind_of(f"Spark/{top}/简报/20260101.md") == "简报"


def test_search_index_kind_of_新布局节目():
    assert search_index.kind_of("Spark/播客/Dwarkesh/notes/x.md") == "单集小结"
    assert search_index.kind_of("Spark/会议/M/speech/1.md") == "整理稿"


def test_discuss_来源_两种布局():
    assert discuss._origin("Spark/Dwarkesh/notes/x.md", {}) == "Dwarkesh"
    assert discuss._origin("Spark/播客/Dwarkesh/notes/x.md", {}) == "Dwarkesh"
    assert discuss._origin("Spark/会议/M/speech/1.md", {}) == "M"
    assert discuss._origin("Spark/信息跟进/a16z/x.md", {}) == "a16z"
    assert discuss._origin("Spark/信息/a16z/x.md", {}) == "a16z"
    assert discuss._origin("output/r.md", {}) == "报告"


def _write_manifest(folder, entries):
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, ".manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"entries": entries}, f, ensure_ascii=False)


def _row(eid):
    return {"ok": True, "entry": {"id": eid, "title": eid}, "note_relative_path": f"notes/{eid}.md"}


@pytest.mark.parametrize("layered", [False, True])
def test_review_build_index_两种布局(tmp_path, layered):
    sp = tmp_path / "Spark"
    show = sp / ("播客/Dwarkesh" if layered else "Dwarkesh")
    track = sp / ("信息" if layered else "信息跟进") / "a16z"
    _write_manifest(str(show), {"e1": _row("e1")})
    _write_manifest(str(track), {"t1": _row("t1")})
    (sp / "剪藏").mkdir()
    idx = review.build_index(str(tmp_path))
    show_rel = "Spark/" + ("播客/Dwarkesh" if layered else "Dwarkesh")
    track_rel = "Spark/" + ("信息" if layered else "信息跟进") + "/a16z"
    assert set(idx["items"]) == {(show_rel, "e1"), (track_rel, "t1")}
    assert idx["items"][(show_rel, "e1")]["show"] == "Dwarkesh"
    assert idx["items"][(track_rel, "t1")]["kind"] == "track"
    assert idx["items"][(show_rel, "e1")]["kind"] != "track"
    assert idx["by_path"][f"{show_rel}/notes/e1.md"] == (show_rel, "e1")


def test_tags_简报两种名字都不进(tmp_path, monkeypatch):
    for top in ("信息", "信息跟进"):
        root = tmp_path / top
        brief = root / "Spark" / top / "简报"
        brief.mkdir(parents=True)
        (brief / "20260101.md").write_text("# 简报\n", encoding="utf-8")
        assert all("简报" not in g["folder"] for g in tags._episode_groups(str(root)))


# ---------------------------------------------------------------- 审查补的：超长名、保留名、迁移做了一半

def test_取名_超长名不死循环_后缀不被截掉():
    from core.filenames import sanitize_filename
    assert layout.NAME_MAX == len(sanitize_filename("A" * 500))
    got = layout.show_name("A" * 125 + " - Videos", "track", ["A" * 125])
    assert got.endswith(" 2") and len(got) <= layout.NAME_MAX and sanitize_filename(got) == got
    base = "A" * 115
    # 审查的复现：base + " Podcast" 清洗后被截成「…AAA Podc」，跟截短后的「…AAA Podcast」不重名，直接用它
    got = layout.show_name(base + " - Videos", "podcast", [base, base + " Podcast"])
    assert got.endswith(" Podcast") and len(got) <= layout.NAME_MAX
    got = layout.show_name(base + " - Videos", "podcast", [base, base + " Podcast", got])
    assert got.endswith(" Podcast 2") and len(got) <= layout.NAME_MAX
    # 「 Podcast」本身也要留位置：清洗后不能等于 base
    got = layout.show_name("B" * 118 + " - Videos", "podcast", ["B" * 118])
    assert got.endswith(" Podcast") and layout.name_key(got) != layout.name_key("B" * 118)
    # 一路重名下去
    taken = ["C" * 130] + [layout._suffixed("C" * 130, f" {n}") for n in range(2, 12)]
    assert layout.show_name("C" * 130 + " - Videos", "track", taken).endswith(" 12")


def test_取名_重名到上限抛错不死循环(monkeypatch):
    monkeypatch.setattr(layout, "MAX_NUMBER", 3)
    with pytest.raises(ValueError):
        layout.show_name("x - Videos", "track", ["x", "x 2", "x 3"])


@pytest.mark.parametrize("name", ["播客", "会议", "信息", "信息跟进", "剪藏", "论文", "笔记", "简报"])
def test_取名_保留名接数字(name):
    assert layout.show_name(name, "podcast", set()) == f"{name} 2"
    assert layout.show_name(name, "track", {f"{name} 2"}) == f"{name} 3"


def test_add_保留名不建出播客文件夹_老库不被认成新布局(old_spark, store_file):
    p = store.add(url="https://y/b", name="播客", category="", output_dir=old_spark, source_type="youtube", kind="podcast")
    assert (p["name"], p["folder"]) == ("播客 2", os.path.join(old_spark, "播客 2"))
    t = store.add(url="https://r/i", name="信息", category="", output_dir=old_spark, source_type="rss")
    assert t["folder"] == os.path.join(old_spark, "信息跟进", "信息 2")
    assert not layout.is_layered(old_spark)


def test_default_folder_迁移做了一半_老节目还在根目录就用它(old_spark, store_file):
    os.makedirs(os.path.join(old_spark, "播客", "已搬的"))
    assert layout.is_layered(old_spark)
    assert store.default_folder(old_spark, "Dwarkesh", "podcast") == os.path.join(old_spark, "Dwarkesh")
    assert store.default_folder(os.path.join(old_spark, "播客"), "Dwarkesh", "podcast") == \
        os.path.join(old_spark, "Dwarkesh")
    assert store.default_folder(old_spark, "已搬的", "podcast") == os.path.join(old_spark, "播客", "已搬的")
    assert store.default_folder(old_spark, "全新", "podcast") == os.path.join(old_spark, "播客", "全新")
    p = store.add(url="https://y/dw", name="Dwarkesh", category="", output_dir=old_spark,
                  source_type="youtube", kind="podcast")
    assert p["folder"] == os.path.join(old_spark, "Dwarkesh")


# ---------------------------------------------------------------- 报告层（docs/output目录整理方案.md §2.2）

def test_报告是保留名_不当节目_两种布局(tmp_path):
    assert layout.layer_of("报告") == layout.layer_of("报告/洞察分析/x.md") == "other"
    assert layout.show_of("报告/简报/a.md") == "" and not layout.is_show_folder("报告")
    for spark, extra in ((tmp_path / "old" / "Spark", "Dwarkesh"), (tmp_path / "new" / "Spark", "播客/Y")):
        (spark / "报告" / "洞察分析").mkdir(parents=True)
        (spark / "报告" / ".manifest.json").write_text("{}", encoding="utf-8")
        (spark / extra).mkdir(parents=True)
        assert catalog.place(str(spark / "报告"), str(spark)) is None
        assert not any(r.startswith("报告") for r, _ in catalog.folders(str(spark)))
        assert "报告" not in layout.show_dirs(str(spark))
        assert layout.show_name("报告", "series", ()) != "报告"

