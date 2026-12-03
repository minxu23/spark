"""云端第 6 批对 apps/summit/tracking.py、core/clips.py 加的可选参数（docs/云端第1步方案.md 4.2 节）。

每个新参数两类测试：
- 不传：调用写法、结果跟以前一样（往下调的函数收到的参数一个不多；结果里不多键）。
- 传了：只用给的（锁只落在给的目录；YouTube 登录状态只按给的来；被拦记成「等补取」）。
另有一条核对 4.3 节的替身本身管用：云端的订阅漏传锁目录时，替身会被调到。
"""

from __future__ import annotations

import os

import pytest

from apps.summit import pipeline, tracking
from core import clips
from core import manifest as core_manifest
from core import settings as core_settings
from tests.test_cloud_processing import (FEED_URL, _items, _rss, add_sub, install_guards, make_policy,  # noqa: F401
                                         net)

SUB = {"id": "s1", "name": "源", "url": "https://www.youtube.com/@x/videos", "source_type": "youtube",
       "folder": "", "kind": "track"}


# ---------------------------------------------------------------- 不传新参数：跟以前一样

def test_run_batch_不传新参数_往下调用跟以前一样(tmp_path, monkeypatch):
    sub = dict(SUB, folder=str(tmp_path / "源"))
    seen = {}

    def fake_list(s, *a, **k):
        seen["list"] = (a, k)
        return {"entries": [{"id": "e1", "title": "一"}]}

    def fake_item(s, entry, **k):
        seen["item"] = sorted(k)
        return {"ok": True, "error": None, "relative_path": "a.md", "summary": {}, "title": "一"}

    def fake_adopt(folder, entries, *a):
        seen["adopt"] = a
        return {}

    monkeypatch.setattr(tracking, "list_entries", fake_list)
    monkeypatch.setattr(tracking, "process_item", fake_item)
    monkeypatch.setattr(tracking, "_adopt_moved", fake_adopt)
    res = tracking.run_batch([(sub, ["e1"])], output_dir=str(tmp_path), llm={}, make_brief=False)
    assert seen["list"] == ((), {})
    assert seen["adopt"] == ()
    assert seen["item"] == sorted(["llm", "summary_length", "max_chars", "stop_flag", "translate_progress",
                                   "existing_tags"])   # 改动之前 run_batch 传给 process_item 的就是这几个
    assert "pending_fetch" not in res
    assert set(res) == {"processed", "failed", "waiting", "stopped", "network_down", "warnings", "brief_path",
                        "brief_markdown", "brief_error"}


def test_check_不传cookies_列表调用跟以前一样(tmp_path, monkeypatch):
    sub = dict(SUB, folder=str(tmp_path / "源"))
    seen = []
    monkeypatch.setattr(tracking, "list_entries", lambda s, *a, **k: seen.append((a, k)) or {"entries": []})
    monkeypatch.setattr(tracking.store, "touch_checked", lambda *a, **k: None)
    tracking.check(sub, fresh=True)
    assert seen == [((), {})]


def test_list_entries_不传cookies_YouTube列表不带这个参数(monkeypatch):
    seen = []
    monkeypatch.setattr(pipeline, "fetch_playlist", lambda url, **k: seen.append(k) or {"entries": []})
    tracking.list_entries(SUB)
    tracking.podcast_entries(dict(SUB, kind="podcast"))
    assert seen == [{"recent": 0}, {"recent": tracking.PODCAST_RECENT}]
    tracking.list_entries(SUB, cookies=pipeline.NO_COOKIES)
    assert seen[-1] == {"recent": 0, "cookies": pipeline.NO_COOKIES}


def test_取字幕_不传cookies_被拦时照旧当取不到(tmp_path, monkeypatch):
    seen = []

    def fake_download(vid, cache, langs, status=None, **k):
        seen.append(k)
        status["reason"] = "bot_check"
        return None

    monkeypatch.setattr(pipeline, "download_subtitle", fake_download)
    entry = {"id": "abcdefghijk", "source_type": None}
    assert tracking._fetch_paragraphs(entry, str(tmp_path)) is None
    assert seen == [{}]
    with pytest.raises(tracking.YouTubeBlocked):
        tracking._fetch_paragraphs(entry, str(tmp_path), cookies=pipeline.NO_COOKIES)
    assert seen[-1] == {"cookies": pipeline.NO_COOKIES}


def test_没字幕改用识别_配置和登录状态往下传(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(pipeline, "download_subtitle",
                        lambda vid, cache, langs, status=None, **k: status.update(reason="no_subtitles"))
    monkeypatch.setattr(pipeline, "transcribe_without_captions",
                        lambda entry, cache, **k: seen.append(k) or (None, "没配"))
    entry = {"id": "abcdefghijk", "source_type": None}
    with pytest.raises(tracking.TranscriptionFailed):
        tracking._fetch_paragraphs(entry, str(tmp_path), allow_asr=True)
    cfg = object()
    with pytest.raises(tracking.TranscriptionFailed):
        tracking._fetch_paragraphs(entry, str(tmp_path), allow_asr=True, asr_config=cfg, cookies=pipeline.NO_COOKIES)
    assert seen == [{}, {"asr_config": cfg, "cookies": pipeline.NO_COOKIES}]


def test_图片来源表_不传锁目录时调用写法不变_传了只落在给的目录(tmp_path, monkeypatch):
    folder = tmp_path / "订阅"
    folder.mkdir()
    calls = []
    real = core_manifest.manifest_lock

    def spy(path, **k):
        calls.append(k)
        return real(path, **k)

    monkeypatch.setattr(core_manifest, "manifest_lock", spy)
    clips.add_image_sources(str(folder), {"0123456789abcdef.png": "https://img.example.com/a.png"})
    assert calls == [{}]
    locks = tmp_path / "L"
    settings_locks = os.path.join(os.path.dirname(core_settings.settings_path()), "locks")
    before = set(os.listdir(settings_locks)) if os.path.isdir(settings_locks) else set()
    other = tmp_path / "云端订阅"   # 同一份数据只能用一把锁（core/manifest._claim_lock_dir）：换一个文件夹
    other.mkdir()
    clips.add_image_sources(str(other), {"fedcba9876543210.png": "https://img.example.com/b.png"}, locks_dir=str(locks))
    assert calls[-1] == {"locks_dir": str(locks)}
    assert len(os.listdir(locks)) == 1
    after = set(os.listdir(settings_locks)) if os.path.isdir(settings_locks) else set()
    assert after == before


# ---------------------------------------------------------------- 传了：只用给的

def test_process_item_传了锁目录_处理记录的锁只在那里(tmp_path, net, monkeypatch):
    net.feeds[FEED_URL] = _rss("测试资讯", _items("资讯条目", "news.example.com", 1))
    folder = tmp_path / "Spark" / "信息" / "测试资讯"
    sub = {"id": "s", "name": "测试资讯", "url": FEED_URL, "source_type": "rss", "folder": str(folder), "kind": "track"}
    entry = tracking.list_entries(sub)["entries"][0]
    locks = tmp_path / "L"
    g = install_guards(monkeypatch)   # 默认锁目录（设置文件旁边）一碰就记下
    res = tracking.process_item(sub, entry, llm=make_policy().model.llm(), summary_length="medium",
                                max_chars=0, manifest_locks_dir=str(locks))
    assert res["ok"], res
    assert g.hits == []
    assert os.listdir(locks)


def test_替身本身管用_漏传锁目录会被抓到(tmp_path, net, monkeypatch, data_root):
    net.feeds[FEED_URL] = _rss("测试资讯", _items("资讯条目", "news.example.com", 1))
    sub = add_sub(data_root, FEED_URL, "测试资讯", "track")
    g = install_guards(monkeypatch)
    ids = [e["id"] for e in tracking.list_entries(sub)["entries"]]
    tracking.run_batch([(sub, ids)], output_dir=os.path.dirname(os.path.dirname(sub["folder"])),
                       llm=make_policy().model.llm(), make_brief=False)   # 没传 manifest_locks_dir
    assert "core.manifest.lock_dir" in g.hits


@pytest.fixture
def data_root(tmp_path):
    root = tmp_path / "cloud-data"
    root.mkdir()
    return root
