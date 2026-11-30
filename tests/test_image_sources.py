"""图片来源表（<文章文件夹>/.image-sources.json）和打开时补图（core/clips.ensure_images）。

笔记库都在临时目录；网络一律换成 sources.http_get 的替身，不联网。"""

import hashlib
import json
import os
import re
import threading
import time

import pytest

from core import clips, sources

FEED = "Spark/信息跟进/AI Insider"
N1, N2, N3 = "0123456789abcdef.png", "1111111111111111.jpg", "2222222222222222.webp"


@pytest.fixture
def root(tmp_path, monkeypatch):
    v = tmp_path / "vault"
    (v / FEED).mkdir(parents=True)
    monkeypatch.setenv("SPARK_VAULT", str(v))
    return str(v)


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _table(folder):
    with open(clips.image_sources_path(folder), encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------- 来源表

def test_add_only_union_and_validation(root):
    folder = os.path.join(root, *FEED.split("/"))
    assert clips.add_image_sources(folder, {N1: "https://a.com/1.png", N2: "https://a.com/2.jpg"}) == 2
    # 同一个名字再来：留原来的地址；写法不对的（键、地址、过长）都不收
    assert clips.add_image_sources(folder, {N1: "https://b.com/other.png", N3: "https://a.com/3.webp",
                                            "../x.png": "https://a.com/x", "abc.png": "https://a.com/y",
                                            "3333333333333333.svg": "https://a.com/z",
                                            "4444444444444444.png": "file:///etc/passwd",
                                            "5555555555555555.png": "https://a.com/" + "x" * 2000}) == 1
    assert _table(folder) == {"version": 1, "images": {N1: "https://a.com/1.png", N2: "https://a.com/2.jpg",
                                                       N3: "https://a.com/3.webp"}}
    assert clips.load_image_sources(folder) == _table(folder)["images"]
    assert clips.add_image_sources(folder, {N1: "https://a.com/1.png"}) == 0


def test_corrupt_table_is_moved_aside_not_overwritten_empty(root):
    folder = os.path.join(root, *FEED.split("/"))
    _write(clips.image_sources_path(folder), "{坏的")
    assert clips.load_image_sources(folder) == {}
    bad = [n for n in os.listdir(folder) if n.startswith(clips.IMAGE_SOURCES_NAME + ".bad-")]
    assert len(bad) == 1 and open(os.path.join(folder, bad[0]), encoding="utf-8").read() == "{坏的"
    # 再坏一次：写的人也是先挪开，再从这次的开始记，坏的那份留着
    _write(clips.image_sources_path(folder), "[]")
    assert clips.add_image_sources(folder, {N1: "https://a.com/1.png"}) == 1
    assert _table(folder)["images"] == {N1: "https://a.com/1.png"}
    assert len([n for n in os.listdir(folder) if ".bad-" in n]) == 2


def test_unreadable_table_is_not_overwritten(root):
    folder = os.path.join(root, *FEED.split("/"))
    os.makedirs(clips.image_sources_path(folder))   # 读不出来（是个文件夹），也挪不走的情形用它代替
    with pytest.raises(clips.JournalError):
        clips.add_image_sources(folder, {N1: "https://a.com/1.png"})
    assert os.path.isdir(clips.image_sources_path(folder))
    assert clips.record_image_sources(root, {f"{FEED}/attachments/{N1}": "https://a.com/1.png"}) == 0   # 只记日志


def test_record_groups_by_article_folder_and_checks_keys(root):
    n = clips.record_image_sources(root, {
        f"{FEED}/attachments/{N1}": "https://a.com/1.png",
        f"{clips.CLIPS_DIR}/attachments/{N2}": "https://a.com/2.jpg",
        f"{clips.PAPERS_DIR}/attachments/{N3[:-5]}.pdf": "https://a.com/p.pdf",   # PDF 原件不记
        f"Spark/信息跟进/简报/attachments/{N3}": "https://a.com/3.webp",           # 简报不是文章文件夹
        f"output/attachments/{N3}": "https://a.com/3.webp",
    })
    assert n == 2
    assert clips.load_image_sources(os.path.join(root, *FEED.split("/"))) == {N1: "https://a.com/1.png"}
    assert clips.load_image_sources(os.path.join(root, *clips.CLIPS_DIR.split("/"))) == {N2: "https://a.com/2.jpg"}


# ---------------------------------------------------------------- 打开时补图

def _article(root, refs, name="20261101_A.md"):
    rel = f"{FEED}/{name}"
    body = "---\ntitle: \"A\"\n---\n\n# A\n\n" + "\n\n".join(f"![](attachments/{r})" for r in refs) + \
        '\n\n<img src="attachments/3333333333333333.gif">\n\n见 Spark/剪藏/attachments/4444444444444444.png\n'
    _write(os.path.join(root, *rel.split("/")), body)
    return rel


def test_ensure_downloads_three_missing_images_without_touching_article(root, monkeypatch):
    """验收：一篇引用 3 张不存在的图的文章，打开后 3 张落进这个订阅的 attachments/，文章文件字节不变。"""
    folder = os.path.join(root, *FEED.split("/"))
    rel = _article(root, [N1, N2, N3])
    clips.add_image_sources(folder, {N1: "https://a.com/1.png", N2: "https://a.com/2.jpg", N3: "https://a.com/3.webp"})
    full = os.path.join(root, *rel.split("/"))
    before = open(full, "rb").read(), os.stat(full).st_mtime_ns
    got = []
    monkeypatch.setattr(sources, "http_get", lambda url, timeout=20, max_bytes=0, **kw: got.append(url) or b"IMG" + url.encode())
    out = clips.ensure_images(root, rel)
    assert sorted(out["downloaded"]) == sorted(f"attachments/{n}" for n in (N1, N2, N3))
    assert out["failed"] == [] and out["missing_source"] == ["attachments/3333333333333333.gif"]
    assert sorted(got) == ["https://a.com/1.png", "https://a.com/2.jpg", "https://a.com/3.webp"]
    for n in (N1, N2, N3):
        assert open(os.path.join(folder, "attachments", n), "rb").read().startswith(b"IMG")
    assert (open(full, "rb").read(), os.stat(full).st_mtime_ns) == before
    assert not [n for n in os.listdir(os.path.join(folder, "attachments")) if n.endswith(".partial")]
    # 再开一次：都有了，不再联网
    assert clips.ensure_images(root, rel) == {"downloaded": [], "failed": [], "missing_source": ["attachments/3333333333333333.gif"]}
    assert len(got) == 3


def test_ensure_reports_failed_and_respects_limits(root, monkeypatch):
    folder = os.path.join(root, *FEED.split("/"))
    rel = _article(root, [N1, N2])
    clips.add_image_sources(folder, {N1: "https://a.com/1.png", N2: "https://a.com/big.jpg"})
    sizes = []

    def get(url, timeout=20, max_bytes=0, **kw):
        sizes.append(max_bytes)
        if "big" in url:
            raise ValueError("太大")
        return b"IMG"
    monkeypatch.setattr(sources, "http_get", get)
    out = clips.ensure_images(root, rel)
    assert out["downloaded"] == [f"attachments/{N1}"] and out["failed"] == [f"attachments/{N2}"]
    assert set(sizes) == {clips.MAX_IMAGE_BYTES}
    assert not os.path.exists(os.path.join(folder, "attachments", N2))
    with pytest.raises(ValueError):
        clips.ensure_images(root, "Spark/信息跟进/简报/20261101_简报.md")
    with pytest.raises(ValueError):
        clips.ensure_images(root, "output/a.md")


def test_ensure_concurrent_calls_download_once(root, monkeypatch):
    folder = os.path.join(root, *FEED.split("/"))
    rel = _article(root, [N1, N2])
    clips.add_image_sources(folder, {N1: "https://a.com/1.png", N2: "https://a.com/2.jpg"})
    got = []

    def get(url, timeout=20, max_bytes=0, **kw):
        got.append(url)
        time.sleep(0.05)
        return b"IMG"
    monkeypatch.setattr(sources, "http_get", get)
    results = []
    threads = [threading.Thread(target=lambda: results.append(clips.ensure_images(root, rel))) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(got) == ["https://a.com/1.png", "https://a.com/2.jpg"]
    for r in results:   # 后来的等前一次做完，前一次下好的也算它的
        assert sorted(r["downloaded"]) == [f"attachments/{N1}", f"attachments/{N2}"] and not r["failed"]


def test_validators_reject_trailing_newline(root):
    """键和地址末尾带换行：一律不收（$ 会放过结尾的 \\n，要用 \\Z）。"""
    folder = os.path.join(root, *FEED.split("/"))
    key = f"{FEED}/attachments/{N1}"
    assert clips.image_key_ok_for(FEED, key, "https://a.com/1.png")
    assert not clips.image_key_ok_for(FEED, key + "\n", "https://a.com/1.png")
    assert not clips.image_key_ok_for(FEED, key, "https://a.com/1.png\n")
    assert not clips._source_ok(N1 + "\n", "https://a.com/1.png")
    assert not clips._source_ok(N1, "https://a.com/1.png\n")
    clip_key = f"{clips.CLIPS_DIR}/attachments/{N1}"
    assert clips.image_key_ok(clip_key, "https://a.com/1.png") and not clips.image_key_ok(clip_key, "https://a.com/1.png\n")
    assert not clips.image_key_ok(clip_key + "\n", "https://a.com/1.png")
    pdf = f"{clips.PAPERS_DIR}/attachments/{N1[:-4]}.pdf"
    assert clips.pdf_key_ok(pdf, "https://a.com/p.pdf") and not clips.pdf_key_ok(pdf, "https://a.com/p.pdf\n")
    assert clips.local_src_ok(f"attachments/{N1}") and not clips.local_src_ok(f"attachments/{N1}\n")
    assert clips.add_image_sources(folder, {N1: "https://a.com/1.png\n", N1 + "\n": "https://a.com/1.png"}) == 0
    assert clips.record_image_sources(root, {key: "https://a.com/1.png\n", key + "\n": "https://a.com/1.png"}) == 0


def test_ensure_never_writes_outside_vault_through_symlinks(root, tmp_path, monkeypatch):
    """attachments/ 或整个订阅文件夹是指到笔记库外面的符号链接：补图不往外写、不联网。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    got = []
    monkeypatch.setattr(sources, "http_get", lambda url, **kw: got.append(url) or b"IMG")
    folder = os.path.join(root, *FEED.split("/"))
    rel = _article(root, [N1])
    clips.add_image_sources(folder, {N1: "https://a.com/1.png"})
    os.symlink(str(outside), os.path.join(folder, "attachments"))
    out = clips.ensure_images(root, rel)
    assert out["failed"] == [f"attachments/{N1}"] and out["downloaded"] == []
    assert got == [] and os.listdir(outside) == []
    # 整个订阅文件夹指到外面：文章本身就在库外，直接不认
    other = tmp_path / "elsewhere"
    other.mkdir()
    _write(str(other / "20261101_B.md"), f"# B\n\n![](attachments/{N2})\n")
    clips.add_image_sources(str(other), {N2: "https://a.com/2.jpg"})
    os.symlink(str(other), os.path.join(root, "Spark", "信息跟进", "外面"))
    with pytest.raises(ValueError):
        clips.ensure_images(root, "Spark/信息跟进/外面/20261101_B.md")
    assert got == [] and sorted(os.listdir(other)) == [clips.IMAGE_SOURCES_NAME, "20261101_B.md"]


def test_ensure_skips_image_merged_away_while_waiting(root, monkeypatch):
    """等补图的锁时，清理工具合并了重复图片、把正文里的引用换成留下的那张：合并掉的那张不再下回来。"""
    import contextlib
    folder = os.path.join(root, *FEED.split("/"))
    rel = _article(root, [N1, N2])
    full = os.path.join(root, *rel.split("/"))
    clips.add_image_sources(folder, {N1: "https://a.com/1.png", N2: "https://a.com/2.jpg"})
    got = []
    monkeypatch.setattr(sources, "http_get", lambda url, **kw: got.append(url) or b"IMG")
    real = clips._path_lock

    @contextlib.contextmanager
    def merged_while_waiting(table, path):
        if table is clips._ENSURE_LOCKS:   # 模拟 cleanup._merge：N2 的引用换成 N1
            with open(full, encoding="utf-8") as f:
                text = f.read()
            _write(full, text.replace(f"attachments/{N2}", f"attachments/{N1}"))
        with real(table, path):
            yield
    monkeypatch.setattr(clips, "_path_lock", merged_while_waiting)
    out = clips.ensure_images(root, rel)
    assert out["downloaded"] == [f"attachments/{N1}"] and out["failed"] == []
    assert got == ["https://a.com/1.png"] and not os.path.exists(os.path.join(folder, "attachments", N2))


def test_redownload_uses_table_before_opening_page(root, monkeypatch):
    folder = os.path.join(root, *clips.CLIPS_DIR.split("/"))
    text = '---\ntitle: "A"\nurl: "https://example.com/post"\n---\n\n![](attachments/%s)\n' % N1
    clips.add_image_sources(folder, {N1: "https://img.example.com/1.png"})
    got = []
    monkeypatch.setattr(sources, "http_get", lambda url, timeout=20, max_bytes=0, **kw: got.append(url) or b"PNG")
    assert clips.redownload_image(text, f"attachments/{N1}", root, clips.CLIPS_DIR) == ""
    assert got == ["https://img.example.com/1.png"], "没打开原文"
    # 表里没有：照旧打开原文找
    got.clear()
    page = b'<p><img src="https://img.example.com/2.jpg"></p>'
    name = clips.local_name("https://img.example.com/2.jpg")
    monkeypatch.setattr(sources, "http_get", lambda url, timeout=20, max_bytes=0, **kw: got.append(url) or (page if "post" in url else b"JPG"))
    assert clips.redownload_image(text, name, root, clips.CLIPS_DIR) == ""
    assert got == ["https://example.com/post", "https://img.example.com/2.jpg"]


def test_clip_capture_records_sources(tmp_path, monkeypatch):
    """Mac 上存剪藏：图片原地址也记进剪藏文件夹的来源表（跟信息文章同一套）。"""
    from core import clip_capture
    monkeypatch.setattr(clip_capture, "_JOBS", {})
    monkeypatch.setattr(clip_capture, "_ask", lambda: None)
    monkeypatch.setattr(clip_capture.github_sync, "after_task", lambda: None)
    root = str(tmp_path)
    u = "https://example.com/a.png"
    name = clips.local_name(u)

    def download(imgs, root_):
        for key in imgs:
            _write(os.path.join(root_, *key.split("/")), "x")
        return len(imgs), 0
    monkeypatch.setattr(clips, "download_images", download)
    article, note = clip_capture.parse({"article": {"url": "https://example.com/post", "title": "标题", "source": "某某",
                                                    "published": "", "markdown": f"正文\n\n![]({name})",
                                                    "images": {name: u}}, "note": ""})
    job = clip_capture._new_job("正在保存")
    clip_capture._run(job, article, note, root)
    assert clip_capture.status(job)["error"] == ""
    assert clips.load_image_sources(os.path.join(root, *clips.CLIPS_DIR.split("/"))) == {name.split("/", 1)[1]: u}


# ---------------------------------------------------------------- 同步：来源表跟 .manifest.json 一样到手机

def test_sources_table_is_synced_by_cable_and_github():
    from core import cable_sync, github_sync
    assert not cable_sync._skip(clips.IMAGE_SOURCES_NAME)
    assert cable_sync._skip(clips.IMAGE_SOURCES_NAME + ".bad-20261130-120000")
    pats = [p for p in github_sync.EXCLUDE if not p.startswith(("!", "/"))]
    name = clips.IMAGE_SOURCES_NAME
    assert not any(re.fullmatch(p.replace(".", r"\.").replace("*", ".*"), name) for p in pats if not p.endswith("/"))


def test_cable_stage_includes_sources_table(tmp_path, monkeypatch):
    from core import cable_sync
    v = tmp_path / "vault"
    _write(str(v / FEED / clips.IMAGE_SOURCES_NAME), '{"version": 1, "images": {}}')
    _write(str(v / FEED / "20261101_A.md"), "# A\n")
    files = cable_sync.stage(str(v), str(tmp_path / "staging"), {})
    assert f"{FEED}/{clips.IMAGE_SOURCES_NAME}" in files
    sha = hashlib.sha1(b"blob %d\0" % len(b'{"version": 1, "images": {}}') + b'{"version": 1, "images": {}}').hexdigest()
    assert files[f"{FEED}/{clips.IMAGE_SOURCES_NAME}"][0] == sha
