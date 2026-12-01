"""服务函数层（C6 第 4 小批）：生成复盘 core/services/review_run。

- 路由的返回（状态码、内容）同改前：「路由_」开头的用例只走 HTTP、期望写死，
  在 0fb0814 的导出上跑过一样通过（新旧对照）；
- 手机任务的入口（core/services/direct.DIRECT）直接调 review_run.run，(状态码, 内容) 跟走 HTTP 时一样，
  含各种拒绝、忙、字段类型不对（复盘的路由没把字段类型不对转成 400，走 HTTP 是 500）；
- C6 第 5 小批：查进度 review_run.progress 也是服务函数，直接调和走路由一样；
- Ollama 闸门：admit 在调用方线程里占到闸门，后台线程 with 着它跑（持有者身份在后台线程里），跑完放开；
- apps/review 没登记实现时调用直接报 NotRegistered。

不向真实 Ollama 发请求：core/review.run 换成假的；所有等待都有超时。
"""

import os
import sys
import threading
import time
from unittest import mock

import pytest
from werkzeug.test import Client

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import spark  # noqa: E402  导入时 apps/review 把实现登记进来
from core import clip_capture, llm_gate  # noqa: E402
from core import settings as core_settings  # noqa: E402
from core.errors import NotRegistered, ServiceError  # noqa: E402
from core.services.direct import DIRECT  # noqa: E402
from tests.http_services import HTTP  # noqa: E402

r_server = spark.review_server
_REAL_ONE_AT_A_TIME = r_server._one_at_a_time
_REAL_BUSY_ELSEWHERE = r_server._model_busy_elsewhere
ADDR = "http://127.0.0.1:11434"
KIND_ERROR = "复盘类型只能是 reading / topic / claims / clips / picked / tag"


class _Held:
    def __init__(self):
        self.exited = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.exited = True
        return False


@pytest.fixture
def env(monkeypatch, tmp_path):
    """任务表从空开始；闸门换成假的（不碰锁文件）；不是本地模型；复盘本身换成假的、等放行才结束。"""
    monkeypatch.setattr(clip_capture, "_JOBS", {})
    held = []
    monkeypatch.setattr(llm_gate, "try_hold_for", lambda *a: held.append(_Held()) or held[-1])
    monkeypatch.setattr(r_server, "_one_at_a_time", lambda: False)
    monkeypatch.setattr(r_server, "_model_busy_elsewhere", lambda: False)
    root = tmp_path / "库"
    out = root / "output"
    monkeypatch.setattr(r_server.core_vault, "vault_root", lambda: str(root))
    monkeypatch.setattr(r_server.core_vault, "reports_dir", lambda root_="": str(out))
    release = threading.Event()
    ran = []

    def fake_run(kind, params, progress):
        ran.append((kind, params))
        release.wait(5)
        return str(out / "复盘" / f"复盘_{kind}.md")

    monkeypatch.setattr(r_server.review, "run", fake_run)
    with mock.patch.dict(r_server.JOBS, {}, clear=True):
        yield type("Env", (), {"held": held, "release": release, "ran": ran, "root": root, "out": out})
        release.set()
        _wait_all()


def _wait_all(deadline=5.0):
    end = time.time() + deadline
    while time.time() < end:
        with r_server.LOCK:
            # 只等真起了后台线程的任务（用例自己塞的假记录没有 id）
            if all(j["done"] for j in r_server.JOBS.values() if "id" in j):
                return
        time.sleep(0.01)


def _wait_done(job_id, deadline=5.0):
    end = time.time() + deadline
    while time.time() < end:
        with r_server.LOCK:
            job = dict(r_server.JOBS.get(job_id) or {})
        if job.get("done"):
            return job
        time.sleep(0.01)
    raise AssertionError("复盘任务没结束")


def _http(body):
    """走 HTTP：werkzeug 测试客户端打整个 Spark。"""
    resp = Client(spark.application).open("/review/api/run", method="POST", json=body)
    return resp.status_code, resp.get_json(silent=True)


def _route(body):
    """只走复盘自己的 Flask app（路由用例）。body 是 None 时不带请求体。"""
    c = r_server.app.test_client()
    r = c.post("/api/run", json=body) if body is not None else c.post("/api/run")
    return r.status_code, r.get_json(silent=True)


REJECTS = [
    (None, 400, {"error": KIND_ERROR}),
    ({}, 400, {"error": KIND_ERROR}),
    ([], 400, {"error": KIND_ERROR}),
    ({"kind": "discuss"}, 400, {"error": KIND_ERROR}),
    ({"kind": "paper_ask"}, 400, {"error": KIND_ERROR}),
    ({"kind": "没有"}, 400, {"error": KIND_ERROR}),
    ({"kind": ["tag"]}, 400, {"error": KIND_ERROR}),
    ({"kind": {"tag": 1}}, 400, {"error": KIND_ERROR}),
    ({"kind": "picked"}, 400, {"error": "综合小结要选 2 到 20 篇"}),
    ({"kind": "picked", "paths": ["a"]}, 400, {"error": "综合小结要选 2 到 20 篇"}),
    ({"kind": "picked", "paths": "ab"}, 400, {"error": "综合小结要选 2 到 20 篇"}),
    ({"kind": "picked", "paths": [str(i) for i in range(21)]}, 400, {"error": "综合小结要选 2 到 20 篇"}),
    ({"kind": "topic"}, 400, {"error": "主题来龙去脉要填一个主题"}),
    ({"kind": "topic", "topic": "  "}, 400, {"error": "主题来龙去脉要填一个主题"}),
    ({"kind": "tag"}, 400, {"error": "主题综述要指定一个标签"}),
    ({"kind": "tag", "tag": " "}, 400, {"error": "主题综述要指定一个标签"}),
]
# 字段类型不对：复盘的路由没转成 400，走 HTTP 是 500 页面
BAD_FIELDS = [["tag"], "tag", 3]


# ================================================================ 路由：返回同改前（只走 HTTP，期望写死）

def test_路由_各种拒绝_不留记录(env):
    for body, status, expect in REJECTS:
        assert _route(body) == (status, expect), body
    for body in BAD_FIELDS:
        status, out = _route(body)
        assert status == 500 and out is None, body
    assert r_server.JOBS == {} and env.held == [] and env.ran == []


def test_路由_忙_429(env):
    r_server.JOBS["run"] = {"done": False, "kind": "tag", "finished_at": 0}
    assert _route({"kind": "tag", "tag": "线"}) == (429, {"error": "已经有一份复盘在生成，等它结束再开始"})
    del r_server.JOBS["run"]
    r_server.JOBS["chat"] = {"done": False, "kind": "discuss", "finished_at": 0}
    # 不是本地模型：讨论在回答不挡复盘（这里只看拒绝，不让它真起）
    with mock.patch.object(r_server, "_one_at_a_time", lambda: True):
        assert _route({"kind": "tag", "tag": "线"}) == (
            429, {"error": "讨论还在回答，本地模型一次只跑一件事，等它结束再开始"})
        del r_server.JOBS["chat"]
        with mock.patch.object(r_server, "_model_busy_elsewhere", lambda: True):
            assert _route({"kind": "tag", "tag": "线"}) == (
                429, {"error": "阅读页有剪藏、论文在写摘要或翻译，本地模型一次只跑一件事，等它结束再开始"})
    with mock.patch.object(llm_gate, "try_hold_for", lambda *a: None):
        assert _route({"kind": "tag", "tag": "线"}) == (429, {"error": "Ollama 正在跑别的任务，等它跑完再试"})
    assert r_server.JOBS == {}


def test_路由_成功_返回任务号_结果同原来(env):
    status, out = _route({"kind": "picked", "paths": ["a.md", "b.md"], "days": 7, "topic": "", "tag": None})
    assert status == 200 and set(out) == {"job_id"} and len(out["job_id"]) == 12
    env.release.set()
    st = _wait_done(out["job_id"])
    assert env.ran == [("picked", {"days": 7, "paths": ["a.md", "b.md"]})]
    assert st["ok"] and st["error"] == "" and st["kind"] == "picked"
    assert st["result"] == {"path": str(env.out / "复盘" / "复盘_picked.md"),
                            "url": "/read/r/%E5%A4%8D%E7%9B%98/%E5%A4%8D%E7%9B%98_picked.md",
                            "rel": "output/复盘/复盘_picked.md"}


# ================================================================ 直调：跟走 HTTP 一样

def test_手机任务入口_调的是review_run(env, monkeypatch):
    from core.services import review_run
    seen = []
    for name in ("run", "progress"):
        real = getattr(review_run, name)
        monkeypatch.setattr(review_run, name, lambda arg, real=real, name=name: seen.append(name) or real(arg))
    monkeypatch.setattr("werkzeug.test.Client.open", lambda *a, **k: pytest.fail("直调不该走 werkzeug"))
    status, out = DIRECT.review_run({"kind": "tag", "tag": "线"})
    assert status == 200
    assert DIRECT.review_progress(out["job_id"])[0] == 200
    assert seen == ["run", "progress"]
    env.release.set()
    _wait_done(out["job_id"])


def test_直调与HTTP_拒绝一致(env, monkeypatch):
    for body, _status, _expect in REJECTS:
        assert DIRECT.review_run(body) == _http(body), body
    for body in BAD_FIELDS:
        assert DIRECT.review_run(body) == _http(body) == (500, None), body
    # 直调不经过 werkzeug
    monkeypatch.setattr("werkzeug.test.Client.open", lambda *a, **k: pytest.fail("直调不该走 werkzeug"))
    assert DIRECT.review_run({"kind": "tag"}) == (400, {"error": "主题综述要指定一个标签"})
    assert r_server.JOBS == {} and env.held == []


@pytest.mark.parametrize("setup, message", [
    (lambda: r_server.JOBS.__setitem__("run", {"done": False, "kind": "tag", "finished_at": 0}),
     "已经有一份复盘在生成，等它结束再开始"),
    (lambda: (r_server.JOBS.__setitem__("chat", {"done": False, "kind": "paper_ask", "finished_at": 0}),
              setattr(r_server, "_one_at_a_time", lambda: True)),
     "讨论还在回答，本地模型一次只跑一件事，等它结束再开始"),
    (lambda: (setattr(r_server, "_one_at_a_time", lambda: True),
              setattr(r_server, "_model_busy_elsewhere", lambda: True)),
     "阅读页有剪藏、论文在写摘要或翻译，本地模型一次只跑一件事，等它结束再开始"),
    (lambda: setattr(llm_gate, "try_hold_for", lambda *a: None), "Ollama 正在跑别的任务，等它跑完再试"),
])
def test_直调与HTTP_忙一致_表不动(env, setup, message):
    setup()   # setattr 在 env 的 monkeypatch 之上改：用例结束时 monkeypatch 还原
    before = dict(r_server.JOBS)
    got = DIRECT.review_run({"kind": "tag", "tag": "线"})
    assert got == _http({"kind": "tag", "tag": "线"}) == (429, {"error": message})
    assert r_server.JOBS == before


def test_直调_成功_任务和结果同HTTP(env):
    body = {"kind": "tag", "tag": "线", "days": 3}
    status, out = DIRECT.review_run(body)
    assert status == 200 and set(out) == {"job_id"}
    env.release.set()
    direct = _wait_done(out["job_id"])
    env.release.clear()
    status2, out2 = _http(body)
    assert status2 == 200 and set(out2) == {"job_id"}
    env.release.set()
    via_http = _wait_done(out2["job_id"])
    skip = ("id", "created_at", "finished_at")
    assert {k: v for k, v in direct.items() if k not in skip} == {k: v for k, v in via_http.items() if k not in skip}
    assert direct["ok"] and direct["result"]["rel"] == "output/复盘/复盘_tag.md"
    assert env.ran == [("tag", {"days": 3, "tag": "线"})] * 2
    assert all(h.exited for h in env.held) and len(env.held) == 2


def test_直调_请求体不共用对象(env):
    body = {"kind": "picked", "paths": ["a.md", "b.md"]}
    status, out = DIRECT.review_run(body)
    assert status == 200
    body["paths"].append("c.md")
    with r_server.LOCK:
        assert r_server.JOBS[out["job_id"]]["params"] == {"paths": ["a.md", "b.md"]}


def test_服务函数_拒绝抛ServiceError(env):
    from core.services import review_run
    with pytest.raises(ServiceError) as e:
        review_run.run({"kind": "tag"})
    assert (e.value.kind, e.value.message) == ("invalid", "主题综述要指定一个标签")
    r_server.JOBS["run"] = {"done": False, "kind": "tag", "finished_at": 0}
    with pytest.raises(ServiceError) as e:
        review_run.run({"kind": "tag", "tag": "线"})
    assert (e.value.kind, e.value.message) == ("busy", "已经有一份复盘在生成，等它结束再开始")


# ================================================================ Ollama 闸门：真的闸门，不换掉 try_hold_for

_REAL_TRY_HOLD_FOR = llm_gate.try_hold_for   # env 会换掉它；闸门用例换回真的


@pytest.fixture
def gate(env, monkeypatch):
    """真的闸门、真的「本地模型一次只跑一件事」判断；设置里的后端是本机 Ollama（不发请求）。"""
    monkeypatch.setattr(llm_gate, "try_hold_for", _REAL_TRY_HOLD_FOR)
    monkeypatch.setattr(r_server, "_one_at_a_time", _REAL_ONE_AT_A_TIME)
    monkeypatch.setattr(r_server, "_model_busy_elsewhere", _REAL_BUSY_ELSEWHERE)
    monkeypatch.setattr(llm_gate, "POLL_SECONDS", 0.02)
    core_settings.save({"ai": {"backend": "ollama", "api_bases": {"ollama": ADDR}, "models": {"ollama": "m"}}})
    return env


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


def test_闸门_直调时后台线程带着闸门跑_跑完放开(gate, monkeypatch):
    seen = {}
    release = threading.Event()

    def fake_run(kind, params, progress):
        seen["holds"] = llm_gate.holds(ADDR)   # 后台线程里是闸门的持有者（core/llm 的请求直接放行）
        release.wait(5)
        return str(gate.out / "复盘" / "复盘_tag.md")

    monkeypatch.setattr(r_server.review, "run", fake_run)
    status, out = DIRECT.review_run({"kind": "tag", "tag": "线"})
    assert status == 200
    assert not llm_gate.holds(ADDR)   # 调用方（手机任务的线程）自己不留持有者身份
    for _ in range(250):
        if "holds" in seen:
            break
        time.sleep(0.01)
    assert seen.get("holds") is True
    assert not _gate_free()           # 跑的时候别人占不到
    # 本地模型一次只跑一件事：这时再来一份复盘被挡
    assert DIRECT.review_run({"kind": "tag", "tag": "线"})[0] == 429
    release.set()
    assert _wait_done(out["job_id"])["ok"] is True
    assert _gate_free()               # 跑完放开


def test_闸门_别人占着时直调回429_表不动(gate):
    holder_in, holder_go = threading.Event(), threading.Event()

    def holder():
        with llm_gate.hold_for("ollama", ADDR):
            holder_in.set()
            holder_go.wait(5)
    t = threading.Thread(target=holder, daemon=True)   # 闸门泄漏时它会一直等：不能拖住测试进程
    t.start()
    assert holder_in.wait(2), "闸门没放开（上一个用例的复盘没把闸门还回来）"
    try:
        got = DIRECT.review_run({"kind": "tag", "tag": "线"})
        assert got == (429, {"error": llm_gate.BUSY_MESSAGE}) and r_server.JOBS == {}
    finally:
        holder_go.set()
        t.join(2)
    assert _gate_free()


# ================================================================ 没登记

def test_没登记_直调和服务函数都报NotRegistered(env):
    from core.services import review_run
    impl = review_run.HOST.unregister()
    try:
        with pytest.raises(NotRegistered, match="生成复盘"):
            review_run.run({"kind": "tag", "tag": "线"})
        with pytest.raises(NotRegistered):
            DIRECT.review_run({"kind": "tag", "tag": "线"})
    finally:
        review_run.register(impl)
    assert r_server.JOBS == {} and env.held == []


def test_登记的是本模块的实现():
    from core.services import review_run
    assert isinstance(review_run.HOST.get(), r_server._ReviewHost)
    assert r_server.CHAT_KINDS is review_run.CHAT_KINDS


def test_review_run_只依赖core():
    import ast
    import pathlib
    src = pathlib.Path(spark.ROOT, "core", "services", "review_run.py").read_text(encoding="utf-8")
    mods = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
        elif isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
    assert not any(m == "apps" or m.startswith("apps.") or m in ("flask", "werkzeug") for m in mods), mods


# ================================================================ C6 第 5 小批：查进度

@pytest.mark.parametrize("case", ["不在", "空记录", "在跑", "结束", "讨论", "缺字段"])
def test_查进度_直接调和走HTTP_返回一样(env, case):
    from core.services import review_run
    job_id = "没有"
    if case == "空记录":
        job_id = "空"
        r_server.JOBS[job_id] = {}
    elif case == "讨论":
        job_id = "chat"
        r_server.JOBS[job_id] = {"done": True, "ok": True, "stage": "", "error": "", "result": {"answer": "答"},
                                 "kind": "discuss", "finished_at": 0}
    elif case == "缺字段":
        job_id = "坏"
        r_server.JOBS[job_id] = {"done": False, "kind": "tag"}
    elif case != "不在":
        job_id = review_run.run({"kind": "tag", "tag": "线"})["job_id"]
        if case == "结束":
            env.release.set()
            _wait_done(job_id)
    direct = DIRECT.review_progress(job_id)
    assert direct == HTTP.review_progress(job_id)
    if case in ("不在", "空记录"):
        assert direct == (404, {"error": "任务不存在（服务可能重启过）"})
    elif case == "缺字段":
        assert direct == (500, None)
    else:
        assert direct[0] == 200 and set(direct[1]) == {"done", "ok", "stage", "error", "result", "kind"}
    if case == "讨论":
        assert direct[1]["result"] == {"answer": "答"}
    if case == "在跑":
        env.release.set()
        _wait_done(job_id)
