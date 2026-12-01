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
    assert set(kw) == {"llm", "max_chars", "overall_model", "stop_flag", "progress_cb", "reserve"}
    assert kw["llm"] == {"backend": "api"} and kw["stop_flag"]() is False
    st = c.get(f"/api/transcribe_queue/status/{job_id}")
    assert st.status_code == 200
    assert st.get_json() == {"log": ["一行"], "stage": "overview", "current": 1, "total": 3, "done": True,
                             "error": None, "result": {"ok": 3}, "stop_requested": False}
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
