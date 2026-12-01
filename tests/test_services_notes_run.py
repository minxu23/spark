"""服务函数层（C6 第 3 小批）：出报告和检索 core/services/notes_run。

- 路由的返回（状态码、内容、字段）同改前：「路由_」开头的用例只走 HTTP、期望写死，
  在 18d8df7 的导出上跑过一样通过（新旧对照）；
- 手机任务的 spark.local_call 对 /notes/api/search、/notes/api/run 改成直接调服务函数后，
  (状态码, 内容) 跟走 HTTP 时一样，含各种拒绝、名额满、字段类型不对；
- 复盘的主题检索（core/review._search）直接调服务函数，结果跟原来经 local_call 时一样；
- Ollama 闸门：直调时闸门持有者身份照旧带进检索、报告的后台线程（不会等自己占着的闸门）；
- apps/notes2insight 没登记实现时调用直接报 NotRegistered，不悄悄放行；
- core/services 不 import apps/。

不向真实 Ollama 发请求：检索（search.find）和写报告（pipeline.run）都换成假的；所有等待都有超时。
"""

import contextlib
import json
import os
import pathlib
import sys
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import spark  # noqa: E402  导入时 apps/notes2insight 把实现登记进来
from core import jobs, llm_gate, remote_tasks  # noqa: E402
from core import settings as core_settings  # noqa: E402

n_server = spark.notes_server
ROOT = pathlib.Path(__file__).resolve().parent.parent
ADDR = "http://127.0.0.1:11434"
BUSY = "已经有 2 个任务在跑，等其中一个结束再开始"


@pytest.fixture
def env(monkeypatch, tmp_path):
    """笔记库、输出目录在临时目录；名额 2 个、不起后台线程（start 只记下来）；任务表从空开始；
    检索、写报告换成假的。"""
    vault = tmp_path / "vault"
    (vault / "节目").mkdir(parents=True)
    out = vault / "output"
    out.mkdir()
    monkeypatch.setenv("SPARK_VAULT", str(vault))
    monkeypatch.setattr(n_server, "_default_output_dir", lambda: str(out))
    slots = jobs.JobSlots(2)
    started = []
    monkeypatch.setattr(slots, "start", lambda target, *args: started.append((target, args)))
    monkeypatch.setattr(n_server, "HEAVY_JOBS", slots)
    monkeypatch.setattr(n_server.github_sync, "after_task", lambda: None)
    found = []

    def fake_find(root, topic, **kw):
        found.append(dict(kw, root=root, topic=topic))
        return {"candidates": [{"path": "节目/a.md", "relevance": 3}], "senses": [], "chosen": "", "meaning": ""}
    monkeypatch.setattr(n_server.search, "find", fake_find)
    monkeypatch.setattr(n_server.activity, "record_search", lambda *a, **k: None)
    ran = []
    monkeypatch.setattr(n_server.pipeline, "run",
                        lambda cfg, progress: ran.append(cfg) or {"path": "/x.md", "content": "", "filename": "x.md"})
    with mock.patch.dict(n_server.JOBS, {}, clear=True):
        yield SimpleNamespace(slots=slots, started=started, vault=str(vault), out=str(out), found=found, ran=ran)


def _client():
    return n_server.app.test_client()


def _search_body(**kw):
    return {"topic": "主题", "backend": "api", "api_key": "k", **kw}


def _run_body(**kw):
    return {"notes": ["节目/a.md"], "topic": "主题", "backend": "api", "api_key": "k", **kw}


def _state(env):
    """拒绝了就不该变的那些：任务表、名额、起过的后台函数。"""
    return dict(n_server.JOBS), env.slots.running, len(env.started)


def _thread_fails(monkeypatch, slots):
    def boom(target, *args):
        slots.release()   # 同 JobSlots.start：线程起不来时自己归还名额
        raise RuntimeError("线程起不来")
    monkeypatch.setattr(slots, "start", boom)


# ================================================================ 路由：返回同改前（只走 HTTP，期望写死）

def test_路由_检索_各种拒绝(env):
    c = _client()
    before = _state(env)
    cases = [
        (None, 400, {"error": "请先填写主题"}),
        ({}, 400, {"error": "请先填写主题"}),
        ([], 400, {"error": "请先填写主题"}),
        (_search_body(topic="  "), 400, {"error": "请先填写主题"}),
        # 主题空和模型配置不对一起：先说主题
        (_search_body(topic="", backend="openai_compatible", api_key=""), 400, {"error": "请先填写主题"}),
        (_search_body(backend="openai_compatible", api_key=""), 400,
         {"error": "已选择第三方 OpenAI 兼容 API，但没有填写 API Key"}),
        # 模型配置不对和目录不对一起：先说模型
        (_search_body(backend="openai_compatible", api_key="", root="/etc"), 400,
         {"error": "已选择第三方 OpenAI 兼容 API，但没有填写 API Key"}),
        (_search_body(root="/etc"), 400, {"error": "不能使用系统目录：/private/etc"}),
        (_search_body(root=os.path.join(env.vault, "没有")), 400,
         {"error": f"目录不存在：{os.path.realpath(os.path.join(env.vault, '没有'))}"}),
        (_search_body(output_dir="/usr/x"), 400, {"error": "不能使用系统目录：/usr/x"}),
        # 目录不对和整数参数不对一起：先说目录
        (_search_body(root="/etc", candidates="x"), 400, {"error": "不能使用系统目录：/private/etc"}),
        (_search_body(candidates="x"), 400, {"error": "参数 candidates 应该是整数，收到的是 'x'"}),
        (_search_body(timeout=[1]), 400, {"error": "参数 timeout 应该是整数，收到的是 [1]"}),
        # 整数参数不对和含义不对一起：先说整数
        (_search_body(candidates="x", sense="坏"), 400, {"error": "参数 candidates 应该是整数，收到的是 'x'"}),
        (_search_body(sense="坏"), 400, {"error": "sense 格式不对"}),
        (_search_body(sense={"terms": []}), 400, {"error": "sense 里没有检索词"}),
        (_search_body(sense={"terms": [{"term": "ab", "weight": 5}]}), 400, {"error": "sense.terms 的权重只能是 1、2、3"}),
        (_search_body(sense={"terms": [{"term": "ab", "weight": 1}]}, senses=[{"terms": "x"}]), 400,
         {"error": "sense.terms 格式不对"}),
    ]
    for body, status, expect in cases:
        r = c.post("/api/search", json=body) if body is not None else c.post("/api/search")
        assert (r.status_code, r.get_json()) == (status, expect), body
    assert _state(env) == before
    # 字段类型不对：本 app 没转成 400，走 HTTP 是 500 页面
    for body in (_search_body(topic=123), _search_body(date_from=1), ["主题"]):
        r = c.post("/api/search", json=body)
        assert r.status_code == 500 and r.get_json(silent=True) is None, body
    assert _state(env) == before


def test_路由_检索_名额满429_不留记录(env):
    env.slots.try_acquire(), env.slots.try_acquire()
    r = _client().post("/api/search", json=_search_body())
    assert (r.status_code, r.get_json()) == (429, {"error": BUSY})
    assert n_server.JOBS == {} and env.started == []


def test_路由_检索_成功_任务记录和后台参数(env):
    r = _client().post("/api/search", json=_search_body(
        date_from=" 2026-01-01 ", folder=" 节目 ", candidates=9999, screen=0, timeout=10,
        sense={"key": "B", "label": "含义", "terms": [{"term": "ab", "weight": 2}, {"term": "x", "weight": 1}]},
        senses=[{"terms": [{"term": "cd", "weight": 3}]}] * 6))
    assert r.status_code == 200 and set(r.get_json()) == {"job_id"}
    job_id = r.get_json()["job_id"]
    job = n_server.JOBS[job_id]
    assert {k: job[k] for k in ("done", "ok", "kind", "stage", "current", "total", "message", "log")} == \
        {"done": False, "ok": False, "kind": "search", "stage": "queued", "current": 0, "total": 1,
         "message": "检索任务已排队", "log": []}
    assert env.slots.running == 1 and len(env.started) == 1
    target, args = env.started[0]
    target(*args)
    kw = env.found[0]
    assert kw["root"] == env.vault and kw["topic"] == "主题"
    assert (kw["date_from"], kw["folder"], kw["candidates"], kw["do_screen"], kw["timeout"]) == \
        ("2026-01-01", "节目", 500, False, 30)
    assert kw["exclude_folder"] == "output"
    assert kw["sense"]["key"] == "B" and kw["sense"]["terms"] == [{"term": "ab", "weight": 2}]
    assert len(kw["senses"]) == 4
    job = n_server.JOBS[job_id]
    assert job["done"] is True and job["ok"] is True and job["result"]["candidates"] == [{"path": "节目/a.md", "relevance": 3}]
    assert job["message"] == "检索完成：1 篇候选"
    # 不排除输出目录；没有 sense 时 senses 也不要
    _client().post("/api/search", json=_search_body(exclude_output=False, senses=[{"terms": "x"}]))
    target, args = env.started[1]
    target(*args)
    assert env.found[1]["exclude_folder"] == "" and env.found[1]["sense"] is None and env.found[1]["senses"] is None


def test_路由_检索_线程起不来回500_名额还回去(env, monkeypatch):
    _thread_fails(monkeypatch, env.slots)
    r = _client().post("/api/search", json=_search_body())
    assert r.status_code == 500 and env.slots.running == 0


def test_路由_出报告_各种拒绝(env):
    c = _client()
    before = _state(env)
    too_many = [f"{i}.md" for i in range(401)]
    cases = [
        (None, 400, {"error": "没有勾选任何笔记"}),
        ({}, 400, {"error": "没有勾选任何笔记"}),
        (_run_body(notes=[]), 400, {"error": "没有勾选任何笔记"}),
        (_run_body(notes="a.md"), 400, {"error": "没有勾选任何笔记"}),
        (_run_body(notes=too_many), 400, {"error": "一次最多处理 400 篇，当前 401 篇"}),
        # 篇数超了和模型配置不对一起：先说篇数
        (_run_body(notes=too_many, backend="openai_compatible", api_key=""), 400,
         {"error": "一次最多处理 400 篇，当前 401 篇"}),
        (_run_body(backend="openai_compatible", api_key=""), 400,
         {"error": "已选择第三方 OpenAI 兼容 API，但没有填写 API Key"}),
        (_run_body(backend="openai_compatible", api_key="", root="/etc"), 400,
         {"error": "已选择第三方 OpenAI 兼容 API，但没有填写 API Key"}),
        (_run_body(root="/etc"), 400, {"error": "不能使用系统目录：/private/etc"}),
        (_run_body(output_dir="/"), 400, {"error": "不能把根目录或用户主目录本身当作目录：/"}),
        (_run_body(root="/etc", concurrency="x"), 400, {"error": "不能使用系统目录：/private/etc"}),
        (_run_body(concurrency="x"), 400, {"error": "参数 concurrency 应该是整数，收到的是 'x'"}),
        # 几个整数参数都不对：按 concurrency、timeout、max_note_chars 的先后
        (_run_body(timeout="t", max_note_chars="m"), 400, {"error": "参数 timeout 应该是整数，收到的是 't'"}),
        (_run_body(max_note_chars="m"), 400, {"error": "参数 max_note_chars 应该是整数，收到的是 'm'"}),
    ]
    for body, status, expect in cases:
        r = c.post("/api/run", json=body) if body is not None else c.post("/api/run")
        assert (r.status_code, r.get_json()) == (status, expect), body
    assert _state(env) == before
    for body in (_run_body(topic=1), _run_body(depth=None, model_digest=3), ["a.md"]):
        r = c.post("/api/run", json=body)
        assert r.status_code == 500 and r.get_json(silent=True) is None, body
    assert _state(env) == before


def test_路由_出报告_名额满429_不留记录(env):
    c = _client()
    ids = [c.post("/api/run", json=_run_body()).get_json()["job_id"] for _ in range(2)]
    r = c.post("/api/run", json=_run_body())
    assert (r.status_code, r.get_json()) == (429, {"error": BUSY})
    assert set(n_server.JOBS) == set(ids) and env.slots.running == 2 and len(env.started) == 2


def test_路由_出报告_成功_任务记录和配置(env):
    r = _client().post("/api/run", json=_run_body(
        notes=["节目/a.md", "节目/b.md"], focus=" 关注点 ", depth="deep", concurrency=99, timeout=5,
        use_cache=0, retrieval={"mode": "x"}, model_digest=" d ", model_compose=" c ", max_note_chars="12",
        source="topic"))
    assert r.status_code == 200 and set(r.get_json()) == {"job_id"}
    job_id = r.get_json()["job_id"]
    job = n_server.JOBS[job_id]
    assert {k: job[k] for k in ("done", "ok", "kind", "stage", "total", "message", "note_count", "topic",
                                "focus", "depth", "retrieval")} == \
        {"done": False, "ok": False, "kind": "report", "stage": "queued", "total": 2, "message": "任务已排队",
         "note_count": 2, "topic": "主题", "focus": "关注点", "depth": "deep", "retrieval": {"mode": "x"}}
    assert job["materials"] == {"count": 2, "root": env.vault, "source": "topic",
                                "items": [{"path": "节目/a.md", "title": "a"}, {"path": "节目/b.md", "title": "b"}]}
    assert job["settings"] == {"backend": "api", "model": job["settings"]["model"], "model_digest": "d",
                               "model_compose": "c", "depth": "deep", "output_dir": env.out, "use_cache": False,
                               "max_note_chars": 12}
    target, args = env.started[0]
    assert args[0] == job_id
    cfg = args[1]
    assert (cfg.concurrency, cfg.timeout, cfg.vault_root, cfg.notes, cfg.api_key) == \
        (16, 30, env.vault, ["节目/a.md", "节目/b.md"], "k")
    target(*args)
    assert env.ran == [cfg] and n_server.JOBS[job_id]["done"] is True and n_server.JOBS[job_id]["ok"] is True
    # 不认得的来源记成空；没有 focus 用 topic
    r = _client().post("/api/run", json=_run_body(source="别的"))
    job = n_server.JOBS[r.get_json()["job_id"]]
    assert job["materials"]["source"] == "" and job["focus"] == "主题"


def test_路由_出报告_登记或起线程出意外_名额还回去_不留记录(env, monkeypatch):
    with mock.patch.object(n_server, "_prune_jobs_locked", side_effect=KeyError("boom")):
        r = _client().post("/api/run", json=_run_body())
    assert r.status_code == 500 and env.slots.running == 0 and n_server.JOBS == {}
    _thread_fails(monkeypatch, env.slots)
    r = _client().post("/api/run", json=_run_body())
    assert r.status_code == 500 and env.slots.running == 0 and n_server.JOBS == {}


# ================================================================ 直接调服务函数

def test_直接调_拒绝时抛ServiceError_kind对(env):
    from core.errors import ServiceError
    from core.services import notes_run
    with pytest.raises(ServiceError) as e:
        notes_run.search(None)
    assert (e.value.kind, e.value.body()) == ("invalid", {"error": "请先填写主题"})
    with pytest.raises(ServiceError) as e:
        notes_run.run({"notes": []})
    assert (e.value.kind, e.value.message) == ("invalid", "没有勾选任何笔记")
    env.slots.try_acquire(), env.slots.try_acquire()
    for fn, body in ((notes_run.search, _search_body()), (notes_run.run, _run_body())):
        with pytest.raises(ServiceError) as e:
            fn(body)
        assert (e.value.kind, e.value.message) == ("busy", BUSY)
    env.slots.release()
    assert set(notes_run.search(_search_body())) == {"job_id"}


# ================================================================ 登记接口

@contextlib.contextmanager
def _unregistered():
    from core.services import notes_run
    impl = notes_run.HOST.unregister()
    try:
        yield impl
    finally:
        notes_run.HOST.register(impl)


def test_没登记就调用_直接报错_不留痕(env, monkeypatch):
    from core import review
    from core.errors import NotRegistered
    from core.services import notes_run
    monkeypatch.setattr(remote_tasks, "JOB_POLL_SECONDS", 0.01)
    before = _state(env)
    with _unregistered() as impl:
        assert impl is not None, "apps/notes2insight 导入时应当已经登记"
        for call in (lambda: notes_run.search(_search_body()), lambda: notes_run.run(_run_body())):
            with pytest.raises(NotRegistered, match="apps/notes2insight"):
                call()
        # 手机任务那条路也不吞掉
        for path, body in (("/notes/api/search", _search_body()), ("/notes/api/run", _run_body())):
            with pytest.raises(NotRegistered):
                spark.local_call("POST", path, body)
        # 复盘的主题检索也不吞掉
        with pytest.raises(NotRegistered):
            review._search("主题", lambda text: None)
    assert _state(env) == before
    assert set(notes_run.search(_search_body())) == {"job_id"}   # 登记回来就好了


def test_core_services_notes_run不导入apps():
    from tests.test_services_meeting_run import _apps_imports
    files = sorted((ROOT / "core" / "services").rglob("*.py"))
    assert ROOT / "core" / "services" / "notes_run.py" in files
    assert {str(f.relative_to(ROOT)): _apps_imports(f) for f in files if _apps_imports(f)} == {}
    # 复盘那边也只经 core/services 调，不导入 apps/
    assert _apps_imports(ROOT / "core" / "review.py") == []


# ================================================================ 手机任务：local_call 直接调服务函数

def _via_http(method, path, body):
    from werkzeug.test import Client
    resp = Client(spark.application).open(path, method=method, json=body)
    return resp.status_code, resp.get_json(silent=True)


def test_local_call_这两条路不再模拟HTTP(env, monkeypatch):
    from core.services import notes_run
    assert spark._DIRECT_CALLS[("POST", "/notes/api/search")] is notes_run.search
    assert spark._DIRECT_CALLS[("POST", "/notes/api/run")] is notes_run.run
    import werkzeug.test

    def no_http(*a, **kw):
        raise AssertionError("不该再模拟 HTTP 请求")
    monkeypatch.setattr(werkzeug.test, "Client", no_http)
    status, body = spark.local_call("POST", "/notes/api/search", _search_body())
    assert status == 200 and body["job_id"] in n_server.JOBS
    status, body = spark.local_call("POST", "/notes/api/run", _run_body())
    assert status == 200 and body["job_id"] in n_server.JOBS


def test_local_call_轮询类照旧走HTTP():
    assert spark._direct_call("GET", "/notes/api/progress/abc") is None
    assert spark._direct_call("GET", "/notes/api/result/abc") is None
    assert spark._direct_call("GET", "/notes/api/search") is None
    assert spark._direct_call("POST", "/notes/api/search/x") is None


SEARCH_CASES = {
    "没有请求体": None, "空对象": {}, "列表": ["主题"], "主题空": _search_body(topic=" "),
    "模型配置不对": _search_body(backend="openai_compatible", api_key=""),
    "系统目录": _search_body(root="/etc"), "整数不对": _search_body(candidates="x"),
    "含义不对": _search_body(sense="坏"), "主题类型不对": _search_body(topic=123),
    "名额满": "busy", "成功": _search_body(), "成功带含义": _search_body(sense={"terms": [{"term": "ab", "weight": 1}]}),
}
RUN_CASES = {
    "没有请求体": None, "空对象": {}, "列表": ["a.md"], "笔记是字符串": _run_body(notes="a.md"),
    "篇数超了": _run_body(notes=[f"{i}.md" for i in range(401)]),
    "模型配置不对": _run_body(backend="openai_compatible", api_key=""), "系统目录": _run_body(root="/etc"),
    "整数不对": _run_body(timeout="t"), "主题类型不对": _run_body(topic=1), "名额满": "busy",
    "登记出意外": "boom", "成功": _run_body(source="manual"),
}


def _normalize(status, out, env):
    jobs_after = {("<job>" if isinstance(out, dict) and k == out.get("job_id") else k):
                  {kk: vv for kk, vv in v.items() if kk not in ("created_at",)} for k, v in n_server.JOBS.items()}
    if isinstance(out, dict) and "job_id" in out:
        out = dict(out, job_id="<job>")
    return status, out, jobs_after, env.slots.running, len(env.started)


def _run_case(env, path, case_body, call):
    n_server.JOBS.clear()
    env.started.clear()
    while env.slots.running:
        env.slots.release()
    body = case_body
    if body == "busy":
        env.slots.try_acquire(), env.slots.try_acquire()
        body = _search_body() if path.endswith("search") else _run_body()
    ctx = contextlib.nullcontext()
    if body == "boom":
        ctx = mock.patch.object(n_server, "_prune_jobs_locked", side_effect=KeyError("boom"))
        body = _run_body()
    with ctx:
        status, out = call("POST", path, body)
    return _normalize(status, out, env)


@pytest.mark.parametrize("case", list(SEARCH_CASES))
def test_local_call_检索_直接调和走HTTP_返回一样(env, case):
    path = "/notes/api/search"
    direct = _run_case(env, path, SEARCH_CASES[case], spark.local_call)
    http = _run_case(env, path, SEARCH_CASES[case], _via_http)
    assert direct == http
    expect = {"名额满": 429, "主题类型不对": 500, "列表": 500, "成功": 200, "成功带含义": 200}.get(case, 400)
    assert direct[0] == expect


@pytest.mark.parametrize("case", list(RUN_CASES))
def test_local_call_出报告_直接调和走HTTP_返回一样(env, case):
    path = "/notes/api/run"
    direct = _run_case(env, path, RUN_CASES[case], spark.local_call)
    http = _run_case(env, path, RUN_CASES[case], _via_http)
    assert direct == http
    expect = {"名额满": 429, "主题类型不对": 500, "列表": 500, "登记出意外": 500, "成功": 200}.get(case, 400)
    assert direct[0] == expect


# ================================================================ 复盘的主题检索

def _old_review_search(topic, call):
    """改前的 core/review._search：经 local_call（这里是纯 HTTP）走 Runner。"""
    runner = remote_tasks.Runner(call, SimpleNamespace(update=lambda *a, **k: None, comment_id=0))
    result = runner._search({"topic": topic})
    if result.get("need_choice"):
        senses = result.get("senses") or []
        if senses:
            result = runner._search({"topic": topic, "sense": senses[0]})
    return result.get("candidates") or []


@pytest.fixture
def live(env, monkeypatch):
    """真的名额对象（后台线程真起），轮询快一点。"""
    slots = jobs.JobSlots(2)
    monkeypatch.setattr(n_server, "HEAVY_JOBS", slots)
    monkeypatch.setattr(remote_tasks, "JOB_POLL_SECONDS", 0.01)
    env.slots = slots
    return env


def _outcome(fn, timeout=5):
    """在另一个线程里跑 fn，返回 ("ok", 结果) 或 (异常类名, 那句话)。一直不结束（比如一直在轮询）返回 ("超时",)。"""
    out = {}

    def run():
        try:
            out["v"] = ("ok", fn())
        except Exception as e:  # noqa: BLE001
            out["v"] = (type(e).__name__, str(e))
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    return out.get("v", ("超时",))


REVIEW_CASES = ["一种含义", "几种含义按第一种", "几种含义但没给", "检索出错", "主题空", "名额满", "被停止",
                "任务记录被清掉"]


@pytest.mark.parametrize("case", REVIEW_CASES)
def test_复盘检索_直接调和原来经local_call_结果一样(live, monkeypatch, case):
    from core import review
    monkeypatch.setattr(review, "_CALL", {"fn": None})   # 不再要 local_call
    senses = [{"key": "A", "label": "甲", "terms": [{"term": "ab", "weight": 2}]},
              {"key": "B", "label": "乙", "terms": [{"term": "cd", "weight": 1}]}]
    seen = []

    def fake_find(root, topic, **kw):
        seen.append(kw.get("sense"))
        if case == "检索出错":
            raise RuntimeError("坏了")
        if case == "被停止":
            raise n_server.llm.Stopped()
        if case == "任务记录被清掉":   # 像 Spark 重启过：检索途中任务表空了
            with n_server.JOBS_LOCK:
                n_server.JOBS.clear()
        if case in ("几种含义按第一种", "几种含义但没给") and kw.get("sense") is None:
            return {"need_choice": True, "senses": senses if case == "几种含义按第一种" else [], "candidates": []}
        return {"candidates": [{"path": f"节目/{topic}.md", "relevance": 3},
                               {"path": "节目/b.md", "relevance": 1, "sense": (kw.get("sense") or {}).get("key")}],
                "senses": senses, "chosen": "A", "meaning": "m"}
    monkeypatch.setattr(n_server.search, "find", fake_find)
    topic = "" if case == "主题空" else "主题"
    if case == "名额满":
        live.slots.try_acquire(), live.slots.try_acquire()

    new = _outcome(lambda: review._search(topic, lambda text: None))
    seen_new, seen[:] = list(seen), []
    old = _outcome(lambda: _old_review_search(topic, _via_http))
    assert new == old
    assert seen_new == seen
    expect = {"检索出错": ("TaskError", "检索笔记：坏了"), "主题空": ("TaskError", "请先填写主题"),
              "名额满": ("Busy", ""), "被停止": ("TaskError", "检索笔记：在电脑上被停止了"),
              "几种含义但没给": ("ok", []),
              "任务记录被清掉": ("TaskError", "检索笔记：查不到任务进度（Spark 可能重启过）")}.get(case)
    if expect:
        assert new == expect
    else:
        assert new[0] == "ok" and new[1][0] == {"path": "节目/主题.md", "relevance": 3}
    if case == "几种含义按第一种":
        assert new[1][1]["sense"] == "A" and seen_new[1]["key"] == "A"


def test_job_state_返回副本_改了不影响任务表(env):
    from core.services import notes_run
    job_id = notes_run.search(_search_body())["job_id"]
    before = json.loads(json.dumps(n_server.JOBS[job_id]))
    st = notes_run.job_state(job_id)
    assert st == before
    st["stage"] = "改过"
    st["log"].append("改过")
    st["new"] = 1
    assert n_server.JOBS[job_id] == before
    assert notes_run.job_state("没有") is None


# ================================================================ Ollama 闸门：直调时持有者身份带进后台线程

@pytest.fixture
def gate(live, monkeypatch):
    monkeypatch.setattr(llm_gate, "POLL_SECONDS", 0.02)
    core_settings.save({"ai": {"backend": "ollama", "api_bases": {"ollama": ADDR}, "models": {"ollama": "m"}}})
    return live


def _gate_free() -> bool:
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


def _stop_all():
    with n_server.JOBS_LOCK:
        for job in n_server.JOBS.values():
            job["stop_requested"] = True


def _under_gate(fn, timeout=5):
    """在占着闸门的线程里跑 fn（像复盘：try_hold_for 后 with held）。返回 fn 的结果；锁死时放掉任务再判失败。"""
    out = {}

    def holder():
        held = llm_gate.try_hold_for(*llm_gate.default_target())
        assert held is not None
        with held:
            try:
                out["value"] = fn()
            except Exception as e:  # noqa: BLE001
                out["error"] = e
    t = threading.Thread(target=holder, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        _stop_all()
        t.join(5)
        pytest.fail("直调起的后台任务在等调用方自己占着的 Ollama 闸门（锁死）")
    assert "error" not in out, out.get("error")
    return out["value"]


def _wait_done(job_id, deadline=3.0):
    end = time.time() + deadline
    while time.time() < end:
        with n_server.JOBS_LOCK:
            job = dict(n_server.JOBS.get(job_id) or {})
        if job.get("done"):
            return job
        time.sleep(0.01)
    return None


@pytest.mark.parametrize("path", ["/notes/api/search", "/notes/api/run"])
def test_闸门_直调起的任务不等调用方占着的闸门(gate, path):
    body = {"topic": "主题"} if path.endswith("search") else {"notes": ["节目/a.md"], "topic": "主题"}

    def job():
        status, out = spark.local_call("POST", path, body)
        assert status == 200, out
        return _wait_done(out["job_id"])
    job = _under_gate(job)
    if job is None:
        _stop_all()
        pytest.fail("直调起的后台任务在等调用方自己占着的 Ollama 闸门（锁死）")
    assert job["ok"] is True and not job.get("error")
    for _ in range(100):
        if gate.slots.running == 0:
            break
        time.sleep(0.02)
    assert gate.slots.running == 0
    assert _gate_free()


def test_闸门_复盘检索不经local_call也不锁死(gate, monkeypatch):
    from core import review
    monkeypatch.setattr(review, "_CALL", {"fn": None})
    cands = _under_gate(lambda: review._search("主题", lambda text: None))
    assert cands == [{"path": "节目/a.md", "relevance": 3}]
    assert gate.found and _gate_free()


def test_闸门_普通调用方起的任务照旧等别人占着的闸门(gate):
    """没有持有者身份的线程直调：别的任务占着闸门时，检索任务照旧等（行为同走 HTTP）。"""
    holder_in, holder_go = threading.Event(), threading.Event()

    def holder():
        with llm_gate.hold_for("ollama", ADDR):
            holder_in.set()
            holder_go.wait(5)
    t = threading.Thread(target=holder)
    t.start()
    assert holder_in.wait(2)
    try:
        status, out = spark.local_call("POST", "/notes/api/search", {"topic": "主题"})
        assert status == 200
        time.sleep(0.2)
        assert gate.found == [] and not n_server.JOBS[out["job_id"]]["done"]
    finally:
        holder_go.set()
        t.join(2)
    assert _wait_done(out["job_id"])["ok"] is True
