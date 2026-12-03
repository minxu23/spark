"""云端第 7 批：APFS 和 ext4 的文件系统差别（docs/云端第1步方案.md 1.1 节末尾「文件系统的差别」）。

APFS（开发机）不分大小写、不分 NFC/NFD，一个名字最多 255 个字符；云主机的 ext4 两样都分，一个名字最多 255 字节。
这里不在 Linux 上跑：用本机临时目录（能建出来就真建），建不出来的用替身模拟 ext4 的行为
（os.listdir 同时返回只差大小写或 NFC/NFD 的两个名字；os.path.exists、isdir 逐字比对名字）。

标了 xfail(strict=True) 的是查到的现状问题（在 core/、apps/ 里，这一批不改）：
修好以后这些用例会变成「意外通过」而报错，到时把标记去掉。
名字长度：第 7b 批起云端传字节上限（cloud/public/library.NAME_MAX_BYTES），云端那一侧的用例不再 xfail；
个人版不传、不改，那一侧照旧标 xfail。详细的用例在 tests/test_cloud_name_bytes.py。

不联网，不碰 ~/.spark 和真实笔记库。
"""

from __future__ import annotations

import os
import unicodedata

import pytest

from apps.summit import pipeline, tracking
from cloud.public import library
from core import cable_sync, clip_compose, layout, output_layout
from core import manifest as core_manifest
from core import paths as core_paths
from core import subscriptions_store
from core.api_v1 import sync as api_sync
from core.filenames import sanitize_filename

NFC = unicodedata.normalize("NFC", "Café")
NFD = unicodedata.normalize("NFD", "Café")
EXT4_NAME_MAX = 255   # 字节（ext4 的 NAME_MAX）
ATOMIC_TMP_EXTRA = 37  # core/atomic 先写「<文件名>.<32 位十六进制>.tmp」


def test_两种写法确实不同():
    assert NFC != NFD and NFC.encode() != NFD.encode()
    assert unicodedata.normalize("NFC", NFD) == NFC


# ---------------------------------------------------------------- 替身：按 ext4 的规矩逐字比对名字

def _ext4_view(monkeypatch, root: str):
    """os.path.exists / isdir 换成「每一段都要跟 os.listdir 返回的名字逐字相同」。只管 root 下面的路径。"""
    real_exists, real_isdir, real_listdir = os.path.exists, os.path.isdir, os.listdir

    def literal(path: str) -> bool:
        path = os.path.abspath(path)
        if not path.startswith(root + os.sep):
            return real_exists(path)
        cur = root
        for part in os.path.relpath(path, root).split(os.sep):
            try:
                if part not in real_listdir(cur):
                    return False
            except OSError:
                return False
            cur = os.path.join(cur, part)
        return True

    monkeypatch.setattr(os.path, "exists", lambda p: literal(os.fspath(p)) and real_exists(p))
    monkeypatch.setattr(os.path, "isdir", lambda p: literal(os.fspath(p)) and real_isdir(p))


# ---------------------------------------------------------------- 方案 1.1 节列的几处：折叠后再比，宁可多拒

def test_cable_sync_fold_跳过规则不分大小写和NFC_NFD():
    assert cable_sync._fold(NFD.upper()) == cable_sync._fold(NFC.lower())
    for name in (".EDITS.JSON", ".DS_Store", "X.LOG", "a.TMP"):
        assert cable_sync._skip(name)
    assert cable_sync._skip_dir("LOGS") and cable_sync._skip_dir(".Cache")
    # 写法检查按折叠比：spark/ 也算在范围里（宁可多认），是否真在磁盘上由 _on_disk 逐字核对
    assert cable_sync.is_synced_path("spark/x.md") and cable_sync.is_synced_path("Spark/x.md")
    assert not cable_sync.is_synced_path("Spark/LOGS/x.md")


def test_on_disk_逐字核对_真建的目录(tmp_path):
    root = str(tmp_path)
    os.makedirs(os.path.join(root, "Spark", NFC))
    open(os.path.join(root, "Spark", NFC, "a.md"), "w").close()
    assert api_sync._on_disk(root, f"Spark/{NFC}/a.md", {})
    assert not api_sync._on_disk(root, f"Spark/{NFD}/a.md", {})    # APFS 上能打开，这里照样拒
    assert not api_sync._on_disk(root, f"spark/{NFC}/a.md", {})
    assert not api_sync._on_disk(root, f"Spark/{NFC}/A.md", {})


def test_on_disk_ext4上两个只差写法的名字并存_各认各的(tmp_path, monkeypatch):
    root = str(tmp_path)
    listing = {root: ["Spark", "spark"], os.path.join(root, "Spark"): [NFC, NFD],
               os.path.join(root, "Spark", NFC): ["a.md"], os.path.join(root, "Spark", NFD): ["b.md"]}
    monkeypatch.setattr(os, "listdir", lambda p: listing[p])
    assert api_sync._on_disk(root, f"Spark/{NFC}/a.md", {})
    assert api_sync._on_disk(root, f"Spark/{NFD}/b.md", {})
    assert not api_sync._on_disk(root, f"Spark/{NFC}/b.md", {})
    assert not api_sync._on_disk(root, f"Spark/{NFD}/a.md", {})


def test_layout_name_key_和show_name_重名按折叠算():
    assert layout.name_key(NFD + " Weekly") == layout.name_key(NFC.upper() + " WEEKLY")
    taken = {NFD.lower() + " weekly"}
    assert layout.show_name(f"{NFC} Weekly - Videos", "podcast", taken) == f"{NFC} Weekly Podcast"
    assert layout.show_name(f"{NFC} Weekly - Videos", "track", taken) == f"{NFC} Weekly 2"
    # 保留名换个大小写、NFD 也认成保留名，不会建出 Spark/播客/ 这类文件夹
    assert layout.show_name(unicodedata.normalize("NFD", "播客"), "track", ()) != "播客"


def test_output_layout_folder_name_重名按折叠算():
    assert output_layout.folder_name("20251101", NFC, [f"20251101 {NFD.upper()}"]) == f"20251101 {NFC} 2"


def test_manifest_锁名和同一目录的判断_按折叠算(tmp_path):
    a = tmp_path / NFC
    a.mkdir()
    # 同一个文件夹换写法是同一把锁（APFS 上本来就是同一个文件夹）；ext4 上两个不同的文件夹也会共用一把：只是多排队，不会放错
    assert core_manifest.lock_key(str(tmp_path / NFC)) == core_manifest.lock_key(str(tmp_path / NFD.upper()))
    assert core_paths.same_dir_key(str(tmp_path / NFC)) == core_paths.same_dir_key(str(tmp_path / NFD))


def test_manifest_锁文件名只由折叠后的键算_不依赖磁盘上的写法(tmp_path):
    locks = str(tmp_path / "locks")
    f1 = core_manifest._lock_file(core_manifest.lock_key(str(tmp_path / "Show")), locks)
    f2 = core_manifest._lock_file(core_manifest.lock_key(str(tmp_path / "SHOW")), locks)
    assert f1 == f2 and os.path.basename(f1).isascii()


# ---------------------------------------------------------------- 名字长度：ext4 按字节，APFS 按字符

def test_信息笔记的文件名_最长也不超过255字节():
    from datetime import date
    for ch in ("中", "😀", "a"):
        name = clip_compose.file_name(ch * 200, date(2025, 11, 1))
        assert len(name.encode("utf-8")) <= EXT4_NAME_MAX - len("_99"), (ch, len(name.encode()))


def test_信息笔记_云端传上限_连重名后缀和atomic临时名都不超过255字节(tmp_path):
    from datetime import date
    m = library.NAME_MAX_BYTES
    folder = str(tmp_path / "feed")
    os.makedirs(folder)
    for ch in ("中", "😀", "a"):
        name = clip_compose.file_name(ch * 200, date(2025, 11, 1))
        got = tracking._unique_relpath(folder, name, {f"{name[:-3]}_{n}.md" for n in range(1, 99)} | {name},
                                       max_name_bytes=m)
        assert len(got.encode("utf-8")) + ATOMIC_TMP_EXTRA <= EXT4_NAME_MAX, got


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="现状问题（个人版不改）：信息笔记文件名最长 252 字节，"
                                       "core/atomic 写文件时的临时名再多 37 字节；标题全是 4 字节字符（emoji）时超过 255 字节")
def test_信息笔记_个人版_4字节字符的长标题_atomic临时名超过255字节():
    from datetime import date
    name = clip_compose.file_name("😀" * 200, date(2025, 11, 1))
    assert len(name.encode("utf-8")) + ATOMIC_TMP_EXTRA <= EXT4_NAME_MAX


def test_报告文件夹名_按字节截():
    name = output_layout.folder_name("20251101", "中" * 200, [])
    assert len(name.encode("utf-8")) <= output_layout.FOLDER_MAX_BYTES <= EXT4_NAME_MAX


def test_播客单集文件名_云端传上限_中文长标题加重名后缀_不超过255字节(tmp_path):
    m = library.NAME_MAX_BYTES
    title = "中" * 100
    entry = {"id": "e2", "publish_date": "20251101"}

    def name_for(rank):
        return pipeline.episode_base_name("series", entry, title, rank, max_name_bytes=m)

    folder = str(tmp_path / "show")
    os.makedirs(folder)
    res = core_manifest.reserve_row(folder, "e2", entry=entry, rank=2, name=name_for, subdir="transcripts",
                                    taken={name_for(1)}, locks_dir=str(tmp_path / "locks"),
                                    max_name_bytes=pipeline.transcript_name_bytes(m))
    stem = os.path.splitext(os.path.basename(res.relative_path))[0]
    assert stem.endswith("_2")
    for name in (stem + ".md", stem + "_EN.md"):     # 文字记录、英文整理稿
        assert len(name.encode("utf-8")) + ATOMIC_TMP_EXTRA <= EXT4_NAME_MAX


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="现状问题（个人版不改）：播客单集文件名按 80 个字符截"
                                       "（apps/summit/pipeline.episode_base_name、core/manifest.reserve_row 再接 _2），"
                                       "全中文标题加重名后缀超过 ext4 的 255 字节")
def test_播客单集文件名_中文长标题加重名后缀_不超过255字节(tmp_path):
    title = "中" * 100

    def name_for(rank):
        return f"2025-11-01_{sanitize_filename(title, 80)}"   # 同 pipeline.process_job 里 series 的 name_for

    folder = str(tmp_path / "show")
    os.makedirs(folder)
    res = core_manifest.reserve_row(folder, "e2", entry={"id": "e2"}, rank=2, name=name_for, subdir="transcripts",
                                    taken={name_for(1)}, locks_dir=str(tmp_path / "locks"))
    assert len(os.path.basename(res.relative_path).encode("utf-8")) <= EXT4_NAME_MAX


def test_订阅文件夹名_云端传上限_中文长名字_不超过255字节(tmp_path):
    f = library.FOLDER_MAX_BYTES
    for raw in ("中" * 100, "中" * 100 + " - Videos"):
        folder = sanitize_filename(layout.show_name(raw, "podcast", ["中" * 100], max_bytes=f))
        # 节目总结「<文件夹名>.md」的 atomic 临时名也不超过
        assert len((folder + ".md").encode("utf-8")) + ATOMIC_TMP_EXTRA <= EXT4_NAME_MAX
        os.makedirs(tmp_path / folder, exist_ok=True)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="现状问题（个人版不改）：订阅文件夹名按 120 个字符截"
                                       "（core/filenames.sanitize_filename），中文长名字超过 ext4 的 255 字节，建文件夹时报 ENAMETOOLONG")
def test_订阅文件夹名_中文长名字_不超过255字节():
    assert len(sanitize_filename("中" * 100).encode("utf-8")) <= EXT4_NAME_MAX


# ---------------------------------------------------------------- 靠 APFS 不分大小写才对的地方（现状问题）

@pytest.mark.xfail(strict=True, raises=AssertionError, reason="现状问题：apps/summit/tracking._unique_relpath 靠 os.path.exists 避开重名，"
                                       "ext4 上只差大小写的两篇文章会并存，同步到 Mac（APFS）时撞名")
def test_信息笔记_只差大小写的文件名_ext4上也要避开(tmp_path, monkeypatch):
    folder = str(tmp_path / "feed")
    os.makedirs(folder)
    open(os.path.join(folder, "20251101_AI news.md"), "w").close()
    _ext4_view(monkeypatch, str(tmp_path))
    got = tracking._unique_relpath(folder, "20251101_ai news.md", set())
    assert layout.name_key(got) != layout.name_key("20251101_AI news.md")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="现状问题：core/manifest.reserve_row 只按记录逐字比文件名；"
                                       "只差大小写的两期在 APFS 上互相覆盖，在 ext4 上并存、同步到 Mac 时撞名")
def test_播客单集_只差大小写的文件名_要避开(tmp_path):
    folder = str(tmp_path / "show")
    os.makedirs(folder)
    locks = str(tmp_path / "locks")
    a = core_manifest.reserve_row(folder, "e1", entry={"id": "e1"}, rank=1, name=lambda r: "2025-11-01_AI news",
                                  subdir="transcripts", locks_dir=locks)
    b = core_manifest.reserve_row(folder, "e2", entry={"id": "e2"}, rank=2, name=lambda r: "2025-11-01_ai news",
                                  subdir="transcripts", locks_dir=locks)
    assert layout.name_key(a.relative_path) != layout.name_key(b.relative_path)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="现状问题：core/subscriptions_store._existing_show 用 os.path.isdir 认已有节目，"
                                       "layout.show_name 第 5 条（重名时共用文件夹）靠 APFS 不分大小写；ext4 上会建出只差大小写的兄弟文件夹")
def test_新订阅名字跟已有节目只差大小写_ext4上不建兄弟文件夹(tmp_path, monkeypatch):
    spark = tmp_path / "vault" / "Spark"
    for d in (layout.SERIES_DIR, layout.TRACK_DIRNAME, layout.SUMMIT_DIR):
        (spark / d).mkdir(parents=True)
    (spark / layout.SERIES_DIR / "AI Weekly").mkdir()
    loc = subscriptions_store.Location(str(tmp_path / "subscriptions.json"), str(tmp_path / "locks"))
    _ext4_view(monkeypatch, str(tmp_path))
    item = subscriptions_store.add(url="https://pod.example.com/rss", name="ai weekly", category="公共",
                                   output_dir=str(spark), source_type="rss", kind="podcast", location=loc)
    existing = str(spark / layout.SERIES_DIR / "AI Weekly")
    folder = item["folder"]
    assert folder == existing or layout.name_key(os.path.basename(folder)) != layout.name_key("AI Weekly")
