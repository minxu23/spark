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
    from apps.summit2md import server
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

@pytest.mark.parametrize("kind", vault_events.KINDS)
def test_github_sync订阅方_每批做一次原来after_task的三件事(monkeypatch, kind):
    from core import github_sync
    done = []
    monkeypatch.setattr(github_sync, "schedule_sync", lambda: done.append("sync"))
    monkeypatch.setattr(github_sync, "_kick_tags", lambda: done.append("tags"))
    monkeypatch.setattr(github_sync, "_kick_related", lambda: done.append("related"))
    github_sync.subscribe_vault_events()
    assert {"github_sync", "tags", "related"} <= set(vault_events.subscribers())
    vault_events.start(thread=False)
    for _ in range(3):
        vault_events.notify("clip_save", kind)
    vault_events.flush()
    assert sorted(done) == ["related", "sync", "tags"]


def test_after_task薄壳_转调notify_legacy():
    from core import github_sync
    with vault_events.record() as rec:
        github_sync.after_task()
    assert rec == [("legacy", "new")]


# ---------------------------------------------------------------- 每个来源：真实入口恰好通知 1 次

@pytest.fixture
def summit_env(tmp_path, monkeypatch):
    """summit2md 的任务表清空、名额换成就地跑（同 tests/test_job_registry.py 的 summit_env + _run_inline）。"""
    from apps.summit2md import server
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
    from apps.notes2insight import server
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
    from apps.summit2md import server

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
    from apps.summit2md import server
    job_id = server._start_simple_job(lambda stop_flag: "ok")
    assert _wait(lambda: server.SIMPLE_JOBS[job_id]["done"])


def _run_summit_track(env, lib, mp):
    from apps.summit2md import server, subscriptions_store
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
    from apps.summit2md import server
    mp.setattr(server.transcribe_batch, "scan", lambda roots: [{"rows": [1, 2]}])
    mp.setattr(server.llm_config, "resolve", lambda *a, **k: {"backend": "api"})
    mp.setattr(server.transcribe_batch, "run", lambda items, **kw: {"done": 2})
    body, status = server._start_transcribe_batch()
    assert status == 200 and server.TRANSCRIBE_JOBS[body["job_id"]]["done"] is True


def _run_notes_import(env, lib, mp):
    from apps.notes2insight import link_import, server, uploads
    mp.setattr(uploads, "UPLOADS_ROOT", os.path.join(lib, "_uploads"))
    mp.setattr(link_import, "import_urls", lambda dest, urls, progress, stop_flag=None, youtube_root=None: ([], []))
    r = server.app.test_client().post("/api/import_links", json={"text": "https://example.com/a"})
    assert r.status_code == 200, r.get_json()
    assert server.JOBS[r.get_json()["job_id"]]["done"] is True


def _run_notes_report(env, lib, mp):
    from apps.notes2insight import pipeline, server
    mp.setattr(pipeline, "run", lambda cfg, progress: {"ok": 1})
    job_id = server._new_job("report", 1, "x")
    server._run_job(job_id, pipeline.RunConfig(vault_root=lib, notes=[], backend="api", output_dir=lib))
    assert server.JOBS[job_id]["ok"] is True


def _run_notes_deck(env, lib, mp):
    from apps.notes2insight import server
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


def _run_remote_save(env, lib, mp):
    from core import remote_tasks as rt
    mp.setattr(rt, "save_file", lambda t: "存好了")
    assert _runner()._save({"type": "save"}) == "存好了"


def _run_remote_delete(env, lib, mp):
    from core import remote_tasks as rt
    mp.setattr(rt, "delete_file", lambda t: "删好了")
    assert _runner()._delete({"type": "delete"}) == "删好了"


def _run_remote_track_item(env, lib, mp):
    from core import remote_tasks as rt
    mp.setattr(rt, "save_track_item", lambda t: "信息存好了")
    mp.setattr(rt, "save_episode_item", lambda t: "节目存好了")
    assert _runner()._track_item({"type": "track_item"}) == "信息存好了"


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
    "paper_save": _run_paper_save,
    "track_translate": _run_track_translate,
    "cleanup": _run_cleanup,
    "remote_save": _run_remote_save,
    "remote_delete": _run_remote_delete,
    "remote_track_item": _run_remote_track_item,
    "legacy": _run_legacy,
}


PREPARE = {"clip_refetch": _prepare_stub, "clip_fill": _prepare_clip}   # 驱动前先在记录之外做的准备


def test_每个来源都有驱动用例():
    assert set(DRIVERS) == set(vault_events.SOURCES)


@pytest.mark.parametrize("source", sorted(vault_events.SOURCES))
def test_每个来源_真实入口恰好通知1次(source, summit_env, notes_env, lib, monkeypatch):
    prep = PREPARE[source](lib, monkeypatch) if source in PREPARE else None
    with vault_events.record() as rec:
        DRIVERS[source](prep, lib, monkeypatch)
        _wait(lambda: rec)           # 有的入口在后台线程的 finally 里发
        time.sleep(0.05)             # 再等一下：不该有第二次
    assert rec == [(source, "new")]


def test_episode_item也是remote_track_item(monkeypatch):
    from core import remote_tasks as rt
    monkeypatch.setattr(rt, "save_episode_item", lambda t: "节目存好了")
    with vault_events.record() as rec:
        assert _runner()._track_item({"type": "episode_item"}) == "节目存好了"
    assert rec == [("remote_track_item", "new")]


def test_主题检索不通知(notes_env, lib, monkeypatch):
    from apps.notes2insight import server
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
    assert {"spark.py", "core/clip_capture.py", "apps/summit2md/server.py"} <= rels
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
    for obj, name in [(spark, "run_simple"), (spark.model_catalog, "start_background_refresh"),
                      (spark.remote_tasks, "start"), (spark.cable_sync, "configure"),
                      (spark.cable_sync, "start_auto"), (spark.cleanup, "start_auto"),
                      (spark.review, "configure"), (spark.search_index, "start_background_refresh"),
                      (spark.related_store, "refresh_async"), (atexit, "register"), (signal, "signal")]:
        monkeypatch.setattr(obj, name, lambda *a, **k: None)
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


@pytest.mark.parametrize("rel", ["apps/reader/server.py", "apps/summit2md/server.py",
                                 "apps/notes2insight/server.py"])
def test_各app单独启动时也登记订阅方(rel):
    calls = _main_calls(ROOT / rel)
    assert "github_sync.subscribe_vault_events" in calls and "vault_events.start" in calls, calls
