"""阅读时「下载视频」（core/clip_video，规格第 4 条第 b 批）：大小确认、直链过期、下载失败不留半个文件、写文件头。"""
import os
import time
import urllib.error

import pytest

from core import clip_capture, clip_video, remote_tasks, sources, vault

MB = 1024 * 1024
URL = "https://video.twimg.com/amplify_video/1/vid/avc1/790x426/b.mp4?tag=29"
NEW = "https://video.twimg.com/amplify_video/1/vid/avc1/790x426/new.mp4?tag=29"
MP4 = b"\0\0\0\x18ftypmp42" + b"\0" * 64
TEXT = f"""---
title: 某条推文
url: https://x.com/u/status/1234567890
video_url: {URL}
video_seconds: 1078
---

# 某条推文

## 正文

看这个视频

视频（17:58）：[在 X 上看](https://x.com/u/status/1234567890)　[直链（会过期）]({URL})
"""
REL = "Spark/剪藏/20261210_某条推文.md"


@pytest.fixture
def lib(tmp_path, monkeypatch):
    full = tmp_path / "Spark" / "剪藏" / "20261210_某条推文.md"
    full.parent.mkdir(parents=True)
    full.write_text(TEXT, encoding="utf-8")
    monkeypatch.setattr(vault, "vault_root", lambda: str(tmp_path))
    monkeypatch.setattr(clip_video.vault, "vault_root", lambda: str(tmp_path))
    monkeypatch.setattr(clip_video, "fresh_direct", lambda tweet: "")   # 自动处理的测试不联网
    clip_video._TRIED.clear()
    return tmp_path


def _wait(job_id):
    for _ in range(200):
        st = clip_capture.status(job_id)
        if st["done"]:
            return st
        time.sleep(0.02)
    raise AssertionError("任务没做完")


def _fake_net(monkeypatch, sizes, written=MP4):
    """sizes: 链接 → 大小（None 表示量不到）。下载写 written。"""
    monkeypatch.setattr(sources, "http_probe_size", lambda u, timeout=15, public_only=False: sizes.get(u))
    calls = []

    def dl(url, dest, mx, timeout=60, **kw):
        calls.append((url, mx))
        with open(dest, "wb") as f:
            f.write(written)
        return len(written)
    monkeypatch.setattr(sources, "http_download", dl)
    return calls


def test_info和state(lib):
    v = clip_video.info(TEXT)
    assert v["url"] == URL and v["seconds"] == 1078 and not v["gif"] and not v["file"]
    assert clip_video.state(TEXT) == "link"
    assert clip_video.state("---\ntitle: x\n---\n正文") == ""
    pend = TEXT.replace("video_seconds: 1078", "video_seconds: 1078\nvideo_pending: true")
    assert clip_video.state(pend) == "pending"
    have = TEXT.replace("video_seconds: 1078", "video_seconds: 1078\nvideo_file: video/1234567890.mp4")
    assert clip_video.state(have) == "have"
    assert clip_video.state(have, str(lib / "Spark" / "剪藏")) == "link"   # 文件不在了退回只有链接


def test_best_mp4只收mp4_取最高码率():
    v = {"formats": [{"container": "m3u8", "url": "https://video.twimg.com/a.m3u8"},
                     {"container": "mp4", "bitrate": 100, "url": "https://video.twimg.com/lo.mp4"},
                     {"container": "mp4", "bitrate": 900, "url": "https://video.twimg.com/hi.mp4"},
                     {"container": "webm", "bitrate": 9999, "url": "https://video.twimg.com/x.webm"},
                     {"container": "mp4", "bitrate": 99999, "url": "https://evil.example.com/e.mp4"}]}
    assert clip_video.best_mp4(v) == "https://video.twimg.com/hi.mp4"
    assert clip_video.best_mp4({"url": "https://video.twimg.com/t.mp4"}) == "https://video.twimg.com/t.mp4"
    assert clip_video.best_mp4({"url": "https://video.twimg.com/t.m3u8"}) == ""


def test_best_mp4_码率最高且size不超100MB():
    def f(rate, size, name):
        d = {"container": "mp4", "bitrate": rate, "url": f"https://video.twimg.com/{name}.mp4"}
        if size is not None:
            d["size"] = size
        return d
    v = {"formats": [f(100, 5 * MB, "lo"), f(900, 300 * MB, "huge"), f(500, 90 * MB, "mid")]}
    assert clip_video.best_mp4(v).endswith("/mid.mp4")                  # 码率最高的超了，退到不超的里最高的
    v = {"formats": [f(100, 5 * MB, "lo"), f(900, None, "nosize")]}
    assert clip_video.best_mp4(v).endswith("/nosize.mp4")               # 没给 size 的算不超
    v = {"formats": [f(900, 100 * MB, "edge"), f(950, 100 * MB + 1, "over")]}
    assert clip_video.best_mp4(v).endswith("/edge.mp4")                 # 刚好 100 MB 算不超
    v = {"formats": [f(900, 300 * MB, "big"), f(100, 200 * MB, "less")]}
    assert clip_video.best_mp4(v).endswith("/less.mp4")                 # 都超：取最小的，下载时再弹确认
    v = {"formats": [{"container": "mp4", "bitrate": 9, "size": True, "url": "https://video.twimg.com/b.mp4"},
                     f(1, "9" * 20, "s")]}
    assert clip_video.best_mp4(v)                                         # size 不是数字：当没给


def test_best_mp4_真实数据没有size_用码率乘时长估():
    """FxTwitter 实测（12-12）：formats 只有 bitrate、container、codec、url，没有 size；视频有 duration。"""
    def f(rate, name):
        return {"container": "mp4", "codec": "h264", "bitrate": rate, "url": f"https://video.twimg.com/{name}.mp4"}
    fm = [{"container": "m3u8", "url": "https://video.twimg.com/p.m3u8"}, f(256000, "a"), f(832000, "b"), f(2176000, "c"), f(10368000, "d")]
    # 2 分 9 秒的 1080p：10.368 Mbps×129 s≈167 MB 超了；2.176 Mbps≈35 MB 不超 → 取 c
    assert clip_video.best_mp4({"duration": 129.4, "formats": fm}).endswith("/c.mp4")
    # 56 分钟的 360p：832 kbps≈351 MB 超，256 kbps≈108 MB 也超 → 都超取最小的 a
    assert clip_video.best_mp4({"duration": 3381.6, "formats": fm[:3]}).endswith("/a.mp4")
    # 10 秒短视频：最高码率也只有约 13 MB → 取 d
    assert clip_video.best_mp4({"duration": 10, "formats": fm}).endswith("/d.mp4")
    # 没有 duration：估不了，算不超，取码率最高
    assert clip_video.best_mp4({"formats": fm}).endswith("/d.mp4")


def test_video_link_没有直链_info和state_菜单照样出(lib):
    text = TEXT.replace(f"video_url: {URL}\n", "video_link: true\n").replace(f"　[直链（会过期）]({URL})", "")
    v = clip_video.info(text)
    assert v["url"] == "" and v["seconds"] == 1078
    assert clip_video.state(text) == "link"
    assert clip_video.state(text.replace("video_seconds", "video_pending: true\nvideo_seconds")) == "pending"
    assert "video_file" in clip_video._with_file(text, "video/1.mp4") and "video_link: true" in clip_video._with_file(text, "video/1.mp4")


def test_video_link_下载直接交给yt_dlp(lib, monkeypatch):
    path = lib / "Spark" / "剪藏" / "20261210_某条推文.md"
    path.write_text(TEXT.replace(f"video_url: {URL}\n", "video_link: true\n"), encoding="utf-8")
    calls = _fake_net(monkeypatch, {})
    monkeypatch.setattr(clip_video, "fresh_direct", lambda tweet_url: "")
    monkeypatch.setattr(clip_video, "ytdlp_ready", lambda: True)
    monkeypatch.setattr(clip_video, "ytdlp_download", lambda t, d, m: open(d, "wb").write(MP4))
    st = _wait(clip_video.start({"path": REL})["id"])
    assert st["phase"] == "视频已下载" and calls == []
    assert clip_video.info(path.read_text(encoding="utf-8"))["file"] == "video/1234567890.mp4"


def test_小于100MB直接下_写video目录和文件头(lib, monkeypatch):
    calls = _fake_net(monkeypatch, {URL: 36 * MB})
    st = _wait(clip_video.start({"path": REL})["id"])
    assert st["phase"] == "视频已下载", st
    assert calls == [(URL, clip_video.CONFIRM_BYTES)]
    folder = lib / "Spark" / "剪藏"
    assert (folder / "video" / "1234567890.mp4").read_bytes() == MP4
    assert not list((folder / "video").glob("*.partial"))
    text = (folder / "20261210_某条推文.md").read_text(encoding="utf-8")
    assert clip_video.info(text)["file"] == "video/1234567890.mp4" and "video_file:" in text
    assert "[本地文件](video/1234567890.mp4)" in text and text.count("[本地文件]") == 1
    assert clip_video.state(text, str(folder)) == "have"
    with pytest.raises(remote_tasks.TaskError, match="已经下载过"):
        clip_video.start({"path": REL})


def test_超过100MB先要确认_确认后才下_硬上限1GB(lib, monkeypatch):
    calls = _fake_net(monkeypatch, {URL: 150 * MB})
    r = clip_video.start({"path": REL})
    assert r == {"needs_confirm": True, "size": 150 * MB, "seconds": 1078} and calls == []
    st = _wait(clip_video.start({"path": REL, "confirm": True})["id"])
    assert st["phase"] == "视频已下载" and calls == [(URL, clip_video.HARD_BYTES)]
    _fake_net(monkeypatch, {URL: 2000 * MB})
    (lib / "Spark" / "剪藏" / "20261210_某条推文.md").write_text(TEXT, encoding="utf-8")
    with pytest.raises(remote_tasks.TaskError, match="不下载"):
        clip_video.start({"path": REL, "confirm": True})


def test_直链过期_向X重新要一次(lib, monkeypatch):
    calls = _fake_net(monkeypatch, {NEW: 10 * MB})   # 旧链接量不到
    monkeypatch.setattr(clip_video, "fresh_direct", lambda tweet_url: NEW)
    st = _wait(clip_video.start({"path": REL})["id"])
    assert st["phase"] == "视频已下载" and calls[0][0] == NEW


def test_直链过期又要不到_说清楚_不开任务(lib, monkeypatch):
    calls = _fake_net(monkeypatch, {})
    monkeypatch.setattr(clip_video, "fresh_direct", lambda tweet_url: "")
    monkeypatch.setattr(clip_video, "ytdlp_ready", lambda: False)
    with pytest.raises(remote_tasks.TaskError, match="ytdlpctl start"):
        clip_video.start({"path": REL})
    assert calls == []


def test_直链用不了_yt_dlp服务在跑_交给它(lib, monkeypatch):
    _fake_net(monkeypatch, {})
    monkeypatch.setattr(clip_video, "fresh_direct", lambda tweet_url: "")
    monkeypatch.setattr(clip_video, "ytdlp_ready", lambda: True)
    got = []

    def yt(tweet, dest, mx):
        got.append((tweet, mx))
        open(dest, "wb").write(MP4)
    monkeypatch.setattr(clip_video, "ytdlp_download", yt)
    st = _wait(clip_video.start({"path": REL})["id"])
    assert st["phase"] == "视频已下载" and got == [("https://x.com/u/status/1234567890", clip_video.CONFIRM_BYTES)]
    assert (lib / "Spark" / "剪藏" / "video" / "1234567890.mp4").read_bytes() == MP4


def test_直链下到一半断了_换yt_dlp(lib, monkeypatch):
    monkeypatch.setattr(sources, "http_probe_size", lambda u, timeout=15, public_only=False: 5 * MB)
    def dl(url, dest, mx, timeout=60, **kw):
        raise urllib.error.URLError("连接被重置")
    monkeypatch.setattr(sources, "http_download", dl)
    monkeypatch.setattr(clip_video, "ytdlp_ready", lambda: True)
    monkeypatch.setattr(clip_video, "ytdlp_download", lambda t, d, m: open(d, "wb").write(MP4))
    assert _wait(clip_video.start({"path": REL})["id"])["phase"] == "视频已下载"


def test_yt_dlp服务也没下成_报它给的原因(lib, monkeypatch):
    monkeypatch.setattr(sources, "http_probe_size", lambda u, timeout=15, public_only=False: 5 * MB)
    def dl(url, dest, mx, timeout=60, **kw):
        raise urllib.error.URLError("连接被重置")
    monkeypatch.setattr(sources, "http_download", dl)
    monkeypatch.setattr(clip_video, "ytdlp_ready", lambda: True)
    def yt(t, d, m):
        raise urllib.error.URLError("yt-dlp 没下成：该推文没有视频")
    monkeypatch.setattr(clip_video, "ytdlp_download", yt)
    st = _wait(clip_video.start({"path": REL})["id"])
    assert st["phase"] == "没下成" and "该推文没有视频" in st["error"]
    now = (lib / "Spark" / "剪藏" / "20261210_某条推文.md").read_text(encoding="utf-8")   # 原因也写进笔记
    assert "（没下成：yt-dlp 没下成：该推文没有视频）" in now and now.count("（没下成：") == 1
    assert "video_file" not in now and clip_video.state(now) == "link"
    st = _wait(clip_video.start({"path": REL})["id"])    # 再失败：换成新原因，不叠加
    assert (lib / "Spark" / "剪藏" / "20261210_某条推文.md").read_text(encoding="utf-8").count("（没下成：") == 1


def test_ytdlp_download_只搬暂存目录里的文件(tmp_path, monkeypatch):
    stage = tmp_path / "downloads"
    (stage / "j1").mkdir(parents=True)
    (stage / "j1" / "1.mp4").write_bytes(MP4)
    (tmp_path / "secret.mp4").write_bytes(MP4)
    monkeypatch.setattr(clip_video, "YTDLP_DOWNLOADS", str(stage))
    monkeypatch.setattr(clip_video, "YTDLP_WAIT_SECONDS", 5)
    replies = iter([{"id": "j1"}, {"status": "done", "file": "j1/1.mp4"}])
    monkeypatch.setattr(clip_video, "_ytdlp_call", lambda *a, **k: next(replies))
    dest = tmp_path / "out.partial"
    clip_video.ytdlp_download("https://x.com/u/status/1", str(dest), 10 * MB)
    assert dest.read_bytes() == MP4 and not (stage / "j1").exists()
    replies = iter([{"id": "j2"}, {"status": "done", "file": "../secret.mp4"}])
    monkeypatch.setattr(clip_video, "_ytdlp_call", lambda *a, **k: next(replies))
    with pytest.raises(urllib.error.URLError, match="文件不对"):
        clip_video.ytdlp_download("https://x.com/u/status/1", str(tmp_path / "o2"), 10 * MB)
    assert (tmp_path / "secret.mp4").exists()


def test_下到的不是mp4_不留半个文件_文章不改(lib, monkeypatch):
    _fake_net(monkeypatch, {URL: 5 * MB}, written=b"<html>not a video</html>")
    st = _wait(clip_video.start({"path": REL})["id"])
    assert st["phase"] == "没下成" and "没下成" in st["error"]
    folder = lib / "Spark" / "剪藏"
    assert not list((folder / "video").glob("*")) if (folder / "video").exists() else True
    now = (folder / "20261210_某条推文.md").read_text(encoding="utf-8")
    assert now == clip_video.with_failure(TEXT, "下到的不是 mp4 文件") and "　（没下成：下到的不是 mp4 文件）" in now
    assert now.replace("　（没下成：下到的不是 mp4 文件）", "") == TEXT   # 只多了这一句


def test_下载中途超限_报要确认(lib, monkeypatch):
    monkeypatch.setattr(sources, "http_probe_size", lambda u, timeout=15, public_only=False: 50 * MB)   # 量得小，实际更大
    def dl(url, dest, mx, timeout=60, **kw):
        open(dest, "wb").write(b"x")
        raise urllib.error.URLError(f"超过 {mx // MB} MB，不下载")
    monkeypatch.setattr(sources, "http_download", dl)
    st = _wait(clip_video.start({"path": REL})["id"])
    assert "超过 100 MB" in st["error"]
    assert (lib / "Spark" / "剪藏" / "20261210_某条推文.md").read_text(encoding="utf-8") == TEXT   # 要用户确认的不写进笔记


def test_没有视频_或不是推文_拒绝(lib, monkeypatch):
    p = lib / "Spark" / "剪藏" / "20261210_某条推文.md"
    p.write_text("---\ntitle: x\nurl: https://x.com/u/status/1\n---\n\n正文\n", encoding="utf-8")
    with pytest.raises(remote_tasks.TaskError, match="没有存视频"):
        clip_video.start({"path": REL})
    p.write_text(TEXT.replace("https://x.com/u/status/1234567890", "https://example.com/a", 1), encoding="utf-8")
    with pytest.raises(remote_tasks.TaskError, match="不是一条推文"):
        clip_video.start({"path": REL})
    with pytest.raises(remote_tasks.TaskError):
        clip_video.start({"path": "Spark/剪藏/../../etc/passwd"})


def test_接口(lib, monkeypatch):
    from apps.read import server
    _fake_net(monkeypatch, {URL: 150 * MB})
    c = server.app.test_client()
    r = c.post("/api/clips/video", json={"path": REL})
    assert r.status_code == 200 and r.get_json()["needs_confirm"] is True
    r = c.post("/api/clips/video", json={"path": REL, "confirm": True})
    assert r.status_code == 202
    _wait(r.get_json()["id"])
    assert c.post("/api/clips/video", json={"path": "剪藏/不存在.md"}).status_code == 400
    assert c.post("/api/clips/video", data="x").status_code == 400


# ---- 审查退回修复：文件头里的链接不可信、下载要有总时限、yt-dlp 文件不删整个目录、不跟随符号链接

def test_文件头里的直链不合格_不访问_向X重新要(lib, monkeypatch):
    f = lib / "Spark" / "剪藏" / "20261210_某条推文.md"
    f.write_text(TEXT.replace(URL, "http://192.168.1.1/x"), encoding="utf-8")
    probed = []
    monkeypatch.setattr(sources, "http_probe_size", lambda u, timeout=15, public_only=False: probed.append((u, public_only)) or 5 * MB)
    monkeypatch.setattr(clip_video, "fresh_direct", lambda t: NEW)
    calls = []

    def dl(url, dest, mx, timeout=60, **kw):
        calls.append(url)
        open(dest, "wb").write(MP4)
    monkeypatch.setattr(sources, "http_download", dl)
    st = _wait(clip_video.start({"path": REL})["id"])
    assert st["phase"] == "视频已下载" and calls == [NEW]
    assert probed == [(NEW, True)], "坏链接一次都没访问；量大小要求只访问公网"


def test_文件头里的直链不合格又要不到新的_不访问也不下(lib, monkeypatch):
    f = lib / "Spark" / "剪藏" / "20261210_某条推文.md"
    f.write_text(TEXT.replace(URL, "http://192.168.1.1/x"), encoding="utf-8")
    monkeypatch.setattr(sources, "http_probe_size", lambda *a, **k: pytest.fail("不该访问"))
    monkeypatch.setattr(clip_video, "fresh_direct", lambda t: "")
    monkeypatch.setattr(clip_video, "ytdlp_ready", lambda: False)
    with pytest.raises(remote_tasks.TaskError, match="ytdlpctl start"):
        clip_video.start({"path": REL})


def test_下载和量大小拒绝内网地址(tmp_path, monkeypatch):
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.1", 80))])
    with pytest.raises(urllib.error.URLError, match="内网"):
        sources.http_download("http://nas.local/x.mp4", str(tmp_path / "o"), MB)
    assert sources.http_probe_size("http://nas.local/x.mp4", public_only=True) is None
    assert not (tmp_path / "o").exists()


def test_下载有总时限_慢速服务也会停(tmp_path, monkeypatch):
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))])

    class Slow:
        n = 0
        def read(self, k):
            Slow.n += 1
            time.sleep(0.02)
            return b"x"
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(sources._opener, "open", lambda req, timeout=None: Slow())
    with pytest.raises(urllib.error.URLError, match="停了|分钟"):
        sources.http_download("http://example.com/x.mp4", str(tmp_path / "o"), 10 * MB, total_timeout=0.1)


def test_yt_dlp给的文件不带子目录_不删整个下载目录(tmp_path, monkeypatch):
    stage = tmp_path / "downloads"
    stage.mkdir()
    (stage / "a.mp4").write_bytes(MP4)
    (stage / "other-job").mkdir()
    (stage / "other-job" / "keep.mp4").write_bytes(MP4)
    monkeypatch.setattr(clip_video, "YTDLP_DOWNLOADS", str(stage))
    monkeypatch.setattr(clip_video, "YTDLP_WAIT_SECONDS", 5)
    replies = iter([{"id": "j1"}, {"status": "done", "file": "a.mp4"}])
    monkeypatch.setattr(clip_video, "_ytdlp_call", lambda *a, **k: next(replies))
    clip_video.ytdlp_download("https://x.com/u/status/1", str(tmp_path / "out.partial"), 10 * MB)
    assert (tmp_path / "out.partial").read_bytes() == MP4
    assert stage.is_dir() and (stage / "other-job" / "keep.mp4").exists()


def test_partial是符号链接_不覆盖库外文件(lib, monkeypatch):
    outside = lib / "outside.txt"
    outside.write_text("别动我")
    folder = lib / "Spark" / "剪藏"
    (folder / "video").mkdir()
    os.symlink(outside, folder / "video" / "1234567890.mp4.partial")
    _fake_net(monkeypatch, {URL: 5 * MB})
    st = _wait(clip_video.start({"path": REL})["id"])
    assert outside.read_text() == "别动我"
    assert st["phase"] == "视频已下载"   # 链接本身被删掉，重新写新文件
    assert (folder / "video" / "1234567890.mp4").read_bytes() == MP4


def test_video文件夹是符号链接_不往库外写(lib, monkeypatch):
    out = lib / "elsewhere"
    out.mkdir()
    folder = lib / "Spark" / "剪藏"
    os.symlink(out, folder / "video")
    _fake_net(monkeypatch, {URL: 5 * MB})
    st = _wait(clip_video.start({"path": REL})["id"])
    assert st["phase"] == "没下成" and "符号链接" in st["error"]
    assert not list(out.iterdir())


# ---- Mac 开着自动处理「待下载」、超 100 MB 进待确认列表（规格 4.3，2026-12-12）
PENDING = TEXT.replace("video_seconds: 1078", "video_seconds: 1078\nvideo_pending: true")


def _article(lib):
    return lib / "Spark" / "剪藏" / "20261210_某条推文.md"


def test_自动处理_待下载的小视频自动下_去掉标记(lib, monkeypatch):
    _article(lib).write_text(PENDING, encoding="utf-8")
    calls = _fake_net(monkeypatch, {URL: 36 * MB})
    r = clip_video.process_pending()
    assert r["started"] == [REL] and r["confirm"] == []
    assert calls == [(URL, clip_video.CONFIRM_BYTES)]
    text = _article(lib).read_text(encoding="utf-8")
    assert "video_pending" not in text and clip_video.info(text)["file"] == "video/1234567890.mp4"


def test_自动处理_没有待下载标记的不碰(lib, monkeypatch):
    calls = _fake_net(monkeypatch, {URL: 36 * MB})
    assert clip_video.process_pending() == {"started": [], "confirm": [], "waiting": []}
    assert calls == []


def test_自动处理_超100MB不下_进待确认列表_标记留着(lib, monkeypatch):
    _article(lib).write_text(PENDING, encoding="utf-8")
    calls = _fake_net(monkeypatch, {URL: 150 * MB})
    r = clip_video.process_pending()
    assert r["started"] == [] and r["confirm"] == [REL] and calls == []
    text = _article(lib).read_text(encoding="utf-8")
    assert "video_pending: true" in text and f"video_confirm: {150 * MB}" in text
    got = clip_video.confirm_list()
    assert [(x["path"], x["size"], x["seconds"]) for x in got] == [(REL, 150 * MB, 1078)] and got[0]["title"]
    # 再扫一遍：已经在列表里，不重复量大小、不下
    assert clip_video.process_pending()["started"] == [] and calls == []


def test_待确认列表_忽略后去掉标记_不再列出_不再自动下(lib, monkeypatch):
    _article(lib).write_text(PENDING, encoding="utf-8")
    calls = _fake_net(monkeypatch, {URL: 150 * MB})
    clip_video.process_pending()
    assert clip_video.ignore(REL) is True
    text = _article(lib).read_text(encoding="utf-8")
    assert "video_pending" not in text and "video_confirm" not in text and URL in text
    assert clip_video.confirm_list() == [] and clip_video.process_pending()["started"] == []
    assert clip_video.ignore(REL) is False                       # 没有标记：不改
    with pytest.raises(clip_video.remote_tasks.TaskError):
        clip_video.ignore("../etc/passwd")


def test_待确认列表_用户确认后下载_列表清空(lib, monkeypatch):
    _article(lib).write_text(PENDING, encoding="utf-8")
    calls = _fake_net(monkeypatch, {URL: 150 * MB})
    clip_video.process_pending()
    st = _wait(clip_video.start({"path": REL, "confirm": True})["id"])
    assert st["phase"] == "视频已下载", st
    assert calls == [(URL, clip_video.HARD_BYTES)]
    text = _article(lib).read_text(encoding="utf-8")
    assert "video_confirm" not in text and "video_pending" not in text
    assert clip_video.confirm_list() == []


def test_自动处理_没有可用的下载方式_标记留着_下次再试(lib, monkeypatch):
    _article(lib).write_text(PENDING.replace(f"video_url: {URL}", "video_link: true"), encoding="utf-8")
    monkeypatch.setattr(clip_video, "ytdlp_ready", lambda: False)
    calls = _fake_net(monkeypatch, {})
    r = clip_video.process_pending()
    assert r == {"started": [], "confirm": [], "waiting": [REL]} and calls == []
    assert "video_pending: true" in _article(lib).read_text(encoding="utf-8")


def test_自动处理_下载失败本轮不重试_原因写进笔记(lib, monkeypatch):
    _article(lib).write_text(PENDING, encoding="utf-8")
    _fake_net(monkeypatch, {URL: 36 * MB})
    monkeypatch.setattr(clip_video, "ytdlp_ready", lambda: False)

    def boom(url, dest, mx, timeout=60, **kw):
        raise urllib.error.URLError("连接被重置")
    monkeypatch.setattr(sources, "http_download", boom)
    clip_video.process_pending()
    text = _article(lib).read_text(encoding="utf-8")
    assert "没下成：连接被重置" in text and "video_pending: true" in text
    assert clip_video.process_pending()["started"] == []   # 同一进程里不反复重试
    clip_video._TRIED.clear()


def test_自动处理_只在服务里起一个后台线程且可关(monkeypatch):
    started = []
    monkeypatch.setattr(clip_video.threading, "Thread", lambda **kw: type("T", (), {"start": lambda s: started.append(kw.get("name"))})())
    clip_video.start_auto()
    assert started == ["clip-video-pending"]
    src = open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "server", "server.py"), encoding="utf-8").read()
    assert "clip_video.start_auto()" in src


def test_接口_待确认列表(lib, monkeypatch):
    _article(lib).write_text(PENDING, encoding="utf-8")
    _fake_net(monkeypatch, {URL: 150 * MB})
    clip_video.process_pending()
    from apps.read import server as read_server
    r = read_server.app.test_client().get("/api/clips/video/confirm")
    assert r.status_code == 200
    assert r.get_json() == {"items": [{"path": REL, "title": "某条推文", "size": 150 * MB, "seconds": 1078}]}
    # 忽略：阅读页路径（不带 Spark/）也认
    c = read_server.app.test_client()
    assert c.post("/api/clips/video/ignore", json={"path": REL[len("Spark/"):]}).get_json() == {"ok": True, "changed": True}
    assert c.get("/api/clips/video/confirm").get_json() == {"items": []}
    assert c.post("/api/clips/video/ignore", json={"path": "../x"}).status_code == 400
    assert c.post("/api/clips/video/ignore", json=[1]).status_code == 400
