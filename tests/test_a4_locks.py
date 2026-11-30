"""A4 并发锁专项测试（每处均可通过改回原实现触发失败）：
1. tracking.save_episode 从读到写持有 summit_dates.manifest_lock(folder)
2. cleanup.start_job 的启动检查与置位在同一把 _JOB_LOCK 内
3. 阅读页 6 个写文件接口（flag / undo / retitle / clip_image(remove) / deck_highlight / excerpt）持有 core_clips.DOC_LOCK
4. 缓存锁（reader 4 个缓存 + clips._FEED_LOAD_CACHE + tags._FRONT_TAGS_CACHE）与 _LAST_EDIT 上限
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

from apps.reader import server as reader_server
from apps.summit2md import pipeline
from apps.summit2md import tracking
from core import atomic
from core import cleanup
from core import manifest as core_manifest
from core import clips as core_clips
from core import summit_dates
from core import tags as core_tags
from core import vault as core_vault


# ---------------------------------------------------------------- 1. tracking.save_episode


def test_save_episode_waits_for_manifest_lock(tmp_path: Path, monkeypatch):
    folder = tmp_path / "show"
    folder.mkdir()

    loaded = threading.Event()
    real_load = core_manifest.load

    def spy_load(f):
        loaded.set()
        return real_load(f)

    monkeypatch.setattr(core_manifest, "load", spy_load)

    entry = {
        "id": "ep1",
        "title": "Episode 1",
        "url": "https://example.com/ep1",
        "publish_date": "2026-11-30",
        "duration": 120,
    }
    summary = {"tldr": "一句话", "key_points": ["要点"]}
    result = {}

    def run_save():
        result["msg"] = tracking.save_episode(
            str(folder), entry, summary, [(0.0, "hello world")], "en"
        )

    with summit_dates.manifest_lock(str(folder)):
        t = threading.Thread(target=run_save)
        t.start()
        # 持锁期间，save_episode 不能进入 core.manifest.load
        assert not loaded.wait(timeout=0.25)

    t.join(timeout=5)
    assert not t.is_alive()
    assert loaded.is_set()
    assert "存进了笔记库" in result["msg"]
    data = real_load(str(folder))
    assert "ep1" in data["entries"] and data["entries"]["ep1"]["ok"] is True


# ---------------------------------------------------------------- 2. cleanup.start_job


def test_cleanup_start_job_serializes_check_and_set(monkeypatch):
    # 在 busy_jobs 钩子里停一下：若没有 _JOB_LOCK，两个线程会同时通过检查并双双启动
    in_hook = threading.Event()
    release_hook = threading.Event()
    hook_calls = 0

    def slow_busy():
        nonlocal hook_calls
        hook_calls += 1
        if hook_calls == 1:
            in_hook.set()
            assert release_hook.wait(timeout=5)
        return 0

    scan_done = threading.Event()

    def fake_apply(*args, **kwargs):
        scan_done.set()
        return {"mode": "电脑", "cleaned": [], "merged": []}

    monkeypatch.setattr(cleanup, "_HOOKS", {"busy_jobs": slow_busy, "syncing": lambda: False})
    monkeypatch.setattr(cleanup, "apply", fake_apply)
    monkeypatch.setattr(cleanup, "summary", lambda rep: "ok")
    with cleanup._JOB_LOCK:
        cleanup._JOB.update(running=False, kind="", phase="", error="", result="")

    errors: list[Exception] = []
    started: list[bool] = []

    def call_start():
        try:
            cleanup.start_job("apply", {})
            started.append(True)
        except cleanup.CleanupError as e:
            errors.append(e)

    t1 = threading.Thread(target=call_start)
    t1.start()
    assert in_hook.wait(timeout=5)

    t2 = threading.Thread(target=call_start)
    t2.start()
    # t2 必须被 _JOB_LOCK 挡在外面，不会并发进入 busy_jobs
    assert not t2.join(timeout=0.2)
    assert hook_calls == 1

    release_hook.set()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert scan_done.wait(timeout=5)
    # 等待后台线程收尾，避免污染后续测试
    for _ in range(50):
        if not cleanup.job()["running"]:
            break
        threading.Event().wait(0.02)

    assert len(started) == 1
    assert len(errors) == 1
    assert "正在跑" in str(errors[0])


# ---------------------------------------------------------------- 3. 阅读页 6 个写接口 DOC_LOCK


def _setup_reader_vault(tmp_path: Path, monkeypatch):
    root = tmp_path / "vault"
    clips_dir = root / "Spark" / "剪藏"
    clips_dir.mkdir(parents=True)
    clip = clips_dir / "20261130_demo.md"
    clip.write_text(
        "---\ntitle: Demo\nsource: Example\nurl: https://example.com/a\n---\n\n"
        "# Demo\n\n这是一段正文内容，里面有一张图片。\n\n![](attachments/a1b2c3d4e5f60718.png)\n",
        encoding="utf-8",
    )
    reports_dir = root / "output"
    reports_dir.mkdir(parents=True)
    report = reports_dir / "demo-report.md"
    report.write_text("# Demo Report\n\n正文内容。\n", encoding="utf-8")
    deck = reports_dir / "demo-report.deck.html"
    deck.write_text("<html><body>slide 1</body></html>", encoding="utf-8")

    monkeypatch.setattr(core_vault, "vault_root", lambda: str(root))
    return root, clip, report, deck


def _assert_blocked_by_doc_lock(client, url: str, payload: dict, monkeypatch):
    wrote = threading.Event()
    real_write = atomic.write_text

    def spy_write(path, content, *args, **kwargs):
        wrote.set()
        return real_write(path, content, *args, **kwargs)

    monkeypatch.setattr(atomic, "write_text", spy_write)

    resp_box = {}

    def do_post():
        resp_box["resp"] = client.post(url, json=payload)

    with core_clips.DOC_LOCK:
        t = threading.Thread(target=do_post)
        t.start()
        assert not wrote.wait(timeout=0.25), f"{url} 在 DOC_LOCK 被占用时就写盘了"

    t.join(timeout=5)
    assert not t.is_alive()
    assert wrote.is_set(), f"{url} 释放 DOC_LOCK 后未写盘"
    assert resp_box["resp"].status_code == 200, resp_box["resp"].get_json()
    return resp_box["resp"]


def test_reader_six_write_endpoints_hold_doc_lock(tmp_path: Path, monkeypatch):
    _root, clip, _report, deck = _setup_reader_vault(tmp_path, monkeypatch)
    client = reader_server.app.test_client()
    clip_rel = "剪藏/20261130_demo.md"

    # 1. /api/flag
    _assert_blocked_by_doc_lock(client, "/api/flag", {"path": clip_rel, "key": "starred", "on": True}, monkeypatch)

    # 2. /api/undo（先写入一条可撤销记录）
    reader_server._remember_edit(str(clip), clip.read_text(encoding="utf-8"))
    _assert_blocked_by_doc_lock(client, "/api/undo", {"path": clip_rel}, monkeypatch)

    # 3. /api/retitle
    _assert_blocked_by_doc_lock(
        client, "/api/retitle", {"path": clip_rel, "title": "New Title", "mtime": reader_server._mtime(str(clip))},
        monkeypatch,
    )

    # 4. /api/clip_image (remove)
    _assert_blocked_by_doc_lock(
        client,
        "/api/clip_image",
        {
            "path": clip_rel,
            "src": "attachments/a1b2c3d4e5f60718.png",
            "action": "remove",
            "mtime": reader_server._mtime(str(clip)),
        },
        monkeypatch,
    )

    # 5. /api/deck_highlight
    _assert_blocked_by_doc_lock(
        client,
        "/api/deck_highlight",
        {"deck": f"@r/{deck.name}", "slide": 1, "text": "关键结论"},
        monkeypatch,
    )

    # 6. /api/excerpt
    _assert_blocked_by_doc_lock(
        client,
        "/api/excerpt",
        {"path": clip_rel, "text": "这是一段正文内容", "thought": "记录一下", "mtime": reader_server._mtime(str(clip))},
        monkeypatch,
    )


# ---------------------------------------------------------------- 4. 缓存锁与 _LAST_EDIT 上限


def test_reader_and_core_caches_use_their_locks(tmp_path: Path, monkeypatch):
    root = tmp_path / "vault"
    show = root / "Spark" / "MySummit"
    show.mkdir(parents=True)
    (show / ".manifest.json").write_text(json.dumps({"entries": {}, "content_type": "summit"}), encoding="utf-8")

    feed = root / "Spark" / "信息跟进" / "SubA"
    feed.mkdir(parents=True)
    article = feed / "20261130_a.md"
    article.write_text("---\ntitle: A\ntags: [ai]\n---\n\nbody\n", encoding="utf-8")

    monkeypatch.setattr(core_vault, "vault_root", lambda: str(root))

    def _assert_waits_for_lock(lock, fn):
        done = threading.Event()
        err = []

        def run():
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                err.append(e)
            finally:
                done.set()

        with lock:
            t = threading.Thread(target=run)
            t.start()
            assert not done.wait(timeout=0.15)
        t.join(timeout=5)
        assert not err, err
        assert done.is_set()

    _assert_waits_for_lock(reader_server._CATALOG_CACHE_LOCK, lambda: reader_server._catalog(str(show)))
    _assert_waits_for_lock(reader_server._HEAD_CACHE_LOCK, lambda: reader_server._head_cached(str(article)))
    _assert_waits_for_lock(reader_server._EVENT_CACHE_LOCK, lambda: reader_server._event_info(str(show)))
    _assert_waits_for_lock(
        reader_server._CLIP_TEXT_CACHE_LOCK,
        lambda: reader_server._clip_text_flags(str(article), "Spark/信息跟进/SubA/20261130_a.md", False),
    )
    _assert_waits_for_lock(
        core_clips._FEED_LOAD_CACHE_LOCK,
        lambda: core_clips.load_clips(str(root), "Spark/信息跟进/SubA"),
    )
    _assert_waits_for_lock(
        core_tags._FRONT_TAGS_CACHE_LOCK,
        lambda: core_tags._front_tags(str(root), "Spark/信息跟进/SubA/20261130_a.md"),
    )


def test_last_edit_cache_is_bounded(tmp_path: Path, monkeypatch):
    root = tmp_path / "vault"
    clips_dir = root / "Spark" / "剪藏"
    clips_dir.mkdir(parents=True)
    monkeypatch.setattr(core_vault, "vault_root", lambda: str(root))

    with reader_server._LAST_EDIT_LOCK:
        reader_server._LAST_EDIT.clear()

    total = reader_server._LAST_EDIT_MAX + 20
    paths = []
    for i in range(total):
        p = clips_dir / f"doc_{i:03d}.md"
        p.write_text(f"# Doc {i}\n", encoding="utf-8")
        paths.append(str(p))
        reader_server._remember_edit(str(p), f"before {i}")

    with reader_server._LAST_EDIT_LOCK:
        assert len(reader_server._LAST_EDIT) == reader_server._LAST_EDIT_MAX
        # 最早的 20 个被淘汰，最近写入的保留
        assert paths[0] not in reader_server._LAST_EDIT
        assert paths[19] not in reader_server._LAST_EDIT
        assert paths[20] in reader_server._LAST_EDIT
        assert paths[-1] in reader_server._LAST_EDIT
        reader_server._LAST_EDIT.clear()
