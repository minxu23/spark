"""任务注册表和任务句柄（core/jobs.REGISTRY，C3 第 1 小批）。

- 没登记的任务类型不能启动；
- 接进来的三类（剪藏任务位 clips、补标签 tags、清理工具 cleanup）由注册表数，/api/activity 一个不少、一个不多；
- /api/activity 返回的字段和值不变（包括 B9 加的 spark_home）；
- 第 3 小批：summit2md 的 4 张表（summit、summit_simple、track、transcribe）也由注册表数，spark._unregistered_jobs 删掉。"""

import contextlib
import os
import sys
import threading
import time
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import spark  # noqa: E402  导入时各模块把自己登记上
from core import cleanup, clip_capture, jobs, paths as core_paths, remote_tasks, tags as core_tags  # noqa: E402


def _client():
    from werkzeug.test import Client
    return Client(spark.application)


@pytest.fixture
def empty_tables(monkeypatch):
    """所有任务表清空、同步都不在跑：活动接口从 0 数起。"""
    monkeypatch.setattr(clip_capture, "_JOBS", {})
    monkeypatch.setattr(core_tags, "_JOBS", {})
    monkeypatch.setattr(spark.cable_sync, "status", lambda: {"running": False, "tasks_running": False})
    monkeypatch.setattr(spark.github_sync, "status", lambda: {"running": False})
    with contextlib.ExitStack() as stack:
        for table in (spark.summit_server.JOBS, spark.summit_server.TRACK_JOBS, spark.summit_server.SIMPLE_JOBS,
                      spark.summit_server.TRANSCRIBE_JOBS, spark.notes_server.JOBS, spark.review_server.JOBS):
            stack.enter_context(mock.patch.dict(table, {}, clear=True))
        yield


# ---------------------------------------------------------------- 登记

def test_没登记的类型不能启动_表不动():
    reg = jobs.JobRegistry()
    table, lock = {}, threading.Lock()
    with pytest.raises(jobs.UnknownJobKind):
        reg.start("新任务", "j1", {"done": False})
    with pytest.raises(jobs.UnknownJobKind):
        reg.handle("新任务", "j1")
    reg.register("别的", table=lambda: table, lock=lock)
    with pytest.raises(jobs.UnknownJobKind):
        reg.start("新任务", "j1", {"done": False})
    assert table == {} and reg.active_count() == 0


def test_只登记计数的类型不能通过注册表启动():
    reg = jobs.JobRegistry()
    reg.register("清理", active=lambda: 1)
    with pytest.raises(jobs.UnknownJobKind):
        reg.start("清理", "j1", {"done": False})
    assert reg.active_count() == 1


def test_登记参数不对就报错():
    reg = jobs.JobRegistry()
    with pytest.raises(ValueError):
        reg.register("x")
    with pytest.raises(ValueError):
        reg.register("x", table=lambda: {})   # 有表没锁
    with pytest.raises(ValueError):
        reg.register("x", table=lambda: {}, lock=threading.Lock(), active=lambda: 0)


def test_接进来的三类都登记了():
    assert {"clips", "tags", "cleanup"} <= set(jobs.REGISTRY.kinds())


# ---------------------------------------------------------------- 句柄

def _reg_with_table():
    reg, table, lock = jobs.JobRegistry(), {}, threading.Lock()
    reg.register("k", table=lambda: table, lock=lock)
    return reg, table


def test_admit_拒绝时不放进记录():
    reg, table = _reg_with_table()

    def admit(t):
        raise RuntimeError("忙")
    with pytest.raises(RuntimeError):
        reg.start("k", "j1", {"done": False}, admit=admit)
    assert table == {}


def test_句柄改记录_结束时记下_finished_at():
    reg, table = _reg_with_table()
    h = reg.start("k", "j1", {"id": "j1", "done": False, "phase": "开始"})
    assert table["j1"] is not None and reg.active_count() == 1
    h.update(phase="1/2")
    assert h.snapshot() == {"id": "j1", "done": False, "phase": "1/2"}
    h.update(done=True)
    assert "finished_at" in table["j1"] and reg.active_count() == 0
    h.update(done=True, finished_at=5)
    assert table["j1"]["finished_at"] == 5


def test_句柄的暂停续跑取消():
    reg, table = _reg_with_table()
    h = reg.start("k", "j1", {"done": False})
    assert table["j1"] == {"done": False}, "没调 pause/cancel 时记录里不多出键"
    assert not h.should_stop() and not h.is_paused()
    assert h.pause() and h.is_paused()
    assert h.resume() and not h.is_paused()
    assert h.pause()
    assert h.cancel() and h.should_stop() and not h.is_paused(), "取消要放开暂停"
    assert not h.pause(), "已请求停止的不能再暂停"
    h.update(done=True)
    assert not h.cancel() and not h.resume()


def test_记录不在表里时句柄不出错_update_照旧抛_KeyError():
    reg, _table = _reg_with_table()
    h = reg.handle("k", "没有")
    assert h.snapshot() is None and not h.should_stop() and not h.cancel() and not h.pause() and not h.resume()
    with pytest.raises(KeyError):
        h.update(phase="x")


def test_查和放在同一把锁里_并发只放进一个():
    reg, table = _reg_with_table()
    started, errors = [], []
    barrier = threading.Barrier(16)

    def admit(t):
        if any(not j["done"] for j in t.values()):
            raise RuntimeError("忙")

    def worker(i):
        barrier.wait()
        try:
            reg.start("k", f"j{i}", {"done": False}, admit=admit)
            started.append(i)
        except RuntimeError:
            errors.append(i)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(started) == 1 and len(errors) == 15 and len(table) == 1


# ---------------------------------------------------------------- 接进来的三类：模块行为

def test_剪藏任务位走注册表_一次只做一篇(monkeypatch):
    monkeypatch.setattr(clip_capture, "_JOBS", {})
    job_id = clip_capture._new_job("准备中", kind="track", done_count=0, total=2)
    with pytest.raises(remote_tasks.TaskError):
        clip_capture._new_job("正在下载图片")
    assert jobs.REGISTRY.active_count(exclude=("tags", "cleanup")) == 1
    clip_capture._update(job_id, done=True, phase="翻译好了")
    st = clip_capture.status(job_id)
    assert st["done"] and "finished_at" in st and "stop_requested" not in st
    assert set(st) == {"id", "done", "phase", "path", "title", "error", "warning", "created_at", "kind",
                       "done_count", "total", "finished_at"}
    assert clip_capture.status("没有") is None


def test_补标签走注册表_一次只跑一个(monkeypatch, tmp_path):
    monkeypatch.setattr(core_tags, "_JOBS", {})
    gate, entered = threading.Event(), threading.Event()

    def fake_tag(limit, dry_run, ask, root="", preview_path="", progress=None):
        progress(1, 2)
        entered.set()
        gate.wait(5)
        return {"tagged": 0}

    monkeypatch.setattr(core_tags, "tag_untagged", fake_tag)
    job_id = core_tags.start_fill(dry_run=True, root=str(tmp_path), ask=lambda *a, **k: "")
    assert entered.wait(5)
    assert core_tags.status(job_id)["phase"] == "1/2" and core_tags.active_count() == 1
    with pytest.raises(core_tags.TagsError):
        core_tags.start_fill(dry_run=True, root=str(tmp_path), ask=lambda *a, **k: "")
    gate.set()
    for _ in range(100):
        st = core_tags.status(job_id)
        if st["done"]:
            break
        threading.Event().wait(0.02)
    assert st["done"] and st["phase"] == "做完了" and st["result"] == {"tagged": 0} and "finished_at" in st
    assert set(st) == {"id", "done", "kind", "dry_run", "phase", "done_count", "total", "error", "result",
                       "preview", "created_at", "finished_at"}


# ---------------------------------------------------------------- /api/activity

def test_活动接口_字段和值不变(empty_tables):
    data = _client().get("/api/activity").get_json()
    assert data == {"jobs": 0, "syncing": False, "syncs": [], "phone": {}, "phone_tasks": False,
                    "spark_home": core_paths.spark_home()}


def test_活动接口_同步和手机的字段不变(empty_tables, monkeypatch):
    monkeypatch.setattr(spark.github_sync, "status", lambda: {"running": True, "phase": "推第 1 批"})
    monkeypatch.setattr(spark.cable_sync, "status", lambda: {
        "running": True, "quick": False, "phase": "打包", "tasks_running": True,
        "checked": {"finished_at": 123.0, "device": "iPhone", "device_id": "d1", "ok": True, "error": "",
                    "saved": 2, "tasks_received": 1}})
    data = _client().get("/api/activity").get_json()
    assert data == {"jobs": 0, "syncing": True, "syncs": ["推第 1 批", "跟手机同步：打包"],
                    "phone": {"device": "iPhone", "device_id": "d1", "at": 123.0, "ok": True, "error": "",
                              "saved": 2, "tasks": 1, "checking": True},
                    "phone_tasks": True, "spark_home": core_paths.spark_home()}


def test_活动接口_每类任务一个不少一个不多(empty_tables, monkeypatch):
    def jobs_now():
        return _client().get("/api/activity").get_json()["jobs"]

    assert jobs_now() == 0
    clip_capture._JOBS["c"] = {"done": False}
    clip_capture._JOBS["c2"] = {"done": True}
    assert jobs_now() == 1
    core_tags._JOBS["t"] = {"done": False}
    assert jobs_now() == 2
    spark.summit_server.TRACK_JOBS["s"] = {"done": False}
    spark.review_server.JOBS["r"] = {"done": False}
    assert jobs_now() == 4
    # 清理工具在跑：算进活动接口，但不算进清理工具自己看的 _other_jobs
    assert cleanup._RUN_LOCK.acquire(blocking=False)
    try:
        assert jobs_now() == 5
        assert spark._other_jobs() == 4
        assert spark.reader_server.busy_jobs() == 5
    finally:
        cleanup._RUN_LOCK.release()
    assert jobs_now() == 4


# ---------------------------------------------------------------- C3 第 2 小批：出报告（notes）、复盘（review）

notes_server = spark.notes_server
review_server = spark.review_server


def test_出报告和复盘都登记了():
    assert {"notes", "review"} <= set(jobs.REGISTRY.kinds())


def test_活动接口_出报告和复盘每加一个就加一(empty_tables):
    def jobs_now():
        return _client().get("/api/activity").get_json()["jobs"]

    assert jobs_now() == 0
    for i, kind in enumerate(("report", "search", "import_links", "deck")):
        notes_server.JOBS[f"n{i}"] = {"done": False, "kind": kind}
        assert jobs_now() == i + 1
    notes_server.JOBS["n-done"] = {"done": True, "kind": "report"}
    assert jobs_now() == 4
    for i, kind in enumerate(("tag", "discuss", "paper_ask")):
        review_server.JOBS[f"r{i}"] = {"done": False, "kind": kind}
        assert jobs_now() == 5 + i
        assert clip_capture.review_jobs() == i + 1   # 对话类也算进复盘那边在跑的
    review_server.JOBS["r-done"] = {"done": True, "kind": "tag"}
    assert jobs_now() == 7 and clip_capture.review_jobs() == 3
    assert spark._other_jobs() == 7 and spark.reader_server.busy_jobs() == 7
    notes_server.JOBS["n0"]["done"] = True
    review_server.JOBS["r1"]["done"] = True
    assert jobs_now() == 5 and clip_capture.review_jobs() == 2


def test_出报告_启动走注册表_旧记录按类型各留20个(empty_tables):
    now = time.time()
    for i in range(25):
        notes_server.JOBS[f"s{i}"] = {"done": True, "kind": "search", "created_at": now - 100 + i,
                                      "finished_at": now - 100 + i}
    notes_server.JOBS["r-old-but-alone"] = {"done": True, "kind": "report", "created_at": now - 1000,
                                            "finished_at": now - 1000}
    notes_server.JOBS["r-expired"] = {"done": True, "kind": "report", "created_at": now - 25 * 3600,
                                      "finished_at": now - 25 * 3600}
    notes_server.JOBS["s-running"] = {"done": False, "kind": "search", "created_at": now - 99999}
    job_id = notes_server._new_job("search", 1, "检索任务已排队")
    kept = set(notes_server.JOBS)
    assert {f"s{i}" for i in range(5, 25)} <= kept and not {f"s{i}" for i in range(5)} & kept   # 已结束的检索留最新 20 个
    assert "r-old-but-alone" in kept and "r-expired" not in kept   # 报告不被检索挤掉；超过 24 小时的照删
    assert "s-running" in kept   # 进行中的不删
    job = notes_server.JOBS[job_id]
    assert job == {"created_at": job["created_at"], "done": False, "ok": False, "kind": "search",
                   "stage": "queued", "current": 0, "total": 1, "message": "检索任务已排队", "log": []}


def test_出报告_进度收尾停止走句柄_字段不变(empty_tables, monkeypatch):
    # 笔记库变了的通知（vault_events）：conftest 默认不分发
    job_id = notes_server._new_job("import_links", 3, "准备")
    stop = notes_server._stop_flag(job_id)
    assert stop() is False
    notes_server._progress_fn(job_id)("fetch", 1, 3, "抓第 1 条")
    job = notes_server.JOBS[job_id]
    assert (job["stage"], job["current"], job["total"], job["message"]) == ("fetch", 1, 3, "抓第 1 条")
    assert len(job["log"]) == 1 and job["log"][0].endswith("抓第 1 条")
    c = _client()
    assert c.post(f"/notes/api/stop/{job_id}").get_json() == {"ok": True}
    assert stop() is True and "paused" not in job
    notes_server._finish(job_id, source="notes_import", ok=False, stopped=True)
    assert job["done"] and job["stopped"] and "finished_at" in job and job["error"] == "" and job["result"] is None
    # 已结束的照旧能标停止（不改行为）；不存在的任务 404；记录不在表里时进度、收尾什么都不做
    assert c.post(f"/notes/api/stop/{job_id}").status_code == 200
    assert c.post("/notes/api/stop/没有").status_code == 404
    notes_server._progress_fn("没有")("x", 0, 0, "x")
    notes_server._finish("没有", source="notes_import", ok=True)
    assert "没有" not in notes_server.JOBS


class _Held:
    def __init__(self):
        self.exited = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.exited = True
        return False


def _review_start(kind="discuss", ask=None):
    with review_server.app.test_request_context():
        body, status = review_server._start_chat(kind, ask or (lambda progress: {"answer": "a"}))
        return body.get_json(), status


def _wait_review(job_id):
    for _ in range(250):
        with review_server.LOCK:
            if review_server.JOBS[job_id]["done"]:
                return dict(review_server.JOBS[job_id])
        threading.Event().wait(0.02)
    raise AssertionError("复盘任务没结束")


def test_复盘_忙判断和旧记录清理同原来(empty_tables, monkeypatch):
    from core import llm_gate
    held = []
    monkeypatch.setattr(llm_gate, "try_hold_for", lambda *a: held.append(_Held()) or held[-1])
    monkeypatch.setattr(review_server, "_one_at_a_time", lambda: False)
    monkeypatch.setattr(review_server, "_model_busy_elsewhere", lambda: True)
    now = time.time()
    review_server.JOBS["old"] = {"done": True, "kind": "tag", "finished_at": now - 7 * 3600}
    review_server.JOBS["recent"] = {"done": True, "kind": "tag", "finished_at": now - 60}
    review_server.JOBS["run"] = {"done": False, "kind": "tag", "finished_at": 0}

    # 在跑的复盘不挡讨论；旧记录（超过 6 小时）清掉，近的留着
    body, status = _review_start("discuss", lambda progress: (progress("想一想"), {"answer": "a"})[1])
    assert status == 200 and "old" not in review_server.JOBS and "recent" in review_server.JOBS
    st = _wait_review(body["job_id"])
    assert st["ok"] and st["result"] == {"answer": "a"} and st["stage"] == "" and st["finished_at"] > 0
    assert set(st) == {"id", "kind", "params", "done", "ok", "stage", "error", "result", "created_at", "finished_at"}
    assert held[-1].exited

    # 讨论一次一个：有在跑的对话类就拒绝，表不动、不占闸门
    review_server.JOBS["chat"] = {"done": False, "kind": "paper_ask", "finished_at": 0}
    before, n_held = dict(review_server.JOBS), len(held)
    body, status = _review_start("discuss")
    assert status == 429 and body["error"] == "上一个问题还在回答，等它结束再问"
    assert review_server.JOBS == before and len(held) == n_held
    # 复盘一次一份
    r = _client().post("/review/api/run", json={"kind": "tag", "tag": "线"})
    assert r.status_code == 429 and r.get_json()["error"] == "已经有一份复盘在生成，等它结束再开始"
    assert review_server.JOBS == before

    # 本地模型：有在跑的就互相挡；阅读页占着模型也挡
    del review_server.JOBS["run"]
    monkeypatch.setattr(review_server, "_one_at_a_time", lambda: True)
    r = _client().post("/review/api/run", json={"kind": "tag", "tag": "线"})
    assert r.status_code == 429 and r.get_json()["error"] == "讨论还在回答，本地模型一次只跑一件事，等它结束再开始"
    del review_server.JOBS["chat"]
    body, status = _review_start("discuss")
    assert status == 429 and body["error"] == "阅读页有剪藏、论文在写摘要或翻译，本地模型一次只跑一件事，等它结束再问"

    # 闸门被占：拒绝，表不动
    monkeypatch.setattr(review_server, "_one_at_a_time", lambda: False)
    monkeypatch.setattr(llm_gate, "try_hold_for", lambda *a: None)
    before = dict(review_server.JOBS)
    body, status = _review_start("discuss")
    assert status == 429 and body["error"] == llm_gate.BUSY_MESSAGE and review_server.JOBS == before


def test_复盘_admit在锁里_两个同时启动只放过一个(empty_tables, monkeypatch):
    from core import llm_gate
    monkeypatch.setattr(llm_gate, "try_hold_for", lambda *a: _Held())
    monkeypatch.setattr(review_server, "_model_busy_elsewhere", lambda: False)
    calls = []

    def slow_check():   # 第一个请求在检查里停一下：检查和放记录不在同一把锁里的话，第二个也会通过
        calls.append(1)
        if len(calls) == 1:
            threading.Event().wait(0.3)
        return False

    monkeypatch.setattr(review_server, "_one_at_a_time", slow_check)
    out = []
    release = threading.Event()
    ts = [threading.Thread(target=lambda: out.append(_review_start("discuss", lambda p: release.wait(5) and {})[1]))
          for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(5)
    release.set()
    assert sorted(out) == [200, 429]


def test_出报告和复盘_不登记不能启动(empty_tables, monkeypatch):
    monkeypatch.setattr(jobs, "REGISTRY", jobs.JobRegistry())
    with pytest.raises(jobs.UnknownJobKind):
        notes_server._new_job("search", 1, "x")
    assert notes_server.JOBS == {}
    from core import llm_gate
    monkeypatch.setattr(llm_gate, "try_hold_for", lambda *a: _Held())
    monkeypatch.setattr(review_server, "_one_at_a_time", lambda: False)
    with pytest.raises(jobs.UnknownJobKind):
        _review_start("discuss")
    assert review_server.JOBS == {}


def test_复盘_线程起不来_记录标完成_闸门放开_异常照旧抛(empty_tables, monkeypatch):
    from core import llm_gate
    held = _Held()
    monkeypatch.setattr(llm_gate, "try_hold_for", lambda *a: held)
    monkeypatch.setattr(review_server, "_one_at_a_time", lambda: False)

    def boom(self):
        raise RuntimeError("起不来")

    monkeypatch.setattr(review_server.threading.Thread, "start", boom)
    with pytest.raises(RuntimeError, match="起不来"):
        _review_start("discuss")
    (job,) = review_server.JOBS.values()
    assert job["done"] and job["error"] == "启动后台线程失败" and job["stage"] == "" and job["finished_at"] > 0
    assert jobs.REGISTRY.count("review") == 0 and held.exited


def test_复盘_生成成功_返回的路径和链接同原来(empty_tables, monkeypatch, tmp_path):
    from core import llm_gate
    root = tmp_path / "库"
    out = root / "output"
    monkeypatch.setattr(llm_gate, "try_hold_for", lambda *a: _Held())
    monkeypatch.setattr(review_server, "_one_at_a_time", lambda: False)
    monkeypatch.setattr(review_server.core_vault, "vault_root", lambda: str(root))
    monkeypatch.setattr(review_server.core_vault, "reports_dir", lambda root_="": str(out))
    seen = {}

    def fake_run(kind, params, progress):
        seen["args"] = (kind, params)
        progress("写复盘")
        return str(out / "复盘 线.md")

    monkeypatch.setattr(review_server.review, "run", fake_run)
    r = _client().post("/review/api/run", json={"kind": "tag", "tag": "线"})
    assert r.status_code == 200
    st = _wait_review(r.get_json()["job_id"])
    assert seen["args"] == ("tag", {"tag": "线"})
    assert st["ok"] and st["error"] == "" and st["stage"] == ""
    # 改前的写法：url 按 reports_dir 算、rel 按 vault_root 算
    assert st["result"] == {"path": str(out / "复盘 线.md"), "url": "/read/r/%E5%A4%8D%E7%9B%98%20%E7%BA%BF.md",
                            "rel": "output/复盘 线.md"}


def test_复盘_任务在跑时记录被删_后台线程不抛(empty_tables, monkeypatch):
    from core import llm_gate
    monkeypatch.setattr(llm_gate, "try_hold_for", lambda *a: _Held())
    monkeypatch.setattr(review_server, "_one_at_a_time", lambda: False)
    errors, threads = [], []
    monkeypatch.setattr(threading, "excepthook", lambda args: errors.append(args.exc_value))
    real_init = threading.Thread.__init__

    def init(self, *a, **k):
        real_init(self, *a, **k)
        threads.append(self)

    monkeypatch.setattr(threading.Thread, "__init__", init)
    entered, release = threading.Event(), threading.Event()

    def ask(progress):
        entered.set()
        release.wait(5)
        progress("还在想")
        return {"answer": "a"}

    body, status = _review_start("discuss", ask)
    assert status == 200 and entered.wait(5)
    with review_server.LOCK:
        review_server.JOBS.clear()
    release.set()
    for t in threads:
        t.join(5)
    assert threads and not any(t.is_alive() for t in threads)
    assert errors == [] and review_server.JOBS == {}


# ---------------------------------------------------------------- C3 第 3 小批：summit2md 的 4 张表

summit_server = spark.summit_server
SUMMIT_TABLES = ("JOBS", "SIMPLE_JOBS", "TRACK_JOBS", "TRANSCRIBE_JOBS")


def _jobs_now():
    return _client().get("/api/activity").get_json()["jobs"]


def test_summit2md_四类都登记了_手工汇总已删除():
    assert {"summit", "summit_simple", "track", "transcribe"} <= set(jobs.REGISTRY.kinds())
    assert not hasattr(spark, "_unregistered_jobs")


@pytest.mark.parametrize("table_name", SUMMIT_TABLES)
def test_活动接口_summit2md每类加一个就加一(empty_tables, table_name):
    table = getattr(summit_server, table_name)
    assert _jobs_now() == 0
    table["a"] = {"done": False}
    assert _jobs_now() == 1
    table["b"] = {"done": True}
    assert _jobs_now() == 1
    table["c"] = {"done": False}
    assert _jobs_now() == 2
    # 清理工具看的（_other_jobs）和阅读页看的（busy_jobs）也都数到
    assert spark._other_jobs() == 2 and spark.reader_server.busy_jobs() == 2


@pytest.mark.parametrize("table_name", SUMMIT_TABLES)
def test_活动接口_表被整个换掉也数得对(empty_tables, monkeypatch, table_name):
    monkeypatch.setattr(summit_server, table_name, {"x": {"done": False}, "y": {"done": True}})
    assert _jobs_now() == 1


@pytest.fixture
def summit_env(empty_tables, monkeypatch, tmp_path):
    """名额换成 2 个、不起后台线程（start 只记下来、不还名额），占的目录从空开始。"""
    from types import SimpleNamespace
    slots = jobs.JobSlots(2)
    started = []
    monkeypatch.setattr(slots, "start", lambda target, *args: started.append((target, args)))
    monkeypatch.setattr(summit_server, "HEAVY_JOBS", slots)
    # 笔记库变了的通知（vault_events）：conftest 默认不分发
    with mock.patch.dict(summit_server.ACTIVE_OUTPUT_DIRS, {}, clear=True):
        yield SimpleNamespace(slots=slots, started=started, root=str(tmp_path))


def _spy_try_acquire(monkeypatch, slots):
    """记下每次占名额时 JOBS_LOCK 是不是正被拿着（admit 要在锁里跑）。返回 (记录, 原来的 try_acquire)。"""
    seen, real = [], slots.try_acquire

    def try_acquire():
        seen.append(summit_server.JOBS_LOCK.locked())
        return real()
    monkeypatch.setattr(slots, "try_acquire", try_acquire)
    return seen, real


def _thread_fails(monkeypatch, slots):
    def boom(target, *args):
        slots.release()   # 同 JobSlots.start：线程起不来时自己归还名额
        raise RuntimeError("线程起不来")
    monkeypatch.setattr(slots, "start", boom)


def _run_payload(root, title):
    return {"summit_title": title, "output_dir": root, "content_type": "series", "backend": "api",
            "api_key": "k", "do_summary": True,
            "entries": [{"id": "e1", "title": "e1", "url": "https://x/e1", "source_type": "rss", "duration": 0}]}


def test_会议任务_启动走注册表_目录冲突先于名额_拒绝不留痕(summit_env, monkeypatch):
    client = summit_server.app.test_client()
    seen, real = _spy_try_acquire(monkeypatch, summit_env.slots)
    r = client.post("/api/run", json=_run_payload(summit_env.root, "节目A"))
    assert r.status_code == 200 and _jobs_now() == 1 and summit_env.slots.running == 1
    assert seen == [True], "admit（查目录、占名额）要在 JOBS_LOCK 里"
    job_id = r.get_json()["job_id"]
    assert real()   # 名额占满
    dirs = dict(summit_server.ACTIVE_OUTPUT_DIRS)
    # 名额满 + 同目录冲突：报 409（更具体），不报 429
    r = client.post("/api/run", json=_run_payload(summit_env.root, "节目A"))
    assert r.status_code == 409 and r.get_json()["active_job_id"] == job_id
    # 名额满、目录不冲突：429
    r = client.post("/api/run", json=_run_payload(summit_env.root, "节目B"))
    assert r.status_code == 429 and r.get_json() == {"error": "已经有 2 个任务在跑，等其中一个结束再开始"}
    assert summit_env.slots.running == 2 and _jobs_now() == 1
    assert dict(summit_server.ACTIVE_OUTPUT_DIRS) == dirs and set(summit_server.JOBS) == {job_id}


def test_会议任务_建日志失败和线程起不来时回滚(summit_env, monkeypatch):
    client = summit_server.app.test_client()
    with mock.patch.object(summit_server.os, "makedirs", side_effect=OSError("没权限")):
        r = client.post("/api/run", json=_run_payload(summit_env.root, "节目A"))
    assert r.status_code == 400 and summit_env.slots.running == 0
    assert summit_server.JOBS == {} and summit_server.ACTIVE_OUTPUT_DIRS == {} and _jobs_now() == 0

    _thread_fails(monkeypatch, summit_env.slots)
    r = client.post("/api/run", json=_run_payload(summit_env.root, "节目A"))
    assert r.status_code == 500 and summit_env.slots.running == 0
    assert summit_server.JOBS == {} and summit_server.ACTIVE_OUTPUT_DIRS == {} and _jobs_now() == 0


def test_手机任务经服务函数入口启动的会议任务照样被数到(summit_env):
    from core.services.direct import DIRECT
    status, body = DIRECT.run_meeting(_run_payload(summit_env.root, "手机交来的"))
    assert status == 200 and body["job_id"] in summit_server.JOBS
    assert _jobs_now() == 1 and spark._other_jobs() == 1


def test_会议任务_停止暂停续跑的返回同改前(summit_env):
    client = summit_server.app.test_client()
    summit_server.JOBS["j"] = {"done": True, "paused": True, "pause_after_current": True}
    # 已结束的任务也能「停止」：回 ok，清掉 pause_after_current 和 paused（cancel 会回 False、不清预约暂停）
    r = client.post("/api/stop/j")
    assert r.status_code == 200 and r.get_json() == {"ok": True}
    assert summit_server.JOBS["j"] == {"done": True, "paused": False, "pause_after_current": False,
                                       "stop_requested": True}
    r = client.post("/api/pause/j")
    assert r.status_code == 400 and r.get_json() == {"error": "任务已结束，无法暂停"}
    assert client.post("/api/resume/j").get_json() == {"ok": True}
    for path in ("stop", "pause", "pause_after_current", "resume"):
        r = client.post(f"/api/{path}/没有")
        assert r.status_code == 404 and r.get_json() == {"error": "任务不存在"}
    summit_server.JOBS["k"] = {"done": False, "pause_after_current": True}
    assert client.post("/api/stop/k").get_json() == {"ok": True}
    assert summit_server.JOBS["k"] == {"done": False, "stop_requested": True, "pause_after_current": False,
                                       "paused": False}


def _track_sub(root, url="https://x/feed"):
    from apps.summit2md import subscriptions_store
    return subscriptions_store.add(url=url, name=url, category="测试", output_dir=root, source_type="rss")


def _track_body(root, sub):
    return {"selections": [{"sub_id": sub["id"], "entry_ids": ["e1"]}], "api_key": "k", "output_dir": root}


def test_信息跟进_启动走注册表_目录冲突先于名额_拒绝不留痕(summit_env, monkeypatch):
    from apps.summit2md import subscriptions_store
    monkeypatch.setattr(subscriptions_store, "STORE_PATH", os.path.join(summit_env.root, "subs.json"))
    sub, sub2 = _track_sub(summit_env.root), _track_sub(summit_env.root, "https://y/feed")
    client = summit_server.app.test_client()
    seen, real = _spy_try_acquire(monkeypatch, summit_env.slots)
    r = client.post("/api/track/run", json=_track_body(summit_env.root, sub))
    assert r.status_code == 200 and _jobs_now() == 1 and seen == [True]
    job_id = r.get_json()["job_id"]
    assert real()   # 名额占满
    dirs = dict(summit_server.ACTIVE_OUTPUT_DIRS)
    r = client.post("/api/track/run", json=_track_body(summit_env.root, sub))
    assert r.status_code == 409 and r.get_json()["active_track_job_id"] == job_id
    r = client.post("/api/track/run", json=_track_body(summit_env.root, sub2))
    assert r.status_code == 429 and r.get_json() == {"error": "已经有 2 个任务在跑，等其中一个结束再开始"}
    assert summit_env.slots.running == 2 and set(summit_server.TRACK_JOBS) == {job_id}
    assert dict(summit_server.ACTIVE_OUTPUT_DIRS) == dirs and _jobs_now() == 1
    # 停止标记是 stop_requested；C4 起信息跟进有 paused 字段，停止时顺带放开暂停（同会议任务）
    assert client.post(f"/api/track/stop/{job_id}").get_json() == {"ok": True}
    assert jobs.REGISTRY.handle("track", job_id).should_stop()
    assert summit_server.TRACK_JOBS[job_id]["paused"] is False


def test_信息跟进_线程起不来时回滚(summit_env, monkeypatch):
    from apps.summit2md import subscriptions_store
    monkeypatch.setattr(subscriptions_store, "STORE_PATH", os.path.join(summit_env.root, "subs.json"))
    sub = _track_sub(summit_env.root)
    _thread_fails(monkeypatch, summit_env.slots)
    r = summit_server.app.test_client().post("/api/track/run", json=_track_body(summit_env.root, sub))
    assert r.status_code == 500 and summit_env.slots.running == 0
    assert summit_server.TRACK_JOBS == {} and summit_server.ACTIVE_OUTPUT_DIRS == {} and _jobs_now() == 0


def _transcribe_env(monkeypatch):
    monkeypatch.setattr(summit_server.transcribe_batch, "scan", lambda roots: [{"rows": [1, 2]}])
    monkeypatch.setattr(summit_server.llm_config, "resolve", lambda *a, **k: {"backend": "api"})


def test_转写批次_启动走注册表_在跑时409先于名额_拒绝不留痕(summit_env, monkeypatch):
    _transcribe_env(monkeypatch)
    seen, real = _spy_try_acquire(monkeypatch, summit_env.slots)
    body, status = summit_server._start_transcribe_batch()
    assert status == 200 and len(body["job_id"]) == 12 and _jobs_now() == 1 and seen == [True]
    assert real()   # 名额占满
    assert summit_server._start_transcribe_batch() == ({"error": "转写批次已经在跑了", "job_id": body["job_id"]}, 409)
    summit_server.TRANSCRIBE_JOBS[body["job_id"]]["done"] = True
    assert summit_server._start_transcribe_batch() == ({"error": "已经有 2 个任务在跑，等其中一个结束再开始"}, 429)
    assert set(summit_server.TRANSCRIBE_JOBS) == {body["job_id"]} and summit_env.slots.running == 2


def test_转写批次_线程起不来时回滚(summit_env, monkeypatch):
    _transcribe_env(monkeypatch)
    _thread_fails(monkeypatch, summit_env.slots)
    body, status = summit_server._start_transcribe_batch()
    assert status == 500 and summit_server.TRANSCRIBE_JOBS == {} and summit_env.slots.running == 0


def _prune_fails(monkeypatch):
    """清旧记录时抛异常（比如一条旧记录的 finished_at 不是数字）。"""
    def boom(*a, **k):
        raise TypeError("旧记录坏了")
    monkeypatch.setattr(summit_server.jobs_util, "prune_finished", boom)


class _OddThreadError(Exception):
    """不是 RuntimeError 的「线程起不来」（比如 MemoryError 一类）。"""


def _thread_fails_odd(monkeypatch, slots):
    def boom(target, *args):
        slots.release()   # 同 JobSlots.start：不管哪种异常都先归还名额，再抛出去
        raise _OddThreadError("线程起不来")
    monkeypatch.setattr(slots, "start", boom)


def test_信息跟进_清旧记录出错时不占名额(summit_env, monkeypatch):
    from apps.summit2md import subscriptions_store
    monkeypatch.setattr(subscriptions_store, "STORE_PATH", os.path.join(summit_env.root, "subs.json"))
    sub = _track_sub(summit_env.root)
    _prune_fails(monkeypatch)
    with pytest.raises(TypeError):
        summit_server.subscription_run.track_run(_track_body(summit_env.root, sub))
    assert summit_env.slots.running == 0
    assert summit_server.TRACK_JOBS == {} and summit_server.ACTIVE_OUTPUT_DIRS == {}


def test_信息跟进_线程起不来时只还一次名额(summit_env, monkeypatch):
    from apps.summit2md import subscriptions_store
    monkeypatch.setattr(subscriptions_store, "STORE_PATH", os.path.join(summit_env.root, "subs.json"))
    sub = _track_sub(summit_env.root)
    assert summit_env.slots.try_acquire()   # 别的任务占着一个名额
    _thread_fails(monkeypatch, summit_env.slots)
    r = summit_server.app.test_client().post("/api/track/run", json=_track_body(summit_env.root, sub))
    assert r.status_code == 500 and summit_env.slots.running == 1
    assert summit_server.TRACK_JOBS == {} and summit_server.ACTIVE_OUTPUT_DIRS == {}


def test_信息跟进_线程起不来_别的异常也删记录放目录(summit_env, monkeypatch):
    from apps.summit2md import subscriptions_store
    monkeypatch.setattr(subscriptions_store, "STORE_PATH", os.path.join(summit_env.root, "subs.json"))
    sub = _track_sub(summit_env.root)
    _thread_fails_odd(monkeypatch, summit_env.slots)
    with pytest.raises(_OddThreadError):
        summit_server.subscription_run.track_run(_track_body(summit_env.root, sub))
    assert summit_env.slots.running == 0
    assert summit_server.TRACK_JOBS == {} and summit_server.ACTIVE_OUTPUT_DIRS == {} and _jobs_now() == 0


def test_转写批次_清旧记录出错时不占名额(summit_env, monkeypatch):
    _transcribe_env(monkeypatch)
    _prune_fails(monkeypatch)
    with pytest.raises(TypeError):
        summit_server._start_transcribe_batch()
    assert summit_env.slots.running == 0 and summit_server.TRANSCRIBE_JOBS == {}


def test_转写批次_线程起不来时只还一次名额(summit_env, monkeypatch):
    _transcribe_env(monkeypatch)
    assert summit_env.slots.try_acquire()   # 别的任务占着一个名额
    _thread_fails(monkeypatch, summit_env.slots)
    body, status = summit_server._start_transcribe_batch()
    assert status == 500 and summit_server.TRANSCRIBE_JOBS == {} and summit_env.slots.running == 1


def test_转写批次_线程起不来_别的异常也删记录(summit_env, monkeypatch):
    _transcribe_env(monkeypatch)
    _thread_fails_odd(monkeypatch, summit_env.slots)
    with pytest.raises(_OddThreadError):
        summit_server._start_transcribe_batch()
    assert summit_server.TRANSCRIBE_JOBS == {} and summit_env.slots.running == 0
    # 没留下永远没结束的记录：下一批照常能开始
    monkeypatch.setattr(summit_env.slots, "start", lambda target, *args: None)
    assert summit_server._start_transcribe_batch()[1] == 200


def _run_inline(monkeypatch, slots):
    """start 改成就地跑 target、跑完归还名额（同 JobSlots.start，只是不起线程）。"""
    def start(target, *args):
        try:
            target(*args)
        finally:
            slots.release()
    monkeypatch.setattr(slots, "start", start)


def test_会议任务_后台收尾_标结束放开目录_活动接口回到0(summit_env, monkeypatch):
    _run_inline(monkeypatch, summit_env.slots)
    seen = []

    def fake_process_job(**kw):
        seen.append(_jobs_now())   # 跑的时候算一个
        return {"output_dir": summit_env.root, "index_path": "", "rows": [], "failed_entries": [],
                "unprocessed_entries": []}
    monkeypatch.setattr(summit_server.pipeline, "process_job", fake_process_job)
    at_finish = []
    real_finish = summit_server.pending_tasks.finish

    def finish(path, job, state_path=None):
        # 正常收尾在这之前就标了结束、放了目录（兜底那一步不该是唯一收尾的地方）
        at_finish.append((job.get("done"), dict(summit_server.ACTIVE_OUTPUT_DIRS)))
        return real_finish(path, job, state_path)
    monkeypatch.setattr(summit_server.pending_tasks, "finish", finish)
    r = summit_server.app.test_client().post("/api/run", json=_run_payload(summit_env.root, "节目A"))
    assert r.status_code == 200 and seen == [1]
    assert at_finish == [(True, {})]
    job = summit_server.JOBS[r.get_json()["job_id"]]
    assert job["done"] is True and "finished_at" in job and job["error"] is None
    assert summit_server.ACTIVE_OUTPUT_DIRS == {} and _jobs_now() == 0 and summit_env.slots.running == 0


def test_转写批次_后台收尾_标结束_活动接口回到0(summit_env, monkeypatch):
    _transcribe_env(monkeypatch)
    _run_inline(monkeypatch, summit_env.slots)
    seen = []

    def fake_run(items, **kw):
        seen.append(_jobs_now())
        kw["progress_cb"]({"log": "转了 2 条", "current": 2})
        return {"done": 2}
    monkeypatch.setattr(summit_server.transcribe_batch, "run", fake_run)
    body, status = summit_server._start_transcribe_batch()
    assert status == 200 and seen == [1]
    job = summit_server.TRANSCRIBE_JOBS[body["job_id"]]
    assert job["done"] is True and "finished_at" in job and job["result"] == {"done": 2}
    assert job["log"] == ["转了 2 条"] and job["current"] == 2
    assert _jobs_now() == 0 and summit_env.slots.running == 0


def test_轻量任务_启动走注册表_停止和状态同改前(empty_tables, monkeypatch, tmp_path):
    # 笔记库变了的通知（vault_events）：conftest 默认不分发
    gate = threading.Event()

    def target(stop_flag, **kw):
        while not gate.wait(0.01):
            if stop_flag():
                raise summit_server.pipeline.Stopped()
        return {"ok": True}

    with mock.patch.dict(summit_server.ACTIVE_OUTPUT_DIRS, {}, clear=True):
        job_id = summit_server._start_simple_job(target, reserve_dir=str(tmp_path))
        assert _jobs_now() == 1
        # 目录被占着：返回 None，不登记
        assert summit_server._start_simple_job(target, reserve_dir=str(tmp_path)) is None and _jobs_now() == 1
        client = summit_server.app.test_client()
        assert client.post(f"/api/simple_job_stop/{job_id}").get_json() == {"ok": True}
        for _ in range(250):
            st = client.get(f"/api/simple_job_status/{job_id}").get_json()
            if st["done"]:
                break
            time.sleep(0.02)
        assert st == {"done": True, "error": None, "stopped": True, "result": None, "log": []}
        assert _jobs_now() == 0
        for _ in range(250):
            if not summit_server.ACTIVE_OUTPUT_DIRS:
                break
            time.sleep(0.02)
        assert summit_server.ACTIVE_OUTPUT_DIRS == {}
        assert client.get("/api/simple_job_status/没有").status_code == 404
        assert client.post("/api/simple_job_stop/没有").status_code == 404
    gate.set()
