"""转写批次的入口（阶段 E3）：旧路由 /summit/api/transcribe_queue/* 的行为钉住，入口抽成
core/services/transcribe_run 以后原样不变；/api/v1/tasks 的 transcribe 类型走同一个服务函数。

不识别、不调模型、不起后台线程：scan、模型配置、批次本身都换成假的；名额的 start 只记下要跑的函数，测试里手动跑。
"""

import os
import sys
import uuid
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import spark  # noqa: E402  导入时各模块把自己登记上
from core import jobs  # noqa: E402

summit_server = spark.summit_server
HOST = {"Host": "127.0.0.1:8760"}


@pytest.fixture
def env(monkeypatch):
    from types import SimpleNamespace
    slots = jobs.JobSlots(2)
    started = []
    monkeypatch.setattr(slots, "start", lambda target, *args: started.append(target))
    monkeypatch.setattr(summit_server, "HEAVY_JOBS", slots)
    monkeypatch.setattr(summit_server.transcribe_batch, "scan", lambda roots: [{"rows": [1, 2]}, {"rows": [3]}])
    monkeypatch.setattr(summit_server.llm_config, "resolve", lambda *a, **k: {"backend": "api"})
    calls = []

    def fake_run(items, **kw):
        calls.append((items, kw))
        kw["progress_cb"]({"log": "一行", "stage": "overview", "current": 1, "total": 3})
        return {"ok": 3}
    monkeypatch.setattr(summit_server.transcribe_batch, "run", fake_run)
    notified = []
    monkeypatch.setattr(summit_server.vault_events, "notify", lambda source, *a, **k: notified.append(source))
    with mock.patch.dict(summit_server.TRANSCRIBE_JOBS, {}, clear=True), \
            mock.patch.dict(summit_server.ACTIVE_OUTPUT_DIRS, {}, clear=True):
        yield SimpleNamespace(slots=slots, started=started, calls=calls, notified=notified)


def _client():
    return summit_server.app.test_client()


def test_旧路由_开始_没有等转写的条目回400(env, monkeypatch):
    monkeypatch.setattr(summit_server.transcribe_batch, "scan", lambda roots: [])
    r = _client().post("/api/transcribe_queue/start")
    assert r.status_code == 400 and r.get_json() == {"error": "没有等转写的条目"}
    assert summit_server.TRANSCRIBE_JOBS == {} and env.slots.running == 0


def test_旧路由_开始_模型配置不对回400(env, monkeypatch):
    def bad(*a, **k):
        raise summit_server.llm_config.ConfigError("没填 API Key")
    monkeypatch.setattr(summit_server.llm_config, "resolve", bad)
    r = _client().post("/api/transcribe_queue/start")
    assert r.status_code == 400 and r.get_json() == {"error": "没填 API Key"}
    assert summit_server.TRANSCRIBE_JOBS == {} and env.slots.running == 0


def test_旧路由_开始_成功_记录_进度_收尾_再开回409_名额满回429(env):
    c = _client()
    r = c.post("/api/transcribe_queue/start")
    assert r.status_code == 200 and set(r.get_json()) == {"job_id"}
    job_id = r.get_json()["job_id"]
    assert len(job_id) == 12 and env.slots.running == 1 and len(env.started) == 1
    rec = summit_server.TRANSCRIBE_JOBS[job_id]
    assert {k: rec[k] for k in ("log", "stage", "current", "total", "done", "error", "result", "stop_requested")} == {
        "log": [], "stage": "queued", "current": 0, "total": 3, "done": False, "error": None, "result": None,
        "stop_requested": False}
    r = c.post("/api/transcribe_queue/start")
    assert r.status_code == 409 and r.get_json() == {"error": "转写批次已经在跑了", "job_id": job_id}

    env.started[0]()   # 手动跑后台函数
    items, kw = env.calls[0]
    assert items == [{"rows": [1, 2]}, {"rows": [3]}]
    assert set(kw) == {"llm", "max_chars", "overall_model", "stop_flag", "progress_cb", "reserve", "pause_flag"}
    assert kw["llm"] == {"backend": "api"} and kw["stop_flag"]() is False
    st = c.get(f"/api/transcribe_queue/status/{job_id}")
    assert st.status_code == 200
    assert st.get_json() == {"log": ["一行"], "stage": "overview", "current": 1, "total": 3, "done": True,
                             "error": None, "result": {"ok": 3}, "stop_requested": False, "paused": False}
    assert env.notified == ["summit_transcribe"]

    assert env.slots.try_acquire() and env.slots.try_acquire() is False   # 名额满（start 是假的，不还名额）
    r = c.post("/api/transcribe_queue/start")
    assert r.status_code == 429 and r.get_json() == {"error": "已经有 2 个任务在跑，等其中一个结束再开始"}


def test_旧路由_后台出意外_记进错误和日志(env, monkeypatch):
    def boom(items, **kw):
        raise ValueError("坏了")
    monkeypatch.setattr(summit_server.transcribe_batch, "run", boom)
    c = _client()
    job_id = c.post("/api/transcribe_queue/start").get_json()["job_id"]
    env.started[0]()
    st = c.get(f"/api/transcribe_queue/status/{job_id}").get_json()
    assert st["error"] == "意外错误：坏了" and st["log"] == ["❌ 意外错误：坏了"] and st["done"] is True


def test_旧路由_停止_状态_不存在的和空记录回404(env):
    c = _client()
    summit_server.TRANSCRIBE_JOBS["t1"] = {"log": [], "stage": "x", "current": 0, "total": 1, "done": True,
                                           "error": None, "result": None, "stop_requested": False}
    r = c.post("/api/transcribe_queue/stop/t1")
    assert r.status_code == 200 and r.get_json() == {"ok": True}
    assert summit_server.TRANSCRIBE_JOBS["t1"]["stop_requested"] is True, "已结束的也能停（同改前）"
    summit_server.TRANSCRIBE_JOBS["empty"] = {}
    for jid in ("没有", "empty"):
        r = c.post(f"/api/transcribe_queue/stop/{jid}")
        assert r.status_code == 404 and r.get_json() == {"error": "任务不存在"}
        r = c.get(f"/api/transcribe_queue/status/{jid}")
        assert r.status_code == 404 and r.get_json() == {"error": "任务不存在（服务可能重启过）"}
    assert summit_server.TRANSCRIBE_JOBS["empty"] == {}


def test_旧路由_线程起不来_回500_记录删掉(env, monkeypatch):
    def boom(target, *args):
        env.slots.release()
        raise RuntimeError("线程起不来")
    monkeypatch.setattr(env.slots, "start", boom)
    r = _client().post("/api/transcribe_queue/start")
    assert r.status_code == 500 and r.get_json() == {"error": "无法启动后台任务：线程起不来"}
    assert summit_server.TRANSCRIBE_JOBS == {} and env.slots.running == 0


# ---------------------------------------------------------------- 暂停、续跑（Mac 原生转写队列要真正的暂停）

def test_转写批次_暂停在条目之间_让出闸门_续跑接着做_停止能打断暂停(monkeypatch):
    """transcribe_batch.run 的 pause_flag：暂停时在下一条开始前停下等，等的时候让出 Ollama 闸门；续跑后接着做；停止能打断等待。"""
    import contextlib
    import threading
    import time as _time
    from apps.summit2md import transcribe_batch as tb

    monkeypatch.setattr(tb, "PAUSE_POLL_SECONDS", 0.01)
    monkeypatch.setattr(tb.local_asr, "unavailable_reason", lambda cfg=None: "")
    monkeypatch.setattr(tb.llm_gate, "hold_for", lambda *a, **k: contextlib.nullcontext())
    released = []

    @contextlib.contextmanager
    def fake_released(**kw):
        released.append(1)
        yield
    monkeypatch.setattr(tb.llm_gate, "released", fake_released)

    done_items = []
    state = {"paused": False, "stop": False}

    def fake_track(item, **kw):
        # 每个文件夹算一条：做完第一条后用户点了暂停
        done_items.append(item["folder"])
        if len(done_items) == 1:
            state["paused"] = True
        return {"ok": 1, "waiting": 0, "failed": 0, "no_content": 0, "stopped": False}
    monkeypatch.setattr(tb, "_run_track_folder", fake_track)

    items = [{"folder": f"/x/信息/甲{i}", "kind": "track", "rows": {f"e{i}": {}}} for i in range(3)]
    logs = []
    out = {}
    t = threading.Thread(target=lambda: out.update(tb.run(
        items, llm={"backend": "ollama"}, stop_flag=lambda: state["stop"],
        pause_flag=lambda: state["paused"], progress_cb=lambda kw: logs.append(kw))))
    t.start()
    for _ in range(200):
        if any(kw.get("stage") == "paused" for kw in logs) and released:
            break
        _time.sleep(0.01)
    assert done_items == ["/x/信息/甲0"]            # 停在第二条前面
    assert released == [1]                           # 等的时候让出了 Ollama 闸门
    state["paused"] = False                          # 续跑
    t.join(timeout=5)
    assert done_items == ["/x/信息/甲0", "/x/信息/甲1", "/x/信息/甲2"] and out["ok"] == 3 and out["stopped"] is False
    assert any(kw.get("log") == "▶️ 已继续" for kw in logs)

    # 暂停中点停止：等待马上结束，后面的不做
    done_items.clear(); logs.clear(); state.update(paused=False, stop=False)
    def fake_track2(item, **kw):
        done_items.append(item["folder"])
        state["paused"] = True
        return {"ok": 1, "waiting": 0, "failed": 0, "no_content": 0, "stopped": False}
    monkeypatch.setattr(tb, "_run_track_folder", fake_track2)
    out.clear()
    t = threading.Thread(target=lambda: out.update(tb.run(
        items, llm={"backend": "ollama"}, stop_flag=lambda: state["stop"],
        pause_flag=lambda: state["paused"], progress_cb=lambda kw: logs.append(kw))))
    t.start()
    for _ in range(200):
        if any(kw.get("stage") == "paused" for kw in logs):
            break
        _time.sleep(0.01)
    state["stop"] = True
    t.join(timeout=5)
    assert not t.is_alive() and done_items == ["/x/信息/甲0"] and out["stopped"] is True


def test_转写批次_暂停续跑停止的规则(monkeypatch):
    from core import jobs
    from core.errors import ServiceError
    from core.services import job_control

    rec = {"done": False, "stop_requested": False, "paused": False}
    table = {"j1": rec}
    lock = threading_lock()
    monkeypatch.setattr(jobs, "REGISTRY", jobs.JobRegistry())
    jobs.REGISTRY.register("transcribe", table=lambda: table, lock=lock)
    assert job_control.pause("transcribe", "j1") == {"ok": True} and rec["paused"] is True
    assert job_control.resume("transcribe", "j1") == {"ok": True} and rec["paused"] is False
    job_control.pause("transcribe", "j1")
    assert job_control.cancel("transcribe", "j1") == {"ok": True}
    assert rec["stop_requested"] is True and rec["paused"] is False   # 停止放开暂停
    import pytest as _pytest
    with _pytest.raises(ServiceError):
        job_control.pause("transcribe", "j1")                         # 正在停止的不能暂停
    rec.update(done=True, stop_requested=False)
    with _pytest.raises(ServiceError):
        job_control.pause("transcribe", "j1")                         # 已结束的不能暂停
    assert job_control.resume("transcribe", "j1") == {"ok": True}     # 续跑总回 ok


def threading_lock():
    import threading
    return threading.Lock()



def test_转写批次_信息订阅逐条暂停_会议节目把pause_flag交给流水线(monkeypatch, tmp_path):
    """_run_track_folder 每条开始前看暂停；_run_pipeline_folder 把 pause_flag 交给 pipeline.process_job。"""
    import contextlib
    from apps.summit2md import transcribe_batch as tb

    monkeypatch.setattr(tb, "PAUSE_POLL_SECONDS", 0.001)
    monkeypatch.setattr(tb.llm_gate, "released", lambda **kw: contextlib.nullcontext())
    rows = {"e1": {"ok": False, tb.core_manifest.WAIT_KEY: {}, "entry": {"title": "一"}},
            "e2": {"ok": False, tb.core_manifest.WAIT_KEY: {}, "entry": {"title": "二"}}}
    monkeypatch.setattr(tb.core_manifest, "load", lambda folder: {"entries": rows})
    monkeypatch.setattr(tb, "_track_sub", lambda folder: {"name": "甲", "kind": "track"})
    state = {"paused": False}
    order = []

    def fake_process_item(sub, entry, **kw):
        order.append(("item", entry["id"]))
        state["paused"] = True          # 做完第一条后点了暂停
        return {"ok": True}
    monkeypatch.setattr(tb.tracking, "process_item", fake_process_item)

    def pause_flag():
        if state["paused"]:
            order.append(("paused",))
            state["paused"] = False     # 等了一轮就续跑
            return True
        return False

    got = tb._run_track_folder({"folder": "/x/信息/甲", "rows": rows}, llm={}, max_chars=1000,
                               stop_flag=lambda: False, report=lambda kw: None, pause_flag=pause_flag)
    assert got["ok"] == 2
    assert order[:3] == [("item", "e1"), ("paused",), ("item", "e2")]   # 第二条开始前停过

    seen = {}
    monkeypatch.setattr(tb.pipeline, "process_job", lambda **kw: seen.update(kw) or {"rows": []})
    monkeypatch.setattr(tb.pipeline, "_read_summit_title_from_readme", lambda folder: "T")
    monkeypatch.setattr(tb.core_manifest, "load", lambda folder: {"entries": rows})
    flag = lambda: False   # noqa: E731
    tb._run_pipeline_folder({"folder": str(tmp_path / "播客" / "乙"), "kind": "series", "rows": rows},
                            llm={"backend": "api"}, max_chars=1000, overall_model="", stop_flag=lambda: False,
                            report=lambda kw: None, pause_flag=flag)
    assert seen["pause_flag"] is flag
