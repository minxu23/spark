"""任务注册表和任务句柄（core/jobs.REGISTRY，C3 第 1 小批）。

- 没登记的任务类型不能启动；
- 接进来的三类（剪藏任务位 clips、补标签 tags、清理工具 cleanup）由注册表数，/api/activity 一个不少、一个不多；
- /api/activity 返回的字段和值不变（包括 B9 加的 spark_home）。"""

import contextlib
import os
import sys
import threading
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
