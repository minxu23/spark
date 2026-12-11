"""「笔记库变了」统一通知（core/vault_events，docs/电脑端演进方案.md 阶段 C 的 C7a）。

- 分发：只入队不回调、合并窗口、订阅方出错不连累别人、关掉不分发、kinds 过滤、来源名校验；
- github_sync 登记的三个订阅方跟原来 after_task 一样做三件事；
- 每个来源一条驱动用例（遍历 SOURCES）：临时笔记库里跑一遍真实入口，恰好通知 1 次、来源名和 kind 对；
  主题检索不通知；
- 检查：除 vault_events、github_sync 自己，代码里没人直接用 after_task、_kick_tags、_kick_related；
  schedule_sync 只留补标签结束、推荐重写后两处。

测试不开真的分发线程碰笔记库：conftest 默认关着，这里要分发的用例用假订阅方，用完 conftest 停掉。
"""

import ast
import contextlib
import os
import pathlib
import sys
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import vault_events  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _collector():
    calls = []

    def fn(kinds, sources):
        calls.append((kinds, sources, threading.get_ident()))
    return calls, fn


def _wait(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


# ---------------------------------------------------------------- 分发本身

def test_没开分发时notify什么都不做_record照样记():
    calls, fn = _collector()
    vault_events.subscribe("t", fn)
    with vault_events.record() as rec:
        vault_events.notify("clip_save")
    assert rec == [("clip_save", "new")]
    assert vault_events.running() is None
    assert vault_events._QUEUE.empty() and calls == []


def test_notify只入队_flush时才分发_合并成一批():
    calls, fn = _collector()
    vault_events.subscribe("t", fn)
    vault_events.start(thread=False)
    for src in ["clip_save"] * 5 + ["paper_save", "clip_save", "cleanup", "paper_save", "clip_save"]:
        vault_events.notify(src)
    assert calls == []                       # notify 不回调
    assert vault_events.flush() == 10
    assert len(calls) == 1
    kinds, sources, _ = calls[0]
    assert kinds == frozenset({"new"}) and sources == ("clip_save", "paper_save", "cleanup")
    assert vault_events.flush() == 0 and len(calls) == 1


def test_分发线程_窗口内10次合并成1次(monkeypatch):
    monkeypatch.setattr(vault_events, "WINDOW", 0.3)
    calls, fn = _collector()
    vault_events.subscribe("t", fn)
    vault_events.start()
    for _ in range(10):
        vault_events.notify("clip_save")
    assert _wait(lambda: calls)
    time.sleep(0.4)
    assert len(calls) == 1 and calls[0][1] == ("clip_save",)
    assert calls[0][2] != threading.get_ident()   # 在分发线程里调
    vault_events.notify("paper_save", "edit")     # 窗口过了再来一次：另一批
    assert _wait(lambda: len(calls) == 2)
    assert calls[1][:2] == (frozenset({"edit"}), ("paper_save",))
    vault_events.stop()
    assert vault_events.running() is None


def test_notify不同步回调_在锁里调不卡():
    """订阅方要拿的锁正被 notify 的调用方拿着：notify 照样立刻返回，订阅方等锁放了再拿到。"""
    lock = threading.Lock()
    got = []

    def fn(kinds, sources):
        got.append(lock.acquire(timeout=1))
        if got[-1]:
            lock.release()
    vault_events.subscribe("t", fn)
    vault_events.start()
    with lock:
        t0 = time.monotonic()
        vault_events.notify("summit_job")
        assert time.monotonic() - t0 < 0.1
    assert _wait(lambda: got)
    assert got == [True]


def test_summit收尾在JOBS_LOCK里通知_订阅方拿这把锁也不卡():
    from apps.summit import server
    got = []

    def fn(kinds, sources):
        got.append((server.JOBS_LOCK.acquire(timeout=1), sources))
        if got[-1][0]:
            server.JOBS_LOCK.release()
    vault_events.subscribe("t", fn)
    vault_events.start()
    with server.JOBS_LOCK:
        t0 = time.monotonic()
        server._mark_done_locked("没有", {})
        assert time.monotonic() - t0 < 0.1
    assert _wait(lambda: got)
    assert got == [(True, ("summit_job",))]


def test_订阅方抛错_别的订阅方照样拿到_手动模式(caplog):
    calls, fn = _collector()

    def bad(kinds, sources):
        raise RuntimeError("坏了")
    vault_events.subscribe("bad", bad)        # 先登记的先调
    vault_events.subscribe("good", fn)
    vault_events.start(thread=False)
    vault_events.notify("clip_save")
    vault_events.flush()
    assert len(calls) == 1
    assert "bad" in caplog.text


def test_订阅方抛错_分发线程不死():
    calls, fn = _collector()

    def bad(kinds, sources):
        raise RuntimeError("坏了")
    vault_events.subscribe("bad", bad)
    vault_events.subscribe("good", fn)
    vault_events.start()
    vault_events.notify("clip_save")
    assert _wait(lambda: len(calls) == 1)
    vault_events.notify("paper_save")
    assert _wait(lambda: len(calls) == 2)
    assert vault_events._STATE["thread"].is_alive()


def test_停掉之后不分发_队列清空():
    calls, fn = _collector()
    vault_events.subscribe("t", fn)
    vault_events.start(thread=False)
    vault_events.notify("clip_save")
    vault_events.stop()
    vault_events.notify("clip_save")
    assert vault_events._QUEUE.empty() and calls == []
    with pytest.raises(RuntimeError):
        vault_events.flush()


def test_kinds过滤_只拿登记的():
    news, fn_new = _collector()
    removes, fn_rm = _collector()
    vault_events.subscribe("new", fn_new, kinds=("new",))
    vault_events.subscribe("rm", fn_rm, kinds=("remove",))
    vault_events.start(thread=False)
    vault_events.notify("clip_save")
    vault_events.notify("remote_delete", "remove")
    vault_events.flush()
    assert [c[:2] for c in news] == [(frozenset({"new"}), ("clip_save",))]
    assert [c[:2] for c in removes] == [(frozenset({"remove"}), ("remote_delete",))]
    vault_events.notify("clip_save", "edit")
    vault_events.flush()
    assert len(news) == 1 and len(removes) == 1


def test_来源名和kind校验(monkeypatch, caplog):
    with pytest.raises(ValueError):
        vault_events.notify("没登记的来源")
    with pytest.raises(ValueError):
        vault_events.notify("clip_save", "changed")
    with pytest.raises(ValueError):
        vault_events.subscribe("t", lambda k, s: None, kinds=("new", "改了"))
    # 运行时（STRICT 关）：记警告，照常分发——任务收尾不能因为名字写错抛错
    monkeypatch.setattr(vault_events, "STRICT", False)
    calls, fn = _collector()
    vault_events.subscribe("t", fn)
    vault_events.start(thread=False)
    vault_events.notify("没登记的来源")
    vault_events.flush()
    assert "没登记的来源" in caplog.text and calls[0][1] == ("没登记的来源",)


# ---------------------------------------------------------------- github_sync 的订阅方

def _github_subs(monkeypatch):
    from core import github_sync
    done = []
    monkeypatch.setattr(github_sync, "schedule_sync", lambda: done.append("sync"))
    monkeypatch.setattr(github_sync, "_kick_tags", lambda: done.append("tags"))
    monkeypatch.setattr(github_sync, "_kick_related", lambda: done.append("related"))
    github_sync.subscribe_vault_events()
    assert {"github_sync", "tags", "related"} <= set(vault_events.subscribers())
    return done


# 用户定的规则（C7b）：写死在这里，不从 vault_events.ACTIONS 读，改了表这里会报
RULES = {
    "edit": ["sync"],
    "new": ["related", "sync", "tags"],
    "remove": ["related", "sync"],
}


@pytest.mark.parametrize("kind", vault_events.KINDS)
def test_github_sync订阅方_按kind做事_同一批只做一次(monkeypatch, kind):
    done = _github_subs(monkeypatch)
    vault_events.start(thread=False)
    for _ in range(3):
        vault_events.notify("clip_save", kind)
    vault_events.flush()
    assert sorted(done) == RULES[kind]


def test_ACTIONS和规则一致():
    names = {"sync": "github_sync", "tags": "tags", "related": "related"}
    assert {k: sorted(names[a] for a in v) for k, v in RULES.items()} == \
        {k: sorted(v) for k, v in vault_events.ACTIONS.items()}
    assert vault_events.kinds_for("tags") == {"new"}
    assert vault_events.kinds_for("related") == {"new", "remove"}
    assert vault_events.kinds_for("github_sync") == set(vault_events.KINDS)


@pytest.mark.parametrize("kinds, want", [
    (["edit", "edit"], ["sync"]),
    (["edit", "remove"], ["related", "sync"]),
    (["remove", "edit", "new"], ["related", "sync", "tags"]),
    (["new", "remove"], ["related", "sync", "tags"]),
    (["edit", "new"], ["related", "sync", "tags"]),
])
def test_混合kind合并_做的事是并集_每件只做一次(monkeypatch, kinds, want):
    done = _github_subs(monkeypatch)
    vault_events.start(thread=False)
    for i, k in enumerate(kinds):
        vault_events.notify("clip_save" if i % 2 else "reader_edit", k)
    vault_events.flush()
    assert sorted(done) == want


def test_混合kind合并_分发线程窗口里也是并集(monkeypatch):
    done = _github_subs(monkeypatch)
    monkeypatch.setattr(vault_events, "WINDOW", 0.3)
    vault_events.start()
    vault_events.notify("reader_edit", "edit")
    vault_events.notify("remote_delete", "remove")
    vault_events.notify("reader_edit", "edit")
    assert _wait(lambda: len(done) >= 2)
    time.sleep(0.4)
    assert sorted(done) == ["related", "sync"]


def test_notify_kinds_每种发一次_空的不发():
    with vault_events.record() as rec:
        vault_events.notify_kinds("cable_save", ["remove", "edit", "edit"])
        vault_events.notify_kinds("cable_save", set())
    assert rec == [("cable_save", "edit"), ("cable_save", "remove")]


def test_after_task薄壳_转调notify_legacy():
    from core import github_sync
    with vault_events.record() as rec:
        github_sync.after_task()
    assert rec == [("legacy", "new")]


# ---------------------------------------------------------------- 每个来源：真实入口恰好通知 1 次

@pytest.fixture
def summit_env(tmp_path, monkeypatch):
    """会议整理的任务表清空、名额换成就地跑（同 tests/test_job_registry.py 的 summit_env + _run_inline）。"""
    from apps.summit import server
    from core import jobs
    slots = jobs.JobSlots(2)

    def start(target, *args):
        try:
            target(*args)
        finally:
            slots.release()
    monkeypatch.setattr(slots, "start", start)
    monkeypatch.setattr(server, "HEAVY_JOBS", slots)
    with contextlib.ExitStack() as stack:
        for table in (server.JOBS, server.TRACK_JOBS, server.SIMPLE_JOBS, server.TRANSCRIBE_JOBS,
                      server.ACTIVE_OUTPUT_DIRS):
            stack.enter_context(mock.patch.dict(table, {}, clear=True))
        yield server


@pytest.fixture
def notes_env(tmp_path, monkeypatch):
    from apps.insight import server
    from core import jobs
    slots = jobs.JobSlots(2)

    def start(target, *args):
        try:
            target(*args)
        finally:
            slots.release()
    monkeypatch.setattr(slots, "start", start)
    monkeypatch.setattr(server, "HEAVY_JOBS", slots)
    with mock.patch.dict(server.JOBS, {}, clear=True):
        yield server


@pytest.fixture
def lib(tmp_path, monkeypatch):
    """临时笔记库；剪藏不下图、不问模型。"""
    from core import clip_capture, clips
    root = tmp_path / "vault"
    (root / "Spark").mkdir(parents=True)
    monkeypatch.setenv("SPARK_VAULT", str(root))
    monkeypatch.setattr(clip_capture, "_JOBS", {})
    monkeypatch.setattr(clips, "download_images", lambda images, r: (len(images), 0))
    monkeypatch.setattr(clip_capture, "_ask", lambda: None)
    return str(root)


def _clip_payload(title="文章", markdown="中文正文"):
    a = dict(url="https://example.com/a", title=title, source="Example", published="", markdown=markdown, images={})
    return dict(article=a, note="")


def _wait_clip(job_id):
    from core import clip_capture
    assert _wait(lambda: clip_capture.status(job_id)["done"]), "剪藏任务没做完"
    return clip_capture.status(job_id)


def _run_summit_job(env, lib, mp):
    from apps.summit import server

    def fake_process_job(**kw):
        return {"output_dir": lib, "index_path": "", "rows": [], "failed_entries": [], "unprocessed_entries": []}
    mp.setattr(server.pipeline, "process_job", fake_process_job)
    payload = {"summit_title": "节目A", "output_dir": lib, "content_type": "series", "backend": "api",
               "api_key": "k", "do_summary": True,
               "entries": [{"id": "e1", "title": "e1", "url": "https://x/e1", "source_type": "rss", "duration": 0}]}
    r = server.app.test_client().post("/api/run", json=payload)
    assert r.status_code == 200, r.get_json()
    assert server.JOBS[r.get_json()["job_id"]]["done"] is True


def _run_summit_simple_job(env, lib, mp):
    from apps.summit import server
    job_id = server._start_simple_job(lambda stop_flag: "ok")
    assert _wait(lambda: server.SIMPLE_JOBS[job_id]["done"])


def _run_summit_track(env, lib, mp):
    from apps.summit import server, subscriptions_store
    mp.setattr(subscriptions_store, "STORE_PATH", os.path.join(lib, "subs.json"))
    mp.setattr(server.tracking, "run_batch", lambda selections, **kw: {
        "processed": 0, "failed": [], "stopped": False, "warnings": [],
        "brief_path": None, "brief_markdown": None, "brief_error": None})
    sub = subscriptions_store.add(url="https://x/feed", name="某博客", category="测试", output_dir=lib,
                                  source_type="rss")
    r = server.app.test_client().post("/api/track/run", json={
        "selections": [{"sub_id": sub["id"], "entry_ids": ["e1"]}], "api_key": "k", "output_dir": lib})
    assert r.status_code == 200, r.get_json()
    assert server.TRACK_JOBS[r.get_json()["job_id"]]["done"] is True


def _run_summit_transcribe(env, lib, mp):
    from apps.summit import server
    mp.setattr(server.transcribe_batch, "scan", lambda roots: [{"rows": [1, 2]}])
    mp.setattr(server.llm_config, "resolve", lambda *a, **k: {"backend": "api"})
    mp.setattr(server.transcribe_batch, "run", lambda items, **kw: {"done": 2})
    body, status = server._start_transcribe_batch()
    assert status == 200 and server.TRANSCRIBE_JOBS[body["job_id"]]["done"] is True


def _run_notes_import(env, lib, mp):
    from apps.insight import link_import, server, uploads
    mp.setattr(uploads, "UPLOADS_ROOT", os.path.join(lib, "_uploads"))
    mp.setattr(link_import, "import_urls", lambda dest, urls, progress, stop_flag=None, youtube_root=None: ([], []))
    r = server.app.test_client().post("/api/import_links", json={"text": "https://example.com/a"})
    assert r.status_code == 200, r.get_json()
    assert server.JOBS[r.get_json()["job_id"]]["done"] is True


def _run_notes_report(env, lib, mp):
    from apps.insight import pipeline, server
    mp.setattr(pipeline, "run", lambda cfg, progress: {"ok": 1})
    job_id = server._new_job("report", 1, "x")
    server._run_job(job_id, pipeline.RunConfig(vault_root=lib, notes=[], backend="api", output_dir=lib))
    assert server.JOBS[job_id]["ok"] is True


def _run_notes_deck(env, lib, mp):
    from apps.insight import server
    md = os.path.join(lib, "报告.md")
    with open(md, "w", encoding="utf-8") as f:
        f.write("# 报告\n")
    mp.setattr(server, "_root_dir", lambda data: lib)
    mp.setattr(server, "_out_dir", lambda data: lib)
    mp.setattr(server, "_safe_report_path", lambda p, root, out: md)
    mp.setattr(server, "_resolve_llm", lambda data: ({"backend": "api", "api_key": "k", "api_base": "",
                                                      "model": "m"}, None))

    def boom(*a, **k):
        raise RuntimeError("不调模型")
    mp.setattr(server.deck, "generate", boom)
    r = server.app.test_client().post("/api/deck", json={"path": md})
    assert r.status_code == 200, r.get_json()
    job_id = r.get_json()["job_id"]
    assert _wait(lambda: server.JOBS[job_id]["done"])


def _run_clip_save(env, lib, mp):
    from core import clip_capture
    job = clip_capture.start(_clip_payload())
    st = _wait_clip(job["id"])
    assert not st["error"] and st["path"].startswith("Spark/剪藏/")


def _run_clip_stub(env, lib, mp):
    from core import clip_capture
    job_id = clip_capture._new_job("准备中")
    clip_capture._save_stub(job_id, "https://example.com/x", "占位", "", lib, "", why="抓不到")
    assert clip_capture.status(job_id)["path"]


def _prepare_stub(lib, mp):
    """先存一篇占位（在记录之外做，这次通知不算在被测来源里）。"""
    from core import clip_capture
    job_id = clip_capture._new_job("准备中")
    clip_capture._save_stub(job_id, "https://example.com/a", "", "", lib, "")
    return clip_capture.status(job_id)["path"]


def _prepare_clip(lib, mp):
    from core import clip_capture
    return _wait_clip(clip_capture.start(_clip_payload())["id"])["path"]


def _run_clip_refetch(rel, lib, mp):
    from core import clip_capture
    job = clip_capture.start_refetch({"path": rel, "article": _clip_payload()["article"]})
    st = _wait_clip(job["id"])
    assert st["phase"] == "已补抓", st.get("error")


def _run_clip_fill(rel, lib, mp):
    from core import clip_capture
    mp.setattr(clip_capture, "_fill_one", lambda *a: "")
    job_id = clip_capture._new_job("补")
    clip_capture._fill_run(job_id, [rel], "fill", lib)
    assert clip_capture.status(job_id)["phase"] == "补好了"


def _run_clip_video(rel, lib, mp):
    import os
    from core import clip_capture, clip_video, sources
    full = os.path.join(lib, *rel.split("/"))
    text = open(full, encoding="utf-8").read()
    text = text.replace("\n---\n", "\nurl: https://x.com/a/status/123\nvideo_url: https://video.twimg.com/v/1.mp4\n---\n", 1)
    open(full, "w", encoding="utf-8").write(text)
    mp.setattr(sources, "http_download", lambda url, dest, mx, timeout=60, **kw: open(dest, "wb").write(b"\0\0\0\x18ftypmp42" + b"\0" * 20))
    job_id = clip_capture._new_job("下载", kind="video")
    clip_video._run(job_id, rel, "https://video.twimg.com/v/1.mp4", "123", 1000)
    assert clip_capture.status(job_id)["phase"] == "视频已下载", clip_capture.status(job_id)


def _run_paper_save(env, lib, mp):
    from core import clip_capture, papers
    mp.setattr(papers, "find_existing", lambda root, **k: None)
    mp.setattr(clip_capture, "_process", lambda *a, **k: None)
    article = dict(_clip_payload("论文")["article"], pdf="")
    job_id = clip_capture._new_job("论文")
    papers._run(job_id, lib, "", {"url": article["url"]}, lambda: (article, None, []))
    st = clip_capture.status(job_id)
    assert st["phase"] == "已保存" and st["path"].startswith("Spark/论文/"), st


def _run_track_translate(env, lib, mp):
    from core import clip_capture, track_translate
    mp.setattr(track_translate, "fill_one", lambda full, ask, progress: "")
    job_id = clip_capture._new_job("翻译")
    track_translate._fill_run(job_id, ["Spark/信息跟进/某源/a.md"], lib, ask=None)
    assert clip_capture.status(job_id)["phase"] == "翻译好了"


def _run_cleanup(env, lib, mp):
    from core import cleanup
    mp.setattr(cleanup, "scan", lambda source="电脑": {"certain": [], "unsure": [], "dups": []})
    assert cleanup.run_task({"action": "scan"}).startswith("扫描完了")


def _runner():
    from core import remote_tasks as rt
    return rt.Runner(lambda *a: (500, None), None)


REVIEW_REL = "output/复盘/复盘_测试.md"


def _write(lib, rel, text):
    full = os.path.join(lib, *rel.split("/"))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as f:
        f.write(text)
    return full


def _run_remote_save(env, lib, mp):
    """真的 save_file：笔记库里没有这篇 → 写新的一篇 → new。"""
    text = _runner()._save({"type": "save", "path": REVIEW_REL, "content": "# 复盘\n"})
    assert "存进了笔记库" in text and os.path.isfile(os.path.join(lib, *REVIEW_REL.split("/")))


def _trash(lib, mp):
    from core import remote_tasks as rt
    trash = os.path.join(os.path.dirname(lib), "Trash")
    mp.setattr(rt, "trash_dir", lambda: trash)
    return trash


def _prepare_review(lib, mp):
    _write(lib, REVIEW_REL, "# 复盘\n")
    return REVIEW_REL


def _run_remote_delete(rel, lib, mp):
    trash = _trash(lib, mp)
    assert "移进了废纸篓" in _runner()._delete({"type": "delete", "path": rel})
    assert os.listdir(trash) == ["复盘_测试.md"]


def _hook(mp, hook, fn):
    mp.setattr(hook, "get", lambda: fn)


TRACK_TASK = {"type": "track_item", "folder": "Spark/信息跟进/某源", "entry": {"id": "e1", "title": "一篇"},
              "summary": {}, "name": "a.md", "content": "# 一篇\n"}
EPISODE_TASK = {"type": "episode_item", "folder": "Spark/某节目",
                "entry": {"id": "e1", "title": "一期", "publish_date": "20261115", "url": "https://x/e1",
                          "duration": 60},
                "summary": {}, "paragraphs": [(0.0, "你好。")], "lang": "zh"}


def _real_item_hooks(mp):
    """用真的 tracking.save_item / save_episode（它们在真写了文件的地方记 kind）。"""
    from apps.summit import tracking
    from core.services import item_save
    _hook(mp, item_save.TRACK_ITEM, tracking.save_item)
    _hook(mp, item_save.EPISODE, tracking.save_episode)


def _run_remote_track_item(env, lib, mp):
    import copy
    _real_item_hooks(mp)
    assert "存进了笔记库" in _runner()._track_item(copy.deepcopy(TRACK_TASK))


ARTICLE = "Spark/剪藏/20261115_a.md"


def _prepare_article(lib, mp):
    _write(lib, ARTICLE, '---\ntitle: "文章"\n---\n\n# 文章\n\n第一句话。第二句话。\n')
    return ARTICLE


def _run_remote_images(rel, lib, mp):
    task = {"type": "images", "path": rel, "images": {"Spark/剪藏/attachments/x.png": "https://example.com/x.png"}}
    assert "图片下了 1 张" in _runner()._images(task)


class _Book:
    """cable_sync._save_now 要的任务记录：只要 waiting / tasks / update。"""

    def __init__(self, tasks):
        self.tasks = {str(i): {"task": t} for i, t in enumerate(tasks)}
        self.done = {}

    def waiting(self):
        return list(self.tasks)

    def update(self, tid, state, text, **extra):
        self.done[tid] = (state, text)


def _run_cable_save(env, lib, mp):
    from core import cable_sync
    book = _Book([{"type": "save", "path": REVIEW_REL, "content": "# 复盘\n"}])
    assert cable_sync._save_now(book) == 1, book.done


def _run_api_sync(env, lib, mp):
    import hashlib
    from werkzeug.test import Client
    from core.api_v1 import app as api_app
    body = "# 复盘\n".encode("utf-8")
    r = Client(api_app.create_app(api_app.LOCAL)).put(
        "/sync/file", query_string={"path": REVIEW_REL}, data=body,
        headers={api_app.CLIENT_VERSION_HEADER: "1", "Idempotency-Key": "k-api-sync",
                 "X-Content-SHA256": hashlib.sha256(body).hexdigest()})
    assert r.status_code == 200, r.get_data(as_text=True)


def _flag(lib, rel="剪藏/20261115_a.md", key="starred", on=True):
    import spark
    from werkzeug.test import Client
    return Client(spark.application).post("/read/api/flag", json={"path": rel, "key": key, "on": on})


def _run_reader_edit(rel, lib, mp):
    r = _flag(lib)
    assert r.status_code == 200, r.get_json()


def _run_reader_excerpt(rel, lib, mp):
    import spark
    from werkzeug.test import Client
    mtime = str(os.stat(os.path.join(lib, *rel.split("/"))).st_mtime_ns)
    r = Client(spark.application).post("/read/api/excerpt", json={"path": rel.split("/", 1)[1], "mtime": mtime,
                                                                  "text": "第一句话"})
    assert r.status_code == 200, r.get_json()


def _run_reader_delete(rel, lib, mp):
    import spark
    from werkzeug.test import Client
    trash = _trash(lib, mp)
    r = Client(spark.application).post("/read/api/delete", json={"path": rel.split("/", 1)[1]})
    assert r.status_code == 200, r.get_json()
    assert os.listdir(trash) == ["20261115_a.md"]


def _run_jotting_save(env, lib, mp):
    from core import jottings
    assert jottings.create("想法", "正文").startswith(jottings.DIR + "/")


def _run_review_save(env, lib, mp):
    from core import review
    path = review._write("reading", "复盘标题", ["时间"], "正文", "复盘_x.md")
    assert path.startswith(os.path.join(lib, "output"))


def _run_review_followup(rel, lib, mp):
    from core import review
    mp.setattr(review, "_llm", lambda prompt, max_tokens=0: "答案")
    review.followup(rel, "问题？")


PAPER = "Spark/论文/20261115_p.md"


def _prepare_paper(lib, mp):
    _write(lib, PAPER, '---\ntitle: "论文"\n---\n\n# 论文\n\n正文\n')
    return PAPER


def _run_paper_ask_save(rel, lib, mp):
    from core import paper_read
    assert "答" in paper_read.save(rel, [{"q": "问", "a": "答"}])


def _run_tag_edit(env, lib, mp):
    from core import tags
    tags.set_alias("大语言模型", "大模型")
    assert tags.load()["aliases"] == {"大语言模型": "大模型"}


def _run_remark_edit(env, lib, mp):
    from core import remarks
    os.makedirs(os.path.join(lib, "Spark", "播客", "某节目"))
    got = remarks.write_source("播客/某节目", "一句备注", "", name="某节目")
    assert got["note"] == "一句备注"


def _run_agent_edit(env, lib, mp):
    from core.agent_ops import writer
    d = os.path.join(lib, "Spark", "剪藏")
    os.makedirs(d)
    open(os.path.join(d, "20261101_a.md"), "w", encoding="utf-8").write("---\ntitle: \"A\"\n---\n\n# A\n")
    got = writer.write_batch(lib, [{"path": "剪藏/20261101_a.md", "new": "---\ntitle: \"B\"\n---\n\n# B\n"}],
                             source="agent_edit")
    assert got["done"]


def _run_organize_rules(env, lib, mp):
    from core import organize_rules
    organize_rules.add("实验室博客", {"folder": "信息/x"})
    assert len(organize_rules.load()) == 1


def _run_fold_digest(env, lib, mp):
    from core import fold_digest
    fold_digest.save({"rule_id": "0123456789ab", "rule_name": "组", "members": ["信息/x/a.md"], "summary": ["一段"],
                      "themes": [], "blurbs": {}, "written_at": 1, "written_by": "mac"})
    assert fold_digest.load("0123456789ab") is not None


def _run_agent_profile(env, lib, mp):
    from core import agent_profile
    assert agent_profile.set_name("小星") == "小星"


def _run_summit_organize(env, lib, mp):
    import pathlib as _pl
    from apps.summit import server
    src = "https://example.com/summit"
    mp.setattr(server.recording_guide, "source_url", lambda s: s)
    mp.setattr(server.recording_guide, "guide_directory", lambda out, s: _pl.Path(lib) / "大会")
    mp.setattr(server.recording_guide, "_json", lambda p: {"source_url": src})
    mp.setattr(server.recording_grouping, "validate", lambda *a: {})
    mp.setattr(server.recording_organizer, "organize", lambda **k: {"files": []})
    r = server.app.test_client().post("/api/recording_groups", json={"source": src, "output_dir": lib})
    assert r.status_code == 200, r.get_json()


def _run_summit_rename(env, lib, mp):
    from apps.summit import server
    mp.setattr(server.pipeline, "rename_series_by_date", lambda out, content_type=None: {"renamed": 0})
    r = server.app.test_client().post("/api/rename_by_date", json={"output_dir": lib})
    assert r.status_code == 200, r.get_json()


VAULT_PW = "vault password pw"
VAULT_CLIP = "Spark/剪藏/20261109_v.md"


def _vault_setup(lib, mp):
    """保险箱用的假环境：废纸篓、弱 KDF、新的解锁状态、一篇剪藏、客户端。"""
    from core import remote_tasks, vault_safe
    from werkzeug.test import Client
    import spark
    mp.setattr(remote_tasks, "trash_dir", lambda: os.path.join(os.path.dirname(lib), "trash"))
    mp.setattr(vault_safe, "TEST_KDF_ITERATIONS", 1000)
    mp.setattr(vault_safe, "SESSION", vault_safe.Session())
    _write(lib, VAULT_CLIP, '---\ntitle: "保险"\n---\n\n# 保险\n\n正文\n')
    return Client(spark.application)


def _prepare_vault_created(lib, mp):
    c = _vault_setup(lib, mp)
    assert c.post("/read/api/vault/create", json={"password": VAULT_PW}).status_code == 200
    return c


def _prepare_vault_put(lib, mp):
    c = _prepare_vault_created(lib, mp)
    r = c.post("/read/api/vault/put", json={"path": VAULT_CLIP[len("Spark/"):]})
    assert r.status_code == 200, r.get_json()
    return c, r.get_json()["id"]


def _run_vault(env, lib, mp):
    c = _vault_setup(lib, mp)
    assert c.post("/read/api/vault/create", json={"password": VAULT_PW}).status_code == 200


def _run_vault_put(c, lib, mp):
    r = c.post("/read/api/vault/put", json={"path": VAULT_CLIP[len("Spark/"):]})
    assert r.status_code == 200, r.get_json()


def _run_vault_take(prep, lib, mp):
    c, fid = prep
    assert c.post("/read/api/vault/take", json={"id": fid}).status_code == 200


def _run_vault_delete(prep, lib, mp):
    c, fid = prep
    assert c.post("/read/api/vault/delete", json={"id": fid}).status_code == 200


def _run_legacy(env, lib, mp):
    from core import github_sync
    github_sync.after_task()


DRIVERS = {
    "summit_job": _run_summit_job,
    "summit_simple_job": _run_summit_simple_job,
    "summit_track": _run_summit_track,
    "summit_transcribe": _run_summit_transcribe,
    "notes_import": _run_notes_import,
    "notes_report": _run_notes_report,
    "notes_deck": _run_notes_deck,
    "clip_save": _run_clip_save,
    "clip_stub": _run_clip_stub,
    "clip_refetch": _run_clip_refetch,
    "clip_fill": _run_clip_fill,
    "clip_video": _run_clip_video,
    "paper_save": _run_paper_save,
    "track_translate": _run_track_translate,
    "cleanup": _run_cleanup,
    "remote_save": _run_remote_save,
    "remote_delete": _run_remote_delete,
    "remote_track_item": _run_remote_track_item,
    "legacy": _run_legacy,
    "remote_images": _run_remote_images,
    "cable_save": _run_cable_save,
    "api_sync": _run_api_sync,
    "reader_edit": _run_reader_edit,
    "reader_excerpt": _run_reader_excerpt,
    "reader_delete": _run_reader_delete,
    "jotting_save": _run_jotting_save,
    "review_save": _run_review_save,
    "review_followup": _run_review_followup,
    "paper_ask_save": _run_paper_ask_save,
    "tag_edit": _run_tag_edit,
    "remark_edit": _run_remark_edit,
    "agent_edit": _run_agent_edit,
    "organize_rules": _run_organize_rules,
    "fold_digest": _run_fold_digest,
    "agent_profile": _run_agent_profile,
    "summit_organize": _run_summit_organize,
    "summit_rename": _run_summit_rename,
    "vault": _run_vault, "vault_put": _run_vault_put, "vault_take": _run_vault_take,
    "vault_delete": _run_vault_delete,
}


PREPARE = {"clip_refetch": _prepare_stub, "clip_fill": _prepare_clip, "clip_video": _prepare_clip,   # 驱动前先在记录之外做的准备
           "remote_delete": _prepare_review, "review_followup": _prepare_review,
           "remote_images": _prepare_article, "reader_edit": _prepare_article, "reader_excerpt": _prepare_article,
           "reader_delete": _prepare_article, "paper_ask_save": _prepare_paper,
           "vault_put": _prepare_vault_created, "vault_take": _prepare_vault_put, "vault_delete": _prepare_vault_put}

# 每个来源这次驱动该发的 (kind, ...)。C7a 时全是 new；C7b 按 kind 规则改的写在注释里
EXPECT = {
    "summit_job": ["new"], "summit_simple_job": ["new"], "summit_track": ["new"], "summit_transcribe": ["new"],
    "notes_import": ["new"], "notes_report": ["new"], "notes_deck": ["new"],
    "clip_save": ["new"], "clip_stub": ["new"], "paper_save": ["new"], "legacy": ["new"],
    "clip_refetch": ["new"],         # 占位第一次补上正文（C7b 修正：内容是新的）
    "clip_fill": ["edit"],           # C7b：补摘要、翻译
    "clip_video": ["edit"],          # 下载视频：只改文件头和正文里那一行
    "track_translate": ["edit"],     # C7b：补译文
    "cleanup": ["edit"],             # C7b：只动图片和 .cleanup.json
    "remote_save": ["new"],          # 按实际写的：这次是新的一篇
    "remote_delete": ["remove"],     # C7b：删掉一篇
    "remote_track_item": ["new"],
    "remote_images": ["edit"],
    "cable_save": ["new"],
    "api_sync": ["new"],
    "reader_edit": ["edit"],
    "reader_excerpt": ["edit", "new"],   # 原文加了高亮（edit），摘录本第一次建（new）
    "reader_delete": ["remove"],
    "jotting_save": ["new"],
    "review_save": ["new"],
    "review_followup": ["edit"],
    "paper_ask_save": ["edit"],
    "tag_edit": ["edit"],
    "remark_edit": ["edit"],
    "agent_edit": ["edit"],
    "organize_rules": ["edit"],
    "fold_digest": ["edit"],
    "agent_profile": ["edit"],
    "summit_organize": ["new"],
    "summit_rename": ["new"],
    "vault": ["edit"],                    # .vault.json 新建（要同步，不补标签）
    "vault_put": ["new", "remove"],       # 密文是新文件；原文移走
    "vault_take": ["edit", "new"],        # 原文写回；密文移走
    "vault_delete": ["remove"],
}


def test_每个来源都有驱动用例():
    assert set(DRIVERS) == set(vault_events.SOURCES) == set(EXPECT)


@pytest.mark.parametrize("source", sorted(vault_events.SOURCES))
def test_每个来源_真实入口恰好通知1次(source, summit_env, notes_env, lib, monkeypatch):
    prep = PREPARE[source](lib, monkeypatch) if source in PREPARE else None
    with vault_events.record() as rec:
        DRIVERS[source](prep, lib, monkeypatch)
        _wait(lambda: rec)           # 有的入口在后台线程的 finally 里发
        time.sleep(0.05)             # 再等一下：不该有第二次
    assert rec == [(source, k) for k in EXPECT[source]]


def test_episode_item也是remote_track_item(monkeypatch, lib, summit_env):
    import copy
    _real_item_hooks(monkeypatch)
    with vault_events.record() as rec:
        assert "存进了笔记库" in _runner()._track_item(copy.deepcopy(EPISODE_TASK))
    assert rec == [("remote_track_item", "new")]


@pytest.mark.parametrize("task", [TRACK_TASK, EPISODE_TASK], ids=["track_item", "episode_item"])
def test_信息和节目_重复交来没写_不发(monkeypatch, lib, summit_env, task):
    import copy
    _real_item_hooks(monkeypatch)
    _runner()._track_item(copy.deepcopy(task))
    with vault_events.record() as rec:
        assert "已经有了" in _runner()._track_item(copy.deepcopy(task))
    assert rec == []


def test_节目补上整理稿发edit(monkeypatch, lib, summit_env):
    import copy
    from apps.summit import tracking
    _real_item_hooks(monkeypatch)
    _runner()._track_item(copy.deepcopy(EPISODE_TASK))
    monkeypatch.setattr(tracking, "_save_episode_speech", lambda *a, **k: a[2].__setitem__(
        "speech_relative_path", "speech/x.md"))
    with vault_events.record() as rec:
        text = _runner()._track_item(dict(copy.deepcopy(EPISODE_TASK), speech={"text": "稿", "mode": "zh"}))
    assert "补上了整理稿" in text and rec == [("remote_track_item", "edit")]


def test_占位之外的重新抓取_force_发edit(lib, monkeypatch):
    from core import clip_capture
    rel = _prepare_clip(lib, monkeypatch)
    with vault_events.record() as rec:
        job = clip_capture.start_refetch({"path": rel, "force": True,
                                          "article": _clip_payload(markdown="新的中文正文")["article"]})
        st = _wait_clip(job["id"])
    assert st["phase"] == "已补抓", st.get("error")
    assert rec == [("clip_refetch", "edit")]


def test_主题检索不通知(notes_env, lib, monkeypatch):
    from apps.insight import server
    monkeypatch.setattr(server.search, "find", lambda *a, **k: {"candidates": [], "senses": [], "chosen": "",
                                                               "meaning": ""})
    monkeypatch.setattr(server, "activity", SimpleNamespace(recent_activity=lambda d: [],
                                                            record_search=lambda *a, **k: None))
    params = {"root": lib, "exclude_output": False, "output_dir": lib, "backend": "api", "api_base": "",
              "api_key": "k", "model": "m", "topic": "芯片", "date_from": "", "folder": "", "candidates": 10,
              "do_screen": False, "timeout": 60, "sense": None, "senses": None}
    job_id = server._new_job("search", 1, "x")
    with vault_events.record() as rec:
        server._search_worker(job_id, params)()
        time.sleep(0.05)
    job = server.JOBS[job_id]
    assert job["done"] and job["ok"], job
    assert rec == []


# ---------------------------------------------------------------- 检查：没人绕过 vault_events

NAMES = ("after_task", "_kick_tags", "_kick_related")
SCHEDULE_SYNC_ALLOWED = {"core/tags.py": 1, "core/related_store.py": 1}   # 补标签结束、推荐重写后：刻意不走通知
SKIP_DIRS = {"tests", "web", "node_modules", "__pycache__", "venv", ".venv", "build", "dist"}
OWNERS = {"core/vault_events.py", "core/github_sync.py"}


def _code_files(root: pathlib.Path):
    for p in sorted(root.rglob("*.py")):
        rel = p.relative_to(root)
        if any(part in SKIP_DIRS or part.startswith(".") for part in rel.parts[:-1]):
            continue
        if rel.name == "conftest.py" or rel.name.startswith("test_"):
            continue
        yield p


def uses(path: pathlib.Path) -> dict:
    """这个文件里 X.after_task / X._kick_tags / X._kick_related / X.schedule_sync 的出现（调用或取属性），
    以及 from core.github_sync import 这几个名字。返回 {名字: [行号, ...]}。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: dict = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in NAMES + ("schedule_sync",):
            found.setdefault(node.attr, []).append(node.lineno)
        elif isinstance(node, ast.ImportFrom) and (node.module or "").endswith("github_sync"):
            for a in node.names:
                if a.name in NAMES + ("schedule_sync",):
                    found.setdefault(a.name, []).append(node.lineno)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr" \
                and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) \
                and node.args[1].value in NAMES:
            found.setdefault(node.args[1].value, []).append(node.lineno)
    return found


def test_除了vault_events和github_sync_没人直接调after_task和kick():
    files = list(_code_files(ROOT))
    rels = {str(p.relative_to(ROOT)) for p in files}
    assert {"spark.py", "core/clip_capture.py", "apps/summit/server.py"} <= rels
    bad, sched = {}, {}
    for p in files:
        rel = str(p.relative_to(ROOT))
        if rel in OWNERS:
            continue
        hits = uses(p)
        direct = {k: v for k, v in hits.items() if k in NAMES}
        if direct:
            bad[rel] = direct
        if "schedule_sync" in hits:
            sched[rel] = len(hits["schedule_sync"])
    assert bad == {}, bad
    assert sched == SCHEDULE_SYNC_ALLOWED, sched


@pytest.mark.parametrize("snippet, hit", [
    ("from core import github_sync\ngithub_sync.after_task()\n", "after_task"),
    ("from core import github_sync as g\ng._kick_tags()\n", "_kick_tags"),
    ("from core.github_sync import _kick_related\n", "_kick_related"),
    ("cb = github_sync.after_task\n", "after_task"),                 # 当回调传出去也算
    ("getattr(github_sync, 'after_task')()\n", "after_task"),
    ("github_sync.schedule_sync()\n", "schedule_sync"),
    ("def _kick_related(root):\n    pass\n_kick_related('x')\n", None),   # tags.py 自己的同名函数不算
    ("vault_events.notify('clip_save')\n", None),
    ("x = 'after_task'\n", None),                                     # 设置里的取值 after_task 不算
])
def test_检查本身_认得各种写法(tmp_path, snippet, hit):
    f = tmp_path / "x.py"
    f.write_text(snippet, encoding="utf-8")
    got = uses(f)
    assert (set(got) == {hit}) if hit else (got == {}), got


# ---------------------------------------------------------------- 启动登记、没启动的警告、stop 超时后再 start

def test_stop超时后再start_只有一个分发线程在取队列():
    """订阅方卡住超过 stop 的超时：旧线程还活着，但不能跟新线程抢队列；订阅方返回后旧线程自己退出。"""
    release = threading.Event()
    entered = threading.Event()

    def slow(kinds, sources):
        entered.set()
        release.wait(5)
    vault_events.subscribe("slow", slow)
    vault_events.start()
    vault_events.notify("clip_save")
    assert entered.wait(3)
    old = vault_events._STATE["thread"]
    vault_events.stop(timeout=0.1)
    assert old.is_alive()                       # 还卡在订阅方里
    vault_events.unsubscribe("slow")
    calls, fn = _collector()
    vault_events.subscribe("f", fn)
    vault_events.start()
    new = vault_events._STATE["thread"]
    release.set()                               # 旧线程从订阅方返回
    for _ in range(6):
        vault_events.notify("paper_save")
        time.sleep(0.25)
    assert _wait(lambda: len(calls) >= 6)
    assert {c[2] for c in calls} == {new.ident}
    assert _wait(lambda: not old.is_alive())
    assert [t for t in threading.enumerate() if t.name == "spark-vault-events"] == [new]


def test_分发没启动时_运行时警告一次(monkeypatch, caplog):
    monkeypatch.setattr(vault_events, "STRICT", False)
    monkeypatch.setattr(vault_events, "_WARNED_OFF", False)
    with caplog.at_level("WARNING", logger="core.vault_events"):
        for _ in range(3):
            vault_events.notify("clip_save")
    assert caplog.text.count("分发没启动") == 1
    assert vault_events._QUEUE.empty()


def test_spark_main_启动时登记订阅方并开分发线程(monkeypatch):
    import atexit
    import signal
    import spark
    monkeypatch.setenv("SPARK_NO_BROWSER", "1")
    from server import server
    for obj, name in [(server, "run_simple"), (spark.model_catalog, "start_background_refresh"),
                      (spark.remote_tasks, "start"), (spark.cable_sync, "configure"),
                      (spark.cable_sync, "start_auto"), (spark.cleanup, "start_auto"),
                      (spark.search_index, "start_background_refresh"),
                      (spark.related_store, "refresh_async"), (atexit, "register"), (signal, "signal")]:
        monkeypatch.setattr(obj, name, lambda *a, **k: None)
    from core.services import covers as covers_service
    monkeypatch.setattr(covers_service, "start_background_refresh", lambda *a, **k: None)
    assert vault_events.running() is None
    spark.main()
    assert vault_events.running() == "thread"
    assert {"github_sync", "tags", "related"} <= set(vault_events.subscribers())


def _main_calls(path: pathlib.Path) -> set:
    """这个文件的 `if __name__ == "__main__":` 块和 main() 里调到的函数（写法原样）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = set()
    for node in tree.body:
        if (isinstance(node, ast.If) and "__main__" in ast.unparse(node.test)) \
                or (isinstance(node, ast.FunctionDef) and node.name == "main"):
            out |= {ast.unparse(n.func) for n in ast.walk(node) if isinstance(n, ast.Call)}
    return out


@pytest.mark.parametrize("rel", ["apps/read/server.py", "apps/summit/server.py",
                                 "apps/insight/server.py"])
def test_各app单独启动时也登记订阅方(rel):
    calls = _main_calls(ROOT / rel)
    assert "github_sync.subscribe_vault_events" in calls and "vault_events.start" in calls, calls


# ---------------------------------------------------------------- C7b：同一个入口按实际写了什么发 kind

def _rec_of(fn):
    with vault_events.record() as rec:
        fn()
    return rec


def test_remote_save_改已有的发edit_一样的不发(lib, monkeypatch):
    _write(lib, REVIEW_REL, "# 旧\n")
    rec = _rec_of(lambda: _runner()._save({"type": "save", "path": REVIEW_REL, "content": "# 新\n", "replace": True}))
    assert rec == [("remote_save", "edit")]
    rec = _rec_of(lambda: _runner()._save({"type": "save", "path": REVIEW_REL, "content": "# 新\n"}))
    assert rec == [], "笔记库里已经有了：什么都没写，不发"


def test_remote_delete_已经没有了不发(lib, monkeypatch):
    _trash(lib, monkeypatch)
    rec = _rec_of(lambda: _runner()._delete({"type": "delete", "path": REVIEW_REL}))
    assert rec == []


def test_remote_purge_images_只挪图片发edit(lib, monkeypatch):
    from core import cleanup
    trash = _trash(lib, monkeypatch)
    monkeypatch.setattr(cleanup, "moves_paused", lambda root: "")
    _write(lib, "Spark/剪藏/attachments/x.png", "png")
    task = {"type": "purge_images", "path": ARTICLE, "images": ["Spark/剪藏/attachments/x.png"]}
    rec = _rec_of(lambda: _runner()._purge_images(task))
    assert os.listdir(trash) == ["x.png"]
    assert rec == [("remote_images", "edit")]


def test_cable_一批里新建_修改_删除_各发一次(lib, monkeypatch):
    from core import cable_sync
    _trash(lib, monkeypatch)
    _write(lib, "output/复盘/改的.md", "# 旧\n")
    _write(lib, "output/复盘/删的.md", "# 删\n")
    book = _Book([
        {"type": "save", "path": "output/复盘/新的.md", "content": "# 新\n"},
        {"type": "save", "path": "output/复盘/改的.md", "content": "# 改\n", "replace": True},
        {"type": "delete", "path": "output/复盘/删的.md"},
        {"type": "save", "path": "output/复盘/新的.md", "content": "# 新\n"},   # 重复交来：不写
    ])
    rec = _rec_of(lambda: cable_sync._save_now(book))
    assert all(state == "done" for state, _ in book.done.values()), book.done
    assert rec == [("cable_save", "edit"), ("cable_save", "new"), ("cable_save", "remove")]


def test_cable_什么都没写_不发(lib, monkeypatch):
    from core import cable_sync
    _write(lib, REVIEW_REL, "# 一样\n")
    book = _Book([{"type": "save", "path": REVIEW_REL, "content": "# 一样\n"}])
    rec = _rec_of(lambda: cable_sync._save_now(book))
    assert book.done["0"][0] == "done" and rec == []


def test_cable_不再直接排推荐重算(lib, monkeypatch):
    """改前 _save_now 收进文件就直接 related_store.refresh_async；现在交给 vault_events 的订阅方（按 kind）。"""
    from core import cable_sync, related_store
    called = []
    monkeypatch.setattr(related_store, "refresh_async", lambda *a, **k: called.append(1))
    _write(lib, REVIEW_REL, "# 旧\n")
    book = _Book([{"type": "save", "path": REVIEW_REL, "content": "# 改\n", "replace": True}])
    rec = _rec_of(lambda: cable_sync._save_now(book))
    assert rec == [("cable_save", "edit")] and called == []


def test_阅读页_没改文件的操作不发(lib, monkeypatch):
    _prepare_article(lib, monkeypatch)
    assert _rec_of(lambda: _flag(lib, key="later", on=False)) == [], "本来就不在稍后再读里：文件不动"
    assert _rec_of(lambda: _flag(lib, key="later", on=True)) == [("reader_edit", "edit")]
    assert _rec_of(lambda: _flag(lib, key="later", on=True)) == []


def test_阅读页_划线_已经划过的不发(lib, monkeypatch):
    import spark
    from werkzeug.test import Client
    full = _write(lib, ARTICLE, '---\ntitle: "文章"\n---\n\n# 文章\n\n一 ==重点== 二\n')
    c = Client(spark.application)

    def hl():
        r = c.post("/read/api/highlight", json={"path": "剪藏/20261115_a.md", "text": "重点",
                                               "mtime": str(os.stat(full).st_mtime_ns)})
        assert r.status_code == 200, r.get_json()
    assert _rec_of(hl) == []
    def unhl():
        r = c.post("/read/api/highlight", json={"path": "剪藏/20261115_a.md", "text": "重点", "remove": True,
                                               "mtime": str(os.stat(full).st_mtime_ns)})
        assert r.status_code == 200, r.get_json()
    assert _rec_of(unhl) == [("reader_edit", "edit")]


def test_阅读页_第二次摘录只发edit(lib, monkeypatch):
    _prepare_article(lib, monkeypatch)
    _run_reader_excerpt(ARTICLE, lib, monkeypatch)
    _write(lib, ARTICLE, '---\ntitle: "文章"\n---\n\n# 文章\n\n第三句话。\n')
    assert _rec_of(lambda: _run_reader_excerpt(ARTICLE, lib, monkeypatch)) == [("reader_excerpt", "edit")]


def test_随手记修改发edit(lib):
    from core import jottings
    rel = jottings.create("想法", "正文")
    full = os.path.join(lib, *rel.split("/"))
    with open(full, encoding="utf-8") as f:
        base = jottings.sha256(f.read())
    assert _rec_of(lambda: jottings.update(rel, "想法", "改过", base)) == [("jotting_save", "edit")]


def test_复盘同名覆盖发edit(lib):
    from core import review
    review._write("reading", "复盘", [], "一", "复盘_同名.md")
    assert _rec_of(lambda: review._write("reading", "复盘", [], "二", "复盘_同名.md")) == [("review_save", "edit")]


def test_讨论存成复盘发new(lib):
    from core import discuss
    rec = _rec_of(lambda: discuss.save("", [{"q": "问", "a": "答"}]))
    assert rec == [("review_save", "new")]


# ---------------------------------------------------------------- C7b：不转圈

def test_订阅方自己写的不再发通知_不转圈(lib, monkeypatch):
    """三个订阅方真的去写：补标签写 .tags.json（tags.update，补标签任务走的就是它）、重算推荐写 .related.json、
    同步只排定时器。分发一批 new 之后队列里不该冒出新事件。"""
    from core import github_sync, related_store, tags
    _prepare_article(lib, monkeypatch)
    sync = []
    monkeypatch.setattr(github_sync, "schedule_sync", lambda: sync.append(1))
    monkeypatch.setattr(related_store, "_sync_after_write", lambda: sync.append("related"))
    monkeypatch.setattr(github_sync, "_kick_tags",
                        lambda: tags.update(lib, lambda d: d["docs"].__setitem__("剪藏/20261115_a.md", ["测试"])))
    monkeypatch.setattr(github_sync, "_kick_related", lambda: related_store.refresh(lib))
    github_sync.subscribe_vault_events()
    vault_events.start(thread=False)
    with vault_events.record() as rec:
        vault_events.notify("clip_save", "new")
        assert vault_events.flush() == 1
        assert vault_events.flush() == 0, "订阅方写的东西又发了通知"
    assert rec == [("clip_save", "new")]
    assert tags.load(lib)["docs"] == {"剪藏/20261115_a.md": ["测试"]}
    assert os.path.isfile(related_store.path(lib)) and sync == [1]


def test_订阅方的模块不发通知():
    """补标签任务（tags.start_fill / tag_untagged / update）、推荐重算（related_store）、同步（github_sync 推送）
    不调 vault_events.notify：它们是订阅方，自己发会转圈。tags 里只有人改标签的 _user_update 能发。"""
    for rel, allowed in (("core/related_store.py", 0), ("core/github_sync.py", 1), ("core/tags.py", 1)):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr in ("notify", "notify_kinds")]
        assert len(calls) == allowed, (rel, [c.lineno for c in calls])
    src = (ROOT / "core/tags.py").read_text(encoding="utf-8")
    fn = src[src.index("def _user_update"):src.index("def _kick_related")]
    assert "vault_events.notify(" in fn
