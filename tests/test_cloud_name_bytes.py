"""云端第 1 步第 7b 批：云端按 UTF-8 字节截文件名（docs/云端第1步方案.md 1.1 节末尾）。

ext4 上一个名字最多 255 字节。云端传 max_name_bytes（cloud/public/library.NAME_MAX_BYTES）以后：
- 播客单集（pipeline.episode_base_name、core/manifest.reserve_row）、信息笔记（tracking._unique_relpath）、
  订阅文件夹（core/layout.show_name、core/subscriptions_store.add）的名字都不超过上限，接上 _2、_EN、.md 也不超过；
- 截断不切开字符；同一条内容两次取名得到同一个名字；两条不同的内容截成同一个前缀时不互相覆盖；
- core/atomic 写文件时的临时名（多 37 字节）也不超过 255 字节。
个人版不传参数：名字跟改动前逐字节相同（tests/cloud_name_bytes_before.json 是用改动前的代码录的）。

ext4 的名字长度用替身模拟（_ext4_names：路径里任何一段超过 255 字节就报 ENAMETOOLONG），APFS 上能真建的都真建。
不联网（假的订阅源和模型接口沿用 tests/test_cloud_processing），不碰 ~/.spark 和真实笔记库。
"""

from __future__ import annotations

import builtins
import errno
import io
import json
import os
import unicodedata
from datetime import date

import pytest

from apps.summit import pipeline, tracking
from cloud.public import library
from cloud.public import subscriptions as public_subs
from core import atomic, clip_compose, layout, subscriptions_store
from core import manifest as core_manifest
from core.filenames import fit_bytes, fit_file_name, numbered, sanitize_filename
from tests.test_cloud_processing import (  # noqa: F401  （net、data_root 是 fixture）
    FEED_URL, PODCAST_URL, _personal_vault, _rss, add_sub, all_files, data_root, install_guards, make_policy,
    make_worker, net)

M = library.NAME_MAX_BYTES
F = library.FOLDER_MAX_BYTES     # 订阅文件夹名
EXT4_NAME_MAX = 255
ATOMIC_TMP_EXTRA = len(".") + 32 + len(".tmp")    # core/atomic：<路径>.<uuid4().hex>.tmp
BEFORE = os.path.join(os.path.dirname(__file__), "cloud_name_bytes_before.json")


def nbytes(name: str) -> int:
    return len(os.path.basename(name).encode("utf-8"))


def test_上限给atomic临时名和总结文件留够余量():
    assert M + ATOMIC_TMP_EXTRA <= EXT4_NAME_MAX
    assert F + len(".md") == M          # 节目总结「<文件夹名>.md」
    # 跟 core/atomic 现在的临时名对一下长度
    import inspect
    assert 'f"{path}.{uuid.uuid4().hex}.tmp"' in inspect.getsource(atomic)


# ---------------------------------------------------------------- 按字节截：不切开字符

MIXED = "aé中😀" * 40   # 1、2、3、4 字节的字符轮着来


@pytest.mark.parametrize("limit", range(0, 60))
def test_fit_bytes_不切开字符_是原文的前缀(limit):
    got = fit_bytes(MIXED, limit)
    assert len(got.encode("utf-8")) <= limit
    assert MIXED.startswith(got)
    # 再多一个字符就超：截得不多不少（末尾去掉的只有空白，这串里没有）
    assert len(MIXED[:len(got) + 1].encode("utf-8")) > limit


def test_fit_bytes_没超就原样返回_同一输入同一结果():
    for s in ("", "abc ", "中" * 66, "😀" * 50):
        if len(s.encode()) <= M:
            assert fit_bytes(s, M) is s
    assert fit_bytes("中" * 100, M) == fit_bytes("中" * 100, M) == "中" * 66
    assert fit_bytes("中" * 66 + " 尾", M) == "中" * 66        # 截完去掉末尾空白


def test_numbered_和fit_file_name():
    assert numbered("abc", 2) == "abc_2" and numbered("abc", 2, None) == "abc_2"
    assert numbered("中" * 100, 12, M) == "中" * 65 + "_12"
    assert len(numbered("中" * 100, 12, M).encode()) <= M
    assert fit_file_name("x.md") == "x.md" and fit_file_name("中" * 100 + ".md", None) == "中" * 100 + ".md"
    got = fit_file_name("20251101_" + "😀" * 60 + ".md", M)
    assert got.endswith(".md") and nbytes(got) <= M


def test_NFD的名字_截在码位上_不产生坏的UTF8():
    s = unicodedata.normalize("NFD", "é" * 200)   # 每个是 e + 组合符（1+2 字节）
    for limit in range(1, 40):
        got = fit_bytes(s, limit)
        got.encode("utf-8")
        assert s.startswith(got) and len(got.encode()) <= limit


# ---------------------------------------------------------------- 播客单集

LIMIT = pipeline.transcript_name_bytes(M)   # 文字记录文件名（含 .md）的上限


def _reserve(folder, locks, eid, title, rank, taken=()):
    entry = {"id": eid, "title": title, "publish_date": "20251101"}
    return core_manifest.reserve_row(
        folder, eid, entry=entry, rank=rank,
        name=lambda r: pipeline.episode_base_name("series", entry, title, r, max_name_bytes=M),
        subdir="transcripts", taken=taken, locks_dir=locks, max_name_bytes=LIMIT)


def _derived(rel: str) -> list[str]:
    """一条的文字记录派生出来的所有文件名：transcripts/、speech/、speech/…_EN.md、notes/。"""
    base = os.path.basename(rel)
    return [rel, os.path.join("speech", base), os.path.join("speech", os.path.splitext(base)[0] + "_EN.md"),
            os.path.join("notes", pipeline.episode_note_name(rel))]


def _write_all(folder: str, rels: list[str]) -> None:
    """真建（用 core/atomic，临时名也要建得出来），并核对每个名字连临时名都不超过 255 字节。"""
    for rel in rels:
        assert nbytes(rel) <= M, rel
        assert nbytes(rel) + ATOMIC_TMP_EXTRA <= EXT4_NAME_MAX, rel
        path = os.path.join(folder, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        atomic.write_text(path, rel)
        assert os.path.isfile(path)


@pytest.mark.parametrize("ch", ["中", "😀", "a", "é"])
def test_播客单集_长标题_文件名和派生的名字都不超过上限(tmp_path, ch):
    folder, locks = str(tmp_path / "show"), str(tmp_path / "locks")
    os.makedirs(folder)
    title = ch * 300
    res = _reserve(folder, locks, "e1", title, 1)
    names = _derived(res.relative_path)
    assert all(nbytes(n) <= M for n in names)
    assert nbytes(res.relative_path) <= LIMIT
    assert os.path.basename(res.relative_path).startswith("20251101_" + ch)
    _write_all(folder, names)


def test_播客单集_同名的两期_第二期接_2_都不超过上限_各是各的文件(tmp_path):
    folder, locks = str(tmp_path / "show"), str(tmp_path / "locks")
    os.makedirs(folder)
    title = "中" * 100
    a = _reserve(folder, locks, "e1", title, 1)
    b = _reserve(folder, locks, "e2", title, 2)
    assert a.relative_path != b.relative_path
    assert os.path.splitext(b.relative_path)[0].endswith("_2")
    for r in (a, b):
        _write_all(folder, _derived(r.relative_path))
    assert len(os.listdir(os.path.join(folder, "transcripts"))) == 2


def test_播客单集_重名很多_接到两位数也不超过上限_互不相同(tmp_path):
    folder, locks = str(tmp_path / "show"), str(tmp_path / "locks")
    os.makedirs(folder)
    rels = [_reserve(folder, locks, f"e{i}", "😀" * 80, i).relative_path for i in range(1, 15)]
    assert len(set(rels)) == 14
    assert os.path.splitext(rels[-1])[0].endswith("_14")
    for rel in rels:
        _write_all(folder, _derived(rel))


def test_播客单集_标题不同但截成同一个前缀_不互相覆盖(tmp_path):
    folder, locks = str(tmp_path / "show"), str(tmp_path / "locks")
    os.makedirs(folder)
    a = _reserve(folder, locks, "e1", "中" * 100 + "甲", 1)
    b = _reserve(folder, locks, "e2", "中" * 100 + "乙", 2)
    assert a.relative_path != b.relative_path
    _write_all(folder, [a.relative_path, b.relative_path])
    assert {open(os.path.join(folder, r), encoding="utf-8").read() for r in (a.relative_path, b.relative_path)} == \
        {a.relative_path, b.relative_path}


def test_播客单集_截短的名字刚好撞上别人记着的名字_接着往下编号(tmp_path):
    folder, locks = str(tmp_path / "show"), str(tmp_path / "locks")
    os.makedirs(folder)
    first = pipeline.episode_base_name("series", {"publish_date": "20251101"}, "中" * 100, 1, max_name_bytes=M)
    taken = {first, numbered(first, 2, LIMIT - 3)}
    res = _reserve(folder, locks, "e9", "中" * 100, 9, taken=taken)
    assert os.path.splitext(os.path.basename(res.relative_path))[0] not in taken
    assert os.path.splitext(res.relative_path)[0].endswith("_3") and nbytes(res.relative_path) <= LIMIT


def test_播客单集_同一条再取一次名_名字不变(tmp_path):
    folder, locks = str(tmp_path / "show"), str(tmp_path / "locks")
    os.makedirs(folder)
    a = _reserve(folder, locks, "e1", "中" * 100, 1)
    _reserve(folder, locks, "e2", "中" * 100, 2)
    again = _reserve(folder, locks, "e1", "中" * 100, 1)
    assert again.relative_path == a.relative_path
    entry = {"publish_date": "20251101"}
    assert pipeline.episode_base_name("series", entry, "中" * 100, 1, max_name_bytes=M) == \
        pipeline.episode_base_name("series", entry, "中" * 100, 1, max_name_bytes=M)


def test_播客单集_没有reserve_name的老路径_接序号也不超过上限():
    """_process_entry 里 job.reserve_name 为 None 时自己接 _2（process_job 总会给 reserve_name，这里只核对拼法）。"""
    stem_limit = LIMIT - len(".md")
    base = pipeline.episode_base_name("summit", {}, "中" * 100, 3, max_name_bytes=M)
    assert base.startswith("003_") and len(base.encode()) <= stem_limit
    assert len(numbered(base, 2, stem_limit).encode()) <= stem_limit


# ---------------------------------------------------------------- 信息笔记

@pytest.mark.parametrize("ch", ["中", "😀", "a"])
def test_信息笔记_长标题加重名后缀_不超过上限_能真建(tmp_path, ch):
    folder = str(tmp_path / "feed")
    os.makedirs(folder)
    name = fit_file_name(clip_compose.file_name(ch * 200, date(2025, 11, 1)), M)
    got = []
    for _ in range(12):
        rel = tracking._unique_relpath(folder, name, set(got), max_name_bytes=M)
        got.append(rel)
        _write_all(folder, [rel])
    assert len(set(got)) == 12
    assert all(r.endswith(".md") for r in got)


def test_信息笔记_标题不同但截成同一个前缀_看磁盘也不覆盖(tmp_path):
    folder = str(tmp_path / "feed")
    os.makedirs(folder)
    a = fit_file_name(clip_compose.file_name("😀" * 60, date(2025, 11, 1)), M)
    b = fit_file_name(clip_compose.file_name("😀" * 59 + "😁", date(2025, 11, 1)), M)
    assert a == b                                  # 截成了同一个名字
    ra = tracking._unique_relpath(folder, a, set(), max_name_bytes=M)
    _write_all(folder, [ra])
    rb = tracking._unique_relpath(folder, b, set(), max_name_bytes=M)   # 记录里没有，靠磁盘上的文件避开
    assert rb != ra and nbytes(rb) <= M


# ---------------------------------------------------------------- 订阅文件夹

@pytest.mark.parametrize("raw, kind, taken", [
    ("中" * 100, "podcast", []),
    ("中" * 100 + " - Videos", "podcast", ["中" * 100]),
    ("中" * 100 + " - Videos", "podcast", ["中" * 65, "中" * 63 + " Podcast"]),
    ("中" * 100 + " - Videos", "track", ["中" * 65]),
    ("😀" * 80, "track", []),
    ("播客", "track", []),
], ids=["中文100", "Videos后缀_重名加Podcast", "Videos后缀_再重名接2", "信息_重名接2", "emoji", "保留名"])
def test_show_name_传上限_清洗后不超过上限(tmp_path, raw, kind, taken):
    got = layout.show_name(raw, kind, taken, max_bytes=F)
    folder = sanitize_filename(got)
    assert len(folder.encode()) <= F
    assert layout.name_key(got) not in {layout.name_key(t) for t in taken} | {layout.name_key(r) for r in layout.RESERVED_NAMES}
    os.makedirs(tmp_path / folder)
    _write_all(str(tmp_path / folder), [folder + ".md"])   # 节目总结跟文件夹同名


def test_show_name_截短后撞上另一个长名字_不共用它的文件夹():
    taken = ["中" * 65]                # 已有节目（另一个长名字截出来的）
    got = layout.show_name("中" * 100, "podcast", taken, max_bytes=F)
    assert got == "中" * 65 + " 2"
    # 名字本来就不超过上限：跟不传一样，同名照第 5 条共用
    assert layout.show_name("AI Weekly", "podcast", ["AI Weekly"], max_bytes=F) == "AI Weekly"
    assert layout.show_name("AI Weekly - Videos", "podcast", ["AI Weekly"], max_bytes=F) == "AI Weekly Podcast"


def test_云端加订阅_长名字_文件夹不超过上限_两个长名字不共用文件夹(data_root):
    a = add_sub(data_root, "https://pod.example.com/a", "中" * 100 + "甲", "podcast")
    b = add_sub(data_root, "https://pod.example.com/b", "中" * 100 + "乙", "podcast")
    c = add_sub(data_root, "https://news.example.com/c", "资" * 100, "track")
    for sub in (a, b, c):
        assert nbytes(sub["folder"]) <= F
        os.makedirs(sub["folder"])
        _write_all(sub["folder"], [os.path.basename(sub["folder"]) + ".md"])
    assert a["folder"] != b["folder"]
    lib = library.locate(str(data_root))
    again = public_subs.get(lib, a["id"])
    assert again["folder"] == a["folder"] and again["name"] == a["name"]


# ---------------------------------------------------------------- 整条流程：ext4 的名字长度替身

def _ext4_names(monkeypatch, root: str) -> list[str]:
    """root 下的路径只要有一段超过 255 字节就报 ENAMETOOLONG（ext4 的 NAME_MAX）。返回被拦下的路径。"""
    hit: list[str] = []
    root = os.path.realpath(root)

    def check(path):
        if isinstance(path, int):
            return
        p = os.path.realpath(os.fsdecode(path)) if os.path.isabs(os.fsdecode(path)) else os.fsdecode(path)
        if not p.startswith(root):
            return
        for part in p.split(os.sep):
            if len(part.encode("utf-8", "surrogateescape")) > EXT4_NAME_MAX:
                hit.append(p)
                raise OSError(errno.ENAMETOOLONG, "File name too long", p)

    def wrap(fn, n):
        def f(*a, **k):
            for x in a[:n]:
                check(x)
            return fn(*a, **k)
        return f

    real_open = builtins.open
    monkeypatch.setattr(builtins, "open", wrap(real_open, 1))
    monkeypatch.setattr(io, "open", wrap(real_open, 1))
    for name, n in (("open", 1), ("mkdir", 1), ("rename", 2), ("replace", 2), ("link", 2)):
        monkeypatch.setattr(os, name, wrap(getattr(os, name), n))
    return hit


def test_ext4替身_超过255字节就拒_atomic的临时名也算在里面(tmp_path, monkeypatch):
    hit = _ext4_names(monkeypatch, str(tmp_path))
    with pytest.raises(OSError) as e:
        open(tmp_path / ("中" * 86), "w")          # 258 字节
    assert e.value.errno == errno.ENAMETOOLONG
    name = "a" * 220 + ".md"                       # 文件名 223 字节能建，临时名 260 字节建不出来
    with pytest.raises(OSError):
        atomic.write_text(str(tmp_path / name), "x")
    atomic.write_text(str(tmp_path / ("a" * (EXT4_NAME_MAX - ATOMIC_TMP_EXTRA - 3) + ".md")), "x")
    assert len(hit) == 2


def _long_items(host: str) -> list[dict]:
    titles = ["中" * 100, "中" * 100, "中" * 100 + "乙", "😀" * 70, "Plain episode"]
    return [{"title": t, "link": f"https://{host}/p/{i}", "date": "Sat, 01 Nov 2025 10:00:00 GMT"}
            for i, t in enumerate(titles)]


def test_云端整条流程_长中文标题_ext4上都写得出来_再跑一轮不重复(data_root, net, monkeypatch):
    net.feeds[PODCAST_URL] = _rss("长名字播客", _long_items("pod.example.com"))
    net.feeds[FEED_URL] = _rss("长名字资讯", _long_items("news.example.com"))
    pod = add_sub(data_root, PODCAST_URL, "播" * 100, "podcast")
    feed = add_sub(data_root, FEED_URL, "资" * 100, "track")
    hit = _ext4_names(monkeypatch, str(data_root))
    g = install_guards(monkeypatch)

    rows = make_worker(data_root, max_items=10).run_once()

    assert g.hits == [] and hit == []
    assert [r["status"] for r in rows] == ["ok", "ok"], rows
    assert [r["processed"] for r in rows] == [5, 5], rows
    for sub in (pod, feed):
        files = [f for f in all_files(sub["folder"]) if not f.startswith(".cache")]
        assert all(nbytes(f) <= M for f in files), files
        assert nbytes(sub["folder"]) <= F
        m = core_manifest.load(sub["folder"])
        rels = [r["relative_path"] for r in m["entries"].values() if r.get("ok")]
        assert len(rels) == len(set(rels)) == 5
        for r in rels:
            assert os.path.isfile(os.path.join(sub["folder"], r))
    snapshot = {s["folder"]: all_files(s["folder"]) for s in (pod, feed)}

    rows = make_worker(data_root, max_items=10).run_once()
    assert [r["processed"] for r in rows] == [0, 0], rows
    for folder, files in snapshot.items():
        assert [f for f in all_files(folder) if not f.startswith(".cache")] == \
            [f for f in files if not f.startswith(".cache")]


# ---------------------------------------------------------------- 个人版：跟改动前逐字节相同

with open(BEFORE, encoding="utf-8") as _f:
    REC = json.load(_f)

# 跟录的时候用的输入一样（录法见 cloud_name_bytes_before.json 的各项）
TITLES = ["Short title", "a" * 300, "中" * 100, "😀" * 70, 'A: b/c? "d" <e> | f*g', "中" * 79 + " 尾巴",
          unicodedata.normalize("NFD", "Café " * 40), "  .hidden  ", "", "x" * 119 + " y", "中文 " * 50]
SHOWS = [("中" * 100, "podcast", []), ("中" * 100 + " - Videos", "podcast", ["中" * 100]),
         ("中" * 100 + " - Videos", "track", ["中" * 100]), ("播客", "track", []),
         ("AI Weekly - Videos", "podcast", ["AI Weekly", "AI Weekly Podcast"]),
         ("a" * 200 + " - Videos", "podcast", ["a" * 200]), ("😀" * 80, "track", []), ("Plain", "podcast", ["Plain"])]
RSS_TITLES = ["中" * 100, "中" * 100, "😀" * 70, "Plain episode", "a" * 150]


def test_个人版_清洗和取名函数_跟改动前逐字节相同(tmp_path):
    assert [sanitize_filename(t) for t in TITLES] == REC["sanitize"]
    assert [sanitize_filename(t, 80) for t in TITLES] == REC["sanitize80"]
    assert [layout.show_name(r, k, t) for r, k, t in SHOWS] == REC["show_name"]
    assert [clip_compose.file_name(t or "x", date(2025, 11, 1)) for t in TITLES] == REC["clip_name"]
    folder = str(tmp_path / "f")
    os.makedirs(folder)
    got = []
    for t in TITLES:
        n = clip_compose.file_name(t or "x", date(2025, 11, 1))
        got.append([tracking._unique_relpath(folder, n, set()), tracking._unique_relpath(folder, n, {n}),
                    tracking._unique_relpath(folder, n, {n, n[:-3] + "_2.md"})])
    assert got == REC["unique_relpath"]
    show = str(tmp_path / "show")
    os.makedirs(show)
    got = []
    for i, t in enumerate(TITLES):
        entry = {"publish_date": "20251101"}
        nm = lambda r, t=t, entry=entry: pipeline.episode_base_name("series", entry, t, r)   # noqa: E731
        a = core_manifest.reserve_row(show, f"a{i}", entry={"id": f"a{i}"}, rank=1, name=nm, subdir="transcripts",
                                      locks_dir=str(tmp_path / "locks"))
        b = core_manifest.reserve_row(show, f"b{i}", entry={"id": f"b{i}"}, rank=2, name=nm, subdir="transcripts",
                                      taken={nm(1) + "_2"}, locks_dir=str(tmp_path / "locks"))
        got.append([a.relative_path, b.relative_path])
    assert got == REC["reserve_row"]


def test_个人版_整条流程的文件名_跟改动前逐字节相同(tmp_path, net):
    spark = _personal_vault(tmp_path)
    items = [{"title": t, "link": f"https://pod.example.com/p/{i}", "date": "Sat, 01 Nov 2025 10:00:00 GMT"}
             for i, t in enumerate(RSS_TITLES)]
    net.feeds[PODCAST_URL] = _rss("长名字播客", items)
    net.feeds[FEED_URL] = _rss("长名字资讯", [dict(it, link=it["link"].replace("pod.", "news.")) for it in items])
    llm = make_policy().model.llm()
    pname = "播" * 100
    psub = subscriptions_store.add(url=PODCAST_URL, name=pname, category="未分类", output_dir=spark,
                                   source_type="rss", kind="podcast")
    entries = tracking.podcast_entries(psub)["entries"]
    new = tracking.find_new(psub, entries, only_newer=True)
    pipeline.process_job(
        summit_title=os.path.basename(psub["folder"]), source_url=PODCAST_URL, entries=new,
        output_base_dir=os.path.dirname(psub["folder"]), backend=llm["backend"], api_key=llm["api_key"],
        model=llm["model"], api_base=llm["api_base"], overall_model="", lang_prefs=["en"], do_summary=True,
        do_overall_summary=True, do_speaker_label=True, do_speech_script=True, speech_lang_mode="bilingual",
        skip_existing=True, content_type="series", summary_length="medium", index_title=pname, host_name="")
    assert [psub["name"], os.path.relpath(psub["folder"], spark)] == REC["podcast_sub"]
    assert [f for f in all_files(psub["folder"]) if not f.startswith((".cache", "logs/"))] == REC["podcast_files"]
    tsub = subscriptions_store.add(url=FEED_URL, name="资" * 100, category="未分类", output_dir=spark, source_type="rss")
    new = tracking.find_new(tsub, tracking.list_entries(tsub)["entries"])
    tracking.run_batch([(tsub, [e["id"] for e in new])], output_dir=spark, llm=llm, make_brief=False)
    assert [tsub["name"], os.path.relpath(tsub["folder"], spark)] == REC["track_sub"]
    assert [f for f in all_files(tsub["folder"]) if not f.startswith((".cache", "logs/"))] == REC["track_files"]
    # 录下的名字里确实有超过 ext4 上限的（个人版不改，见 test_cloud_fs_differences 的 xfail）
    assert max(len(os.path.basename(f).encode()) for f in REC["podcast_files"]) > EXT4_NAME_MAX
