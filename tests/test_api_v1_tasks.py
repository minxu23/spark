"""/api/v1/tasks（D2）：提交、列表、详情、暂停、续跑、取消。约定见 docs/api-v1.md。

验收（docs/电脑端演进方案.md 阶段 D 的 D2）：走服务函数，不重复实现；幂等键有测试。
- 提交调的服务函数跟旧路由是同一个（换成假的记下调用）；
- 暂停、续跑、取消的结果跟旧路由一样（同一份记录各走一遍，比状态码、话、改后的记录）；
- 同一个幂等键提交两次只起一个任务。
不起后台线程、不连网、不碰真的笔记库：服务函数都换成假的，任务记录直接放进表里。
"""

import contextlib
import copy
import json
import os
import sys
import uuid
from unittest import mock

import pytest
from werkzeug.test import Client

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import spark  # noqa: E402  导入时各模块把自己的任务类型、服务函数的实现登记上
from core import clip_capture, jobs, tags as core_tags  # noqa: E402
from core.api_v1 import app as api_app, credentials, device, tasks  # noqa: E402
from core.errors import ServiceError  # noqa: E402
from core.services import job_control, meeting_run, notes_run, review_run, subscription_run  # noqa: E402

HOST = {"Host": "127.0.0.1:8760"}
V = {api_app.CLIENT_VERSION_HEADER: str(api_app.MIN_CLIENT_VERSION)}

summit_server = spark.summit_server
notes_server = spark.notes_server
review_server = spark.review_server


@pytest.fixture
def tables(monkeypatch):
    """所有任务表清空。"""
    monkeypatch.setattr(clip_capture, "_JOBS", {})
    monkeypatch.setattr(core_tags, "_JOBS", {})
    with contextlib.ExitStack() as stack:
        for table in (summit_server.JOBS, summit_server.TRACK_JOBS, summit_server.SIMPLE_JOBS,
                      summit_server.TRANSCRIBE_JOBS, notes_server.JOBS, review_server.JOBS):
            stack.enter_context(mock.patch.dict(table, {}, clear=True))
        yield


@pytest.fixture
def v1():
    """一个新的本机入口应用（幂等记录从空开始）。"""
    return api_app.create_app(api_app.LOCAL).test_client()


@pytest.fixture
def old():
    """整个本机入口：旧路由在 /summit、/insight、/review 下。"""
    return Client(spark.application)


def _w(key=None):
    return {**HOST, **V, "Idempotency-Key": key or uuid.uuid4().hex}


def _err(resp):
    body = resp.get_json()
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message"}
    return body["error"]["code"], body["error"]["message"]


# ---------------------------------------------------------------- 提交：走同一个服务函数

# 提交的 kind → (要换掉的服务函数所在模块, 函数名, 旧路由, 落在注册表的类型)
SUBMITS = {
    "summit": (meeting_run, "start", "/summit/api/run", "summit"),
    "podcast_update": (subscription_run, "update_podcast", "/summit/api/subscriptions/s1/update", "summit"),
    "track": (subscription_run, "track_run", "/summit/api/track/run", "track"),
    "notes": (notes_run, "run", "/insight/api/run", "notes"),
    "notes_search": (notes_run, "search", "/insight/api/search", "notes"),
    "review": (review_run, "run", "/review/api/run", "review"),
}


# 每类任务一份不带路径的参数（都在白名单里）：两条路交给服务函数的应该完全一样
SPY_PARAMS = {
    "summit": {"entries": [{"id": "e1"}], "summit_title": "A", "summary_length": "short"},
    "podcast_update": {"entry_ids": ["e1"], "summary_length": "short"},
    "track": {"selections": [{"sub_id": "s", "entry_ids": ["e"]}], "brief": False},
    "notes": {"topic": "主题", "focus": "f"},
    "notes_search": {"topic": "主题", "date_from": "2026-01-01"},
    "review": {"kind": "topic", "topic": "主题", "days": 7},
}


def test_能提交的类型就是表里这几个():
    assert set(tasks.SUBMIT_KINDS) == set(SUBMITS)


@pytest.mark.parametrize("kind", sorted(SUBMITS))
def test_提交调的服务函数跟旧路由是同一个(kind, monkeypatch, v1, old):
    module, name, old_path, job_kind = SUBMITS[kind]
    calls = []

    def fake(*args):
        calls.append(args)
        return {"job_id": f"job-{len(calls)}"}
    monkeypatch.setattr(module, name, fake)

    params = SPY_PARAMS[kind]
    r = old.post(old_path, json=params, headers=HOST)
    assert r.status_code == 200 and r.get_json() == {"job_id": "job-1"}

    v1_params = {**params, "sub_id": "s1"} if kind == "podcast_update" else params
    r = v1.post("/tasks", json={"kind": kind, "params": v1_params}, headers=_w())
    assert r.status_code == 202, r.get_data(as_text=True)
    assert r.get_json() == {"kind": job_kind, "id": "job-2"}
    assert r.headers["Location"] == f"/tasks/{job_kind}/job-2"
    assert len(calls) == 2 and calls[0] == calls[1], "两条路进服务函数的参数一样"


def test_提交_不认识的类型和请求体不对(v1, monkeypatch):
    monkeypatch.setattr(meeting_run, "start", lambda data: pytest.fail("不该调服务函数"))
    r = v1.post("/tasks", json={"kind": "没有这类", "params": {}}, headers=_w())
    assert r.status_code == 400 and _err(r)[0] == "unknown_kind"
    r = v1.post("/tasks", json={"kind": "cleanup"}, headers=_w())
    assert r.status_code == 400 and _err(r)[0] == "unknown_kind", "登记了但不能从这里提交"
    r = v1.post("/tasks", data="不是 JSON", headers=_w())
    assert r.status_code == 400 and _err(r)[0] == "bad_request"
    r = v1.post("/tasks", json={"kind": "summit", "params": ["x"]}, headers=_w())
    assert r.status_code == 400 and _err(r)[0] == "bad_request"
    r = v1.post("/tasks", json={"kind": "podcast_update", "params": {}}, headers=_w())
    assert r.status_code == 400 and _err(r)[0] == "invalid_request"


def test_提交_不给params就是空对象(v1, monkeypatch):
    seen = []
    monkeypatch.setattr(meeting_run, "start", lambda data: seen.append(data) or {"job_id": "j"})
    assert v1.post("/tasks", json={"kind": "summit"}, headers=_w()).status_code == 202
    assert seen == [{}]


@pytest.mark.parametrize("exc, status, code, message", [
    (ServiceError("没有勾选任何内容"), 400, "invalid_request", "没有勾选任何内容"),
    (ServiceError("没有这条订阅", "not_found"), 404, "task_not_found", "没有这条订阅"),
    (ServiceError("已经有 2 个任务在跑", "busy"), 429, "busy", "已经有 2 个任务在跑"),
    (ServiceError("目录被占", "conflict"), 409, "conflict", "目录被占"),
    (TypeError("/secret/path 不对"), 400, "invalid_request", "请求参数格式不对"),
    (RuntimeError("/secret/path"), 500, "internal_error", "服务端出错"),
])
def test_提交_服务函数的错误换成统一格式_不带异常原文(v1, monkeypatch, exc, status, code, message):
    def boom(data):
        raise exc
    monkeypatch.setattr(meeting_run, "start", boom)
    r = v1.post("/tasks", json={"kind": "summit", "params": {}}, headers=_w())
    assert r.status_code == status and _err(r) == (code, message)


# ---------------------------------------------------------------- 幂等键

@pytest.fixture
def real_start(tables, monkeypatch):
    """换掉的 meeting_run.start 真往会议任务表里放一条记录：数得出起了几个任务。"""
    calls = []

    def start(data):
        calls.append(data)
        job_id = uuid.uuid4().hex
        jobs.REGISTRY.start("summit", job_id, {"done": False, "stage": "queued", "created_at": 1.0})
        return {"job_id": job_id}
    monkeypatch.setattr(meeting_run, "start", start)
    return calls


def test_幂等_同一个键提交两次只起一个任务_回一样的内容(v1, real_start):
    body = {"kind": "summit", "params": {"summit_title": "A"}}
    h = _w("same-key")
    r1 = v1.post("/tasks", json=body, headers=h)
    r2 = v1.post("/tasks", json=body, headers=h)
    assert r1.status_code == r2.status_code == 202
    assert r1.get_json() == r2.get_json()
    assert r2.headers["Location"] == r1.headers["Location"]
    assert r2.headers.get("Idempotency-Replayed") == "true"
    assert len(real_start) == 1 and len(summit_server.JOBS) == 1


def test_幂等_同一个键换了请求体回422_不起任务(v1, real_start):
    h = _w("k1")
    assert v1.post("/tasks", json={"kind": "summit", "params": {"summit_title": "A"}}, headers=h).status_code == 202
    r = v1.post("/tasks", json={"kind": "summit", "params": {"summit_title": "B"}}, headers=h)
    assert r.status_code == 422 and _err(r)[0] == "idempotency_key_reused"
    assert len(real_start) == 1 and len(summit_server.JOBS) == 1


def test_幂等_不同的键各起一个(v1, real_start):
    body = {"kind": "summit", "params": {}}
    assert v1.post("/tasks", json=body, headers=_w("a")).status_code == 202
    assert v1.post("/tasks", json=body, headers=_w("b")).status_code == 202
    assert len(summit_server.JOBS) == 2


def test_幂等_名额满了不记_同一个键稍后重试能起任务(v1, tables, monkeypatch):
    state = {"busy": True, "calls": 0}

    def start(data):
        state["calls"] += 1
        if state["busy"]:
            raise ServiceError("满了", "busy")
        return {"job_id": "j1"}
    monkeypatch.setattr(meeting_run, "start", start)
    body, h = {"kind": "summit", "params": {}}, _w("retry")
    assert v1.post("/tasks", json=body, headers=h).status_code == 429
    state["busy"] = False
    r = v1.post("/tasks", json=body, headers=h)
    assert r.status_code == 202 and "Idempotency-Replayed" not in r.headers
    assert state["calls"] == 2


def test_幂等_没带键的提交回400_不调服务函数(v1, monkeypatch):
    monkeypatch.setattr(meeting_run, "start", lambda data: pytest.fail("不该调服务函数"))
    r = v1.post("/tasks", json={"kind": "summit", "params": {}}, headers={**HOST, **V})
    assert r.status_code == 400 and _err(r)[0] == "idempotency_key_required"


# ---------------------------------------------------------------- 列表、详情

def test_列表_没结束的在前_同组新的在前_只给摘要字段(v1, tables):
    summit_server.JOBS["s-old"] = {"done": False, "stage": "running", "created_at": 1.0, "api_key": "x", "log": []}
    summit_server.JOBS["s-done"] = {"done": True, "stage": "done", "created_at": 9.0}
    summit_server.TRACK_JOBS["t-new"] = {"done": False, "stage": "queued", "created_at": 5.0, "paused": True}
    clip_capture._JOBS["c1"] = {"done": False, "phase": "fetch", "created_at": 3.0}
    review_server.JOBS["r1"] = {"done": True, "stage": "done", "created_at": 2.0}
    r = v1.get("/tasks", headers=HOST)
    assert r.status_code == 200
    got = r.get_json()["tasks"]
    assert [(t["kind"], t["id"]) for t in got] == [
        ("track", "t-new"), ("clips", "c1"), ("summit", "s-old"), ("summit", "s-done"), ("review", "r1")]
    assert all(set(t) == {"kind", "id", "stage", "done", "paused", "created_at"} for t in got)
    assert got[0]["paused"] is True and got[1]["stage"] == "fetch"


def test_注册表列表_空记录和只计数的类型不列():
    reg = jobs.JobRegistry()
    table = {"a": {"done": False, "created_at": 1}, "b": {}}
    reg.register("x", table=lambda: table, lock=__import__("threading").Lock())
    reg.register("计数", active=lambda: 3)
    assert reg.list_jobs() == [{"kind": "x", "id": "a", "stage": None, "done": False, "paused": False,
                                "created_at": 1}]


def _summit_record():
    return {"log": ["一行"], "stage": "running", "current": 1, "total": 3, "done": False, "error": None,
            "result": None, "created_at": 4.0, "log_file": None, "api_key": "不该出现"}


def test_详情_进度走状态服务函数(v1, tables, monkeypatch):
    summit_server.JOBS["s1"] = _summit_record()
    seen = []
    real = meeting_run.status
    monkeypatch.setattr(meeting_run, "status", lambda jid: seen.append(jid) or real(jid))
    r = v1.get("/tasks/summit/s1", headers=HOST)
    assert r.status_code == 200 and seen == ["s1"]
    got = r.get_json()
    full = real("s1")
    assert got["progress"] == {k: full[k] for k in tasks.PROGRESS_KEYS["summit"] if k in full}
    assert got["progress"]["log"] == ["一行"] and got["progress"]["total"] == 3
    assert {k: got[k] for k in ("kind", "id", "stage", "done", "paused", "created_at")} == {
        "kind": "summit", "id": "s1", "stage": "running", "done": False, "paused": False, "created_at": 4.0}
    assert "不该出现" not in r.get_data(as_text=True)


@pytest.mark.parametrize("kind, module, name", [
    ("track", subscription_run, "track_status"), ("notes", notes_run, "progress"), ("review", review_run, "progress")])
def test_详情_各类的进度函数(v1, tables, monkeypatch, kind, module, name):
    {"track": summit_server.TRACK_JOBS, "notes": notes_server.JOBS, "review": review_server.JOBS}[kind]["j"] = {
        "done": False, "stage": "x", "created_at": 1.0}
    monkeypatch.setattr(module, name, lambda jid: {"stage": f"{name}:{jid}"})
    r = v1.get(f"/tasks/{kind}/j", headers=HOST)
    assert r.status_code == 200 and r.get_json()["progress"] == {"stage": f"{name}:j"}


def test_详情_没有进度函数的类型只给摘要_没有的任务和类型回404(v1, tables):
    summit_server.SIMPLE_JOBS["m1"] = {"done": True, "stage": "done", "created_at": 1.0, "result": "长文"}
    r = v1.get("/tasks/summit_simple/m1", headers=HOST)
    assert r.status_code == 200 and r.get_json()["progress"] is None and "长文" not in r.get_data(as_text=True)
    for path in ("/tasks/summit/没有", "/tasks/没有这类/x", "/tasks/cleanup/x"):
        r = v1.get(path, headers=HOST)
        assert r.status_code == 404 and _err(r)[0] == "task_not_found", path


# ---------------------------------------------------------------- 暂停、续跑、取消：跟旧路由一样

OLD_CONTROL = {
    ("summit", "pause"): "/summit/api/pause/{}",
    ("summit", "resume"): "/summit/api/resume/{}",
    ("summit", "cancel"): "/summit/api/stop/{}",
    ("track", "pause"): "/summit/api/track/pause/{}",
    ("track", "resume"): "/summit/api/track/resume/{}",
    ("track", "cancel"): "/summit/api/track/stop/{}",
    ("notes", "cancel"): "/insight/api/stop/{}",
}

STATES = {
    "在跑": {"done": False},
    "暂停中": {"done": False, "paused": True, "pause_after_current": True},
    "已结束": {"done": True, "paused": True, "pause_after_current": True},
    "正在停止": {"done": False, "stop_requested": True},
    "过了暂停点": {"done": False, "pause_closed": True},
    "不存在": None,
}


def _table(kind):
    return {"summit": summit_server.JOBS, "track": summit_server.TRACK_JOBS, "notes": notes_server.JOBS}[kind]


@pytest.mark.parametrize("kind, action", sorted(OLD_CONTROL))
@pytest.mark.parametrize("state", sorted(STATES))
def test_暂停续跑取消_结果跟旧路由一样(kind, action, state, tables, v1, old):
    table, record = _table(kind), STATES[state]
    if record is not None:
        table["j"] = copy.deepcopy(record)
    r_old = old.post(OLD_CONTROL[(kind, action)].format("j"), headers=HOST)
    after_old = copy.deepcopy(table.get("j"))
    if record is not None:
        table["j"] = copy.deepcopy(record)
    r_new = v1.post(f"/tasks/{kind}/j/{action}", headers=_w())
    assert table.get("j") == after_old
    assert r_new.status_code == r_old.status_code
    if r_old.status_code == 200:
        assert r_new.get_json() == r_old.get_json() == {"ok": True}
    else:
        code, message = _err(r_new)
        assert message == r_old.get_json()["error"]
        assert code == {400: "invalid_state", 404: "task_not_found"}[r_old.status_code]


def test_暂停的规则_抽查几条(tables, v1):
    summit_server.TRACK_JOBS["t"] = {"done": False, "pause_closed": True}
    r = v1.post("/tasks/track/t/pause", headers=_w())
    assert r.status_code == 400 and _err(r) == ("invalid_state", "已经过了最后一个可以暂停的地方，马上就结束")
    assert "paused" not in summit_server.TRACK_JOBS["t"]
    for record in ({"done": True}, {"done": False, "stop_requested": True}):
        summit_server.TRACK_JOBS["t"] = dict(record)
        r = v1.post("/tasks/track/t/pause", headers=_w())
        assert r.status_code == 400 and _err(r) == ("invalid_state", "任务已结束或正在停止，无法暂停")
        assert summit_server.TRACK_JOBS["t"] == record
    summit_server.TRACK_JOBS["t"] = {"done": False}
    assert v1.post("/tasks/track/t/pause", headers=_w()).status_code == 200
    assert summit_server.TRACK_JOBS["t"] == {"done": False, "paused": True}
    assert v1.post("/tasks/track/t/cancel", headers=_w()).status_code == 200
    assert summit_server.TRACK_JOBS["t"] == {"done": False, "paused": False, "stop_requested": True}
    summit_server.JOBS["s"] = {"done": True}
    r = v1.post("/tasks/summit/s/pause", headers=_w())
    assert r.status_code == 400 and _err(r) == ("invalid_state", "任务已结束，无法暂停")
    assert v1.post("/tasks/summit/s/cancel", headers=_w()).status_code == 200, "已结束的也能停止（同旧路由）"
    assert summit_server.JOBS["s"]["stop_requested"] is True
    notes_server.JOBS["n"] = {"done": False}
    assert v1.post("/tasks/notes/n/cancel", headers=_w()).status_code == 200
    assert notes_server.JOBS["n"] == {"done": False, "stop_requested": True}, "出报告只标 stop_requested"


@pytest.mark.parametrize("kind, action, table", [
    ("notes", "pause", "notes"), ("notes", "resume", "notes"), ("review", "pause", "review"),
    ("review", "cancel", "review"), ("summit_simple", "pause", "simple")])
def test_不支持的操作回400_记录不动(kind, action, table, tables, v1):
    t = {"notes": notes_server.JOBS, "review": review_server.JOBS, "simple": summit_server.SIMPLE_JOBS}[table]
    t["j"] = {"done": False}
    r = v1.post(f"/tasks/{kind}/j/{action}", headers=_w())
    assert r.status_code == 400 and _err(r)[0] == "unsupported_action"
    assert t["j"] == {"done": False}


def test_操作没登记的类型回404(tables, v1):
    for path in ("/tasks/没有这类/j/pause", "/tasks/cleanup/j/cancel"):
        r = v1.post(path, headers=_w())
        assert r.status_code == 404 and _err(r)[0] == "task_not_found"


@pytest.mark.parametrize("action, old_path", [("pause", "/summit/api/pause/j"), ("resume", "/summit/api/resume/j"),
                                              ("cancel", "/summit/api/stop/j")])
def test_暂停续跑取消调的服务函数跟旧路由是同一个(action, old_path, tables, monkeypatch, v1, old):
    summit_server.JOBS["j"] = {"done": False}
    calls = []
    monkeypatch.setattr(job_control, action, lambda kind, jid: calls.append((kind, jid)) or {"ok": True})
    assert old.post(old_path, headers=HOST).status_code == 200
    assert v1.post(f"/tasks/summit/j/{action}", headers=_w()).status_code == 200
    assert calls == [("summit", "j"), ("summit", "j")]
    assert summit_server.JOBS["j"] == {"done": False}, "换成假的以后记录没被别的代码改"


def test_取消重复提交只执行一次(tables, v1, monkeypatch):
    summit_server.JOBS["j"] = {"done": False}
    calls = []
    real = job_control.cancel
    monkeypatch.setattr(job_control, "cancel", lambda kind, jid: calls.append(jid) or real(kind, jid))
    h = _w("cancel-key")
    assert v1.post("/tasks/summit/j/cancel", headers=h).status_code == 200
    r = v1.post("/tasks/summit/j/cancel", headers=h)
    assert r.status_code == 200 and r.headers.get("Idempotency-Replayed") == "true"
    assert calls == ["j"]


# ---------------------------------------------------------------- 两个入口

def test_本机入口挂上了任务接口(tables, old):
    r = old.get("/api/v1/tasks", headers=HOST)
    assert r.status_code == 200 and r.get_json() == {"tasks": []}


@pytest.fixture
def token(tmp_path, monkeypatch):
    h = tmp_path / "spark_home"
    h.mkdir()
    monkeypatch.setenv("SPARK_HOME", str(h))
    monkeypatch.setenv("SPARK_SETTINGS_FILE", str(h / "settings.json"))
    return credentials.device_token()


def test_设备入口_没有令牌回401_带令牌能用(token, tables, monkeypatch):
    monkeypatch.setattr(meeting_run, "start", lambda data: pytest.fail("没令牌不该调服务函数"))
    c = Client(device.wsgi_app())
    summit_server.JOBS["j"] = {"done": False}
    for method, path in (("GET", "/api/v1/tasks"), ("POST", "/api/v1/tasks"), ("GET", "/api/v1/tasks/summit/j"),
                         ("POST", "/api/v1/tasks/summit/j/pause"), ("POST", "/api/v1/tasks/summit/j/cancel")):
        r = c.open(path, method=method, headers={**V, "Idempotency-Key": "k"},
                   data=json.dumps({"kind": "summit"}), content_type="application/json")
        assert r.status_code == 401, (method, path)
    assert summit_server.JOBS["j"] == {"done": False}
    auth = {"Authorization": f"Bearer {token}"}
    r = c.get("/api/v1/tasks", headers=auth)
    assert r.status_code == 200 and r.get_json()["tasks"][0]["id"] == "j"
    r = c.post("/api/v1/tasks/summit/j/pause", headers={**auth, **V, "Idempotency-Key": "p"})
    assert r.status_code == 200 and summit_server.JOBS["j"]["paused"] is True


# ---------------------------------------------------------------- 审查修正：参数白名单、路径沙箱

from core.api_v1 import task_params  # noqa: E402

# 每类任务的路径参数要列全：多了少了都要改这里
EXPECTED_PATH_KEYS = {
    "summit": {"output_dir": "dir"},
    "podcast_update": {},
    "track": {"output_dir": "dir"},
    "notes": {"output_dir": "dir", "notes": "rel_list"},
    "notes_search": {"output_dir": "dir", "folder": "rel"},
    "review": {"paths": "rel_list"},
}


def test_路径参数列全了():
    assert {k: task_params.path_keys(k) for k in tasks.SUBMIT_KINDS} == EXPECTED_PATH_KEYS


@pytest.fixture
def vault(tmp_path, monkeypatch):
    """临时笔记库，里面有一个指向库外的符号链接 out、一个库内目录 sub。"""
    v = tmp_path / "vault"
    (v / "sub").mkdir(parents=True)
    (v / "sub" / "a.md").write_text("# a\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (v / "out").symlink_to(outside, target_is_directory=True)
    monkeypatch.setenv("SPARK_VAULT", str(v))
    return v


def _spy_service(monkeypatch, kind):
    module, name, _, _ = SUBMITS[kind]
    calls = []
    monkeypatch.setattr(module, name, lambda *args: calls.append(args) or {"job_id": "j"})
    return calls


def _with_path(kind, key, sort, value):
    params = dict(SPY_PARAMS[kind])
    params[key] = [value] if sort == "rel_list" else value
    return params


PATH_CASES = [(kind, key, sort) for kind, keys in sorted(EXPECTED_PATH_KEYS.items())
              for key, sort in sorted(keys.items())]
BAD_PATHS = {
    "库外绝对路径": lambda v: str(v.parent / "outside"),
    "家目录": lambda v: "~/Library/LaunchAgents",
    "上一级": lambda v: "../outside",
    "中间夹上一级": lambda v: "sub/../../outside",
    "点开头的段": lambda v: ".obsidian",
    "库内符号链接指向库外": lambda v: "out",
    "符号链接下面一级": lambda v: "out/x",
}


@pytest.mark.parametrize("kind, key, sort", PATH_CASES)
@pytest.mark.parametrize("case", sorted(BAD_PATHS))
def test_路径参数越界一律拒_不调服务函数(kind, key, sort, case, vault, v1, monkeypatch):
    calls = _spy_service(monkeypatch, kind)
    params = _with_path(kind, key, sort, BAD_PATHS[case](vault))
    r = v1.post("/tasks", json={"kind": kind, "params": params}, headers=_w())
    assert r.status_code == 400 and _err(r)[0] == "bad_path", r.get_data(as_text=True)
    assert calls == []
    assert str(vault) not in r.get_data(as_text=True)


@pytest.mark.parametrize("kind, key, sort", PATH_CASES)
def test_路径参数_库内路径能提交(kind, key, sort, vault, v1, monkeypatch):
    calls = _spy_service(monkeypatch, kind)
    rel = "sub/a.md" if sort != "dir" else "sub"
    r = v1.post("/tasks", json={"kind": kind, "params": _with_path(kind, key, sort, rel)}, headers=_w())
    assert r.status_code == 202, r.get_data(as_text=True)
    got = calls[0][-1][key]
    if sort == "dir":
        assert got == os.path.realpath(vault / "sub"), "目录换成库内的绝对路径交给服务函数"
    elif sort == "rel":
        assert got == rel
    else:
        assert got == [rel]


@pytest.mark.parametrize("kind, key, sort", [c for c in PATH_CASES if c[2] == "rel_list"])
def test_路径列表_类型不对或某一项越界都拒(kind, key, sort, vault, v1, monkeypatch):
    calls = _spy_service(monkeypatch, kind)
    for value in ("sub/a.md", ["sub/a.md", "../x"], [1]):
        params = dict(SPY_PARAMS[kind], **{key: value})
        r = v1.post("/tasks", json={"kind": kind, "params": params}, headers=_w())
        assert r.status_code == 400 and _err(r)[0] == "bad_path", value
    assert calls == []


@pytest.mark.parametrize("kind", sorted(SUBMITS))
@pytest.mark.parametrize("extra", ["api_base", "api_key", "backend", "root", "from_job", "collection", "没有这个"])
def test_白名单外的参数回400_不调服务函数(kind, extra, vault, v1, monkeypatch):
    calls = _spy_service(monkeypatch, kind)
    params = dict(SPY_PARAMS[kind], **{extra: "x"})
    r = v1.post("/tasks", json={"kind": kind, "params": params}, headers=_w())
    assert r.status_code == 400 and _err(r)[0] == "unknown_param"
    assert calls == []


def test_手机交的字段都在白名单里():
    """core/remote_tasks.Runner 现在交给服务函数的字段都能从 v1 提交（路径改成相对笔记库的写法）。"""
    phone = {
        "summit": {"entries", "do_summary", "do_speech_script", "skip_existing", "summary_length", "summit_title",
                   "output_dir", "content_type", "source_url"},
        "podcast_update": {"sub_id", "entry_ids", "summary_length"},
        "track": {"selections", "summary_length"},
        "notes": {"notes", "topic", "focus", "source"},
        "notes_search": {"topic", "folder", "sense"},
        "review": {"kind", "days", "months", "topic", "paths", "tag"},
    }
    for kind, keys in phone.items():
        assert keys <= task_params.allowed(kind), kind


# ---------------------------------------------------------------- 审查修正：详情不返回本机路径

def test_详情不返回笔记库和主目录的绝对路径(vault, v1, tables):
    home = os.path.expanduser("~")
    out = str(vault / "节目" / "A")
    summit_server.JOBS["s1"] = {
        **_summit_record(),
        "log": [f"写入 {out}/x.md", f"缓存在 {home}/Library/Caches/spark"],
        "log_file": f"{out}/logs/task.log",
        "task_out_dir": out, "output_key": out,
        "result": {"output_dir": out, "files": [f"{out}/x.md"]},
        "error": f"读不了 {vault}",
    }
    r = v1.get("/tasks/summit/s1", headers=HOST)
    text = r.get_data(as_text=True)
    assert r.status_code == 200
    assert str(vault) not in text and os.path.realpath(vault) not in text and home not in text
    got = r.get_json()["progress"]
    assert "log_file" not in got
    assert got["result"] == {"output_dir": "节目/A", "files": ["节目/A/x.md"]}
    assert got["log"] == ["写入 节目/A/x.md", "缓存在 ~/Library/Caches/spark"]
    assert got["error"] == "读不了 ."


@pytest.mark.parametrize("kind", sorted(tasks.PROGRESS))
def test_详情的进度只给白名单字段(kind, vault, v1, tables, monkeypatch):
    table = {"summit": summit_server.JOBS, "track": summit_server.TRACK_JOBS, "notes": notes_server.JOBS,
             "review": review_server.JOBS}[kind]
    table["j"] = {"done": False, "created_at": 1.0}
    module, name = {"summit": (meeting_run, "status"), "track": (subscription_run, "track_status"),
                    "notes": (notes_run, "progress"), "review": (review_run, "progress")}[kind]
    monkeypatch.setattr(module, name, lambda jid: {"stage": "x", "materials": {"root": str(vault)},
                                                   "log_file": "/x", "config": {"output_dir": "/y"}})
    got = v1.get(f"/tasks/{kind}/j", headers=HOST).get_json()["progress"]
    assert got == {"stage": "x"}


def test_服务函数的错误话里的路径也换掉(vault, v1, monkeypatch):
    def boom(data):
        raise ServiceError(f"目录不能用：{vault}/sub")
    monkeypatch.setattr(meeting_run, "start", boom)
    r = v1.post("/tasks", json={"kind": "summit", "params": {}}, headers=_w())
    assert r.status_code == 400 and _err(r)[1] == "目录不能用：sub"


# ---------------------------------------------------------------- 审查修正：播客更新名额满了不联网

def test_播客更新_名额满了先回429_不去拉单集列表(tables, v1, monkeypatch):
    from apps.summit import tracking
    sub = {"id": "s1", "kind": "podcast", "folder": "/不存在/节目", "url": "https://x/feed", "name": "节目"}
    monkeypatch.setattr(subscription_run.subscriptions_store, "get", lambda sid: sub if sid == "s1" else None)
    monkeypatch.setattr(summit_server, "_podcast_folder_problem", lambda folder: None)
    fetched = []

    def fetch(s):
        fetched.append(s["id"])
        raise RuntimeError("测试里不联网")
    monkeypatch.setattr(tracking, "podcast_entries", fetch)
    slots = jobs.JobSlots(1)
    assert slots.try_acquire()
    monkeypatch.setattr(summit_server, "HEAVY_JOBS", slots)
    for key in ("k1", "k2", "k3"):
        r = v1.post("/tasks", json={"kind": "podcast_update", "params": {"sub_id": "s1"}}, headers=_w(key))
        assert r.status_code == 429 and _err(r) == ("busy", slots.busy_message())
    assert fetched == []
    slots.release()
    r = v1.post("/tasks", json={"kind": "podcast_update", "params": {"sub_id": "s1"}}, headers=_w("k4"))
    assert r.status_code == 400 and fetched == ["s1"], "名额没满才去拉单集列表"
