"""A3 修复：占着 Ollama 闸门的任务通过 local_call 在本线程里起的任务（JobSlots 等），算同一个持有者。

复现的锁死：复盘（主题来龙去脉）占着闸门，主题检索走 /notes/api/search，检索任务在 JobSlots 起的新线程里
hold_for 同一个地址——新线程没有持有者身份，就等复盘放闸门，复盘又在轮询检索任务，永远等下去。

绝不向真实 Ollama（localhost:11434）发请求；所有等待都有超时，失败时用 stop_flag 把卡住的任务放掉。
"""

from __future__ import annotations

import threading
import time

import pytest

from core import jobs as jobs_util
from core import llm_gate
from core import settings as core_settings

ADDR = "http://127.0.0.1:11434"


@pytest.fixture(autouse=True)
def _fast_gate_poll(monkeypatch):
    monkeypatch.setattr(llm_gate, "POLL_SECONDS", 0.02)


def _gate_free() -> bool:
    """从一个没有持有者的新线程试一次：拿得到就马上放掉，返回 True。"""
    out = {}

    def probe():
        held = llm_gate.try_hold(ADDR)
        out["free"] = held is not None
        if held is not None:
            with held:
                pass
    t = threading.Thread(target=probe)
    t.start()
    t.join(2)
    return out["free"]


def test_jobslots_job_started_by_holder_does_not_wait_for_holder():
    """最小复现：持有者线程里 JobSlots.start 的任务 hold_for 同一个地址，不能等持有者。"""
    slots = jobs_util.JobSlots(2)
    entered = threading.Event()
    stop = threading.Event()
    result = {}

    def job():
        with llm_gate.hold_for("ollama", ADDR, stop.is_set):
            entered.set()

    def holder():
        with llm_gate.hold_for("ollama", ADDR):
            assert slots.try_acquire()
            slots.start(job)
            # 持有者等子任务做完（像 Runner._wait 轮询检索任务）；有超时，失败时不挂死
            result["entered"] = entered.wait(3)

    t = threading.Thread(target=holder)
    t.start()
    t.join(5)
    stop.set()   # 失败路径：子任务还卡在等闸门，放掉它
    assert result.get("entered") is True, "子任务在等持有者自己占着的闸门（锁死）"
    for _ in range(100):
        if slots.running == 0:
            break
        time.sleep(0.02)
    assert slots.running == 0
    assert _gate_free()


def test_job_outliving_holder_keeps_gate_until_job_ends():
    """持有者先退出、子任务还在跑：闸门由子任务接着占着，子任务结束才放掉。"""
    slots = jobs_util.JobSlots(1)
    job_in = threading.Event()
    job_go = threading.Event()

    result = {}

    def job():
        with llm_gate.hold_for("ollama", ADDR, job_go.is_set):
            job_in.set()
            job_go.wait(5)

    def holder():
        with llm_gate.hold_for("ollama", ADDR):
            assert slots.try_acquire()
            slots.start(job)
            result["entered"] = job_in.wait(3)

    try:
        t = threading.Thread(target=holder)
        t.start()
        t.join(5)
        assert result.get("entered") is True, "子任务在等持有者自己占着的闸门（锁死）"
        assert not _gate_free(), "持有者退出后子任务还在用 Ollama，闸门不该空出来"
    finally:
        job_go.set()
    for _ in range(100):
        if slots.running == 0:
            break
        time.sleep(0.02)
    assert slots.running == 0
    assert _gate_free()


def test_jobslots_job_from_plain_request_still_waits_for_other_holder():
    """普通请求线程（没有持有者）起的任务：别的任务占着闸门时照旧等，行为不变。"""
    slots = jobs_util.JobSlots(1)
    holder_in = threading.Event()
    holder_go = threading.Event()
    ran = threading.Event()

    def holder():
        with llm_gate.hold_for("ollama", ADDR):
            holder_in.set()
            holder_go.wait(5)

    def job():
        with llm_gate.hold_for("ollama", ADDR):
            ran.set()

    t = threading.Thread(target=holder)
    t.start()
    assert holder_in.wait(2)
    try:
        assert slots.try_acquire()
        slots.start(job)
        time.sleep(0.15)
        assert not ran.is_set()
    finally:
        holder_go.set()
        t.join(2)
    assert ran.wait(2)


def test_review_topic_search_under_gate_does_not_deadlock(tmp_path, monkeypatch):
    """复盘的主题检索：复盘占着闸门，检索经 spark.local_call 起 Notes2Insight 的检索任务，要能跑完。"""
    import spark
    from apps.notes2insight import search as n_search
    from apps.notes2insight import server as n_server
    from core import remote_tasks, review

    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setenv("SPARK_VAULT", str(vault))
    core_settings.save({"ai": {"backend": "ollama", "api_bases": {"ollama": ADDR}, "models": {"ollama": "m"}}})
    monkeypatch.setattr(remote_tasks, "JOB_POLL_SECONDS", 0.02)
    monkeypatch.setattr(review, "_CALL", {"fn": spark.local_call})
    searched = threading.Event()

    def fake_find(root, topic, **kw):
        searched.set()
        return {"candidates": [{"path": "a.md", "relevance": 3}], "senses": [], "chosen": "", "meaning": ""}
    monkeypatch.setattr(n_search, "find", fake_find)

    out = {}

    def review_job():
        # 跟 apps/review/server.py 一样：请求线程 try_hold_for，工作线程 with held 跑整个复盘
        held = llm_gate.try_hold_for(*llm_gate.default_target())
        assert held is not None
        with held:
            try:
                out["candidates"] = review._search("主题", lambda text: None)
            except Exception as e:  # noqa: BLE001
                out["error"] = e

    t = threading.Thread(target=review_job, daemon=True)
    t.start()
    t.join(5)
    if t.is_alive():
        # 锁死了：停掉卡在等闸门的检索任务，让 Runner 收尾
        with n_server.JOBS_LOCK:
            for job in n_server.JOBS.values():
                job["stop_requested"] = True
        t.join(5)
        pytest.fail("复盘的主题检索在等复盘自己占着的 Ollama 闸门（锁死）")
    assert "error" not in out, out.get("error")
    assert searched.is_set()
    assert out["candidates"] == [{"path": "a.md", "relevance": 3}]
    assert _gate_free()


def test_summit_simple_job_logs_one_wait_line():
    """Summit2MD 的轻量任务要等闸门时记一行 WAIT_MESSAGE（状态接口里能看到），只记一次。"""
    from apps.summit2md import server as s_server

    holder_in = threading.Event()
    holder_go = threading.Event()

    def holder():
        with llm_gate.hold_for("ollama", ADDR):
            holder_in.set()
            holder_go.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    assert holder_in.wait(2)
    job_id = None
    try:
        job_id = s_server._start_simple_job(lambda stop_flag, config: {"ok": True},
                                            config={"backend": "ollama", "api_base": ADDR, "model": "m"})
        log = []
        for _ in range(100):
            with s_server.SIMPLE_JOBS_LOCK:
                log = list(s_server.SIMPLE_JOBS[job_id]["log"])
            if log:
                break
            time.sleep(0.02)
        time.sleep(0.1)   # 再等几轮轮询：只记一行
        with s_server.SIMPLE_JOBS_LOCK:
            log = list(s_server.SIMPLE_JOBS[job_id]["log"])
        assert log == [f"⏳ {llm_gate.WAIT_MESSAGE}"]
        status = s_server.app.test_client().get(f"/api/simple_job_status/{job_id}").get_json()
        assert status["log"] == log and status["done"] is False
    finally:
        holder_go.set()
        t.join(2)
    for _ in range(100):
        with s_server.SIMPLE_JOBS_LOCK:
            if s_server.SIMPLE_JOBS[job_id]["done"]:
                break
        time.sleep(0.02)
    with s_server.SIMPLE_JOBS_LOCK:
        assert s_server.SIMPLE_JOBS[job_id]["result"] == {"ok": True}
