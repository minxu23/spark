"""服务函数层（C6 第 1 小批）：开会议/节目处理任务 core/services/meeting_run.start。

- 直接调服务函数：成功返回 {"job_id"}；各种拒绝抛 ServiceError，kind 对、话对、不留痕；
- 路由层按 kind 转状态码，跟改前一样；
- apps/summit2md 没登记实现时调用直接报 NotRegistered，不悄悄放行；
- core/services 不 import apps/；
- 手机任务的入口（core/services/direct.DIRECT）直接调服务函数，(状态码, 内容) 跟走 HTTP 时一样；
- C6 第 5 小批：读链接 discover、查进度 status 也是服务函数，直接调和走路由一样。"""

import ast
import contextlib
import os
import pathlib
import sys
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import spark  # noqa: E402  导入时 apps/summit2md 把实现登记进来
from core import jobs, services  # noqa: E402
from core.errors import NotRegistered, ServiceError  # noqa: E402
from core.services import meeting_run  # noqa: E402
from core.services.direct import DIRECT  # noqa: E402
from tests.http_services import HTTP  # noqa: E402

summit_server = spark.summit_server
ROOT = pathlib.Path(__file__).resolve().parent.parent


@pytest.fixture
def env(monkeypatch, tmp_path):
    """名额 2 个、不起后台线程（start 只记下来），任务表和占的目录从空开始。"""
    slots = jobs.JobSlots(2)
    started = []
    monkeypatch.setattr(slots, "start", lambda target, *args: started.append((target, args)))
    monkeypatch.setattr(summit_server, "HEAVY_JOBS", slots)
    # 笔记库变了的通知（vault_events）：conftest 默认不分发
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(summit_server.JOBS, {}, clear=True))
        stack.enter_context(mock.patch.dict(summit_server.ACTIVE_OUTPUT_DIRS, {}, clear=True))
        yield SimpleNamespace(slots=slots, started=started, root=str(tmp_path))


def _payload(root, title="节目A", **extra):
    return {"summit_title": title, "output_dir": root, "content_type": "series", "backend": "api",
            "api_key": "k", "do_summary": True,
            "entries": [{"id": "e1", "title": "e1", "url": "https://x/e1", "source_type": "rss", "duration": 0}],
            **extra}


def _untouched(env):
    return summit_server.JOBS == {} and summit_server.ACTIVE_OUTPUT_DIRS == {} and env.slots.running == 0


# ---------------------------------------------------------------- 直接调服务函数

def test_直接调_成功_记录进注册表_占名额_起后台任务(env):
    out = meeting_run.start(_payload(env.root))
    assert set(out) == {"job_id"}
    job = summit_server.JOBS[out["job_id"]]
    assert job["done"] is False and job["summit_title"] == "节目A" and job["total"] == 1
    assert job["config"]["output_dir"] == os.path.realpath(env.root) and "api_key" not in job["config"]
    assert env.slots.running == 1 and summit_server.ACTIVE_OUTPUT_DIRS == {job["output_key"]: out["job_id"]}
    assert len(env.started) == 1 and env.started[0][1][0] == out["job_id"]
    assert os.path.isfile(job["log_file"])


@pytest.mark.parametrize("payload, message", [
    ({"entries": []}, "请至少选择一个议题"),
    ({"entries": [{"id": "../x"}]}, "条目 id 不合法：'../x'"),
    ({"entries": [{"id": "a"}, {"id": "b"}]}, "一次最多处理 1 条，当前 2 条，分几批来"),
])
def test_直接调_请求不对_invalid_不留痕(env, monkeypatch, payload, message):
    monkeypatch.setattr(summit_server, "MAX_ENTRIES_PER_JOB", 1)
    with pytest.raises(ServiceError) as e:
        meeting_run.start({**_payload(env.root), **payload})
    assert e.value.kind == "invalid" and e.value.body() == {"error": message}
    assert _untouched(env) and env.started == []


def test_直接调_原任务不在了_not_found(env):
    with pytest.raises(ServiceError) as e:
        meeting_run.start(_payload(env.root, from_job="没有"))
    assert e.value.kind == "not_found" and "原任务的记录已经不在了" in e.value.message
    assert _untouched(env)


def test_直接调_同目录冲突_conflict_带任务号_名额满_busy(env):
    first = meeting_run.start(_payload(env.root))["job_id"]
    with pytest.raises(ServiceError) as e:
        meeting_run.start(_payload(env.root))
    assert e.value.kind == "conflict"
    assert e.value.body() == {"error": "同一输出目录已有任务正在运行，请等待其完成或停止后再试", "active_job_id": first}
    assert env.slots.try_acquire()   # 名额占满
    with pytest.raises(ServiceError) as e:
        meeting_run.start(_payload(env.root, "节目B"))
    assert e.value.kind == "busy" and e.value.body() == {"error": "已经有 2 个任务在跑，等其中一个结束再开始"}
    assert set(summit_server.JOBS) == {first} and env.slots.running == 2


def test_直接调_建日志失败_invalid_线程起不来_failed_都回滚(env, monkeypatch):
    with mock.patch.object(summit_server.os, "makedirs", side_effect=OSError("没权限")):
        with pytest.raises(ServiceError) as e:
            meeting_run.start(_payload(env.root))
    assert e.value.kind == "invalid" and e.value.message == "无法创建输出目录或任务日志：没权限"
    assert _untouched(env)

    def boom(target, *args):
        env.slots.release()
        raise RuntimeError("线程起不来")
    monkeypatch.setattr(env.slots, "start", boom)
    with pytest.raises(ServiceError) as e:
        meeting_run.start(_payload(env.root))
    assert e.value.kind == "failed" and e.value.message == "无法启动后台任务：线程起不来"
    assert _untouched(env)


# ---------------------------------------------------------------- 路由层转状态码

def test_kind到状态码的对应表():
    assert services.HTTP_STATUS == {"invalid": 400, "not_found": 404, "conflict": 409, "busy": 429, "failed": 500}
    assert services.to_response(ServiceError("满了", "busy")) == ({"error": "满了"}, 429)
    err = services.error_from_response({"error": "冲突", "active_job_id": "j"}, 409)
    assert (err.kind, err.message, err.extra) == ("conflict", "冲突", {"active_job_id": "j"})
    with pytest.raises(ValueError):
        ServiceError("x", "没有这类")


def test_对不上kind的状态码_原样保留状态码和那句话():
    err = services.error_from_response({"error": "太大了", "limit": 3}, 413)
    assert (err.kind, err.http_status) == ("failed", 413)
    assert services.to_response(err) == ({"error": "太大了", "limit": 3}, 413)
    # 对得上的照旧按 kind 转，不带 http_status
    assert services.error_from_response({"error": "x"}, 404).http_status is None


def test_手机任务入口_类型错回400时记下堆栈(env, caplog):
    with caplog.at_level("ERROR", logger="spark.services"):
        status, body = DIRECT.run_meeting({"entries": "abc"})
    assert status == 400 and body["error"].startswith("请求参数格式不对：AttributeError")
    rec = [r for r in caplog.records if r.name == "spark.services"]
    assert rec and rec[-1].exc_info and rec[-1].exc_info[0] is AttributeError


def test_路由_每种拒绝的状态码和内容同改前(env, monkeypatch):
    client = summit_server.app.test_client()
    r = client.post("/api/run", json={"entries": []})
    assert (r.status_code, r.get_json()) == (400, {"error": "请至少选择一个议题"})
    r = client.post("/api/run", json=_payload(env.root, from_job="没有"))
    assert r.status_code == 404 and "原任务的记录已经不在了" in r.get_json()["error"]
    summit_server.JOBS["old"] = {"done": True}   # 旧版本发起的任务：没有配置快照
    r = client.post("/api/run", json=_payload(env.root, from_job="old"))
    assert r.status_code == 409 and "旧版本发起的" in r.get_json()["error"]
    del summit_server.JOBS["old"]
    first = client.post("/api/run", json=_payload(env.root)).get_json()["job_id"]
    r = client.post("/api/run", json=_payload(env.root))
    assert r.status_code == 409 and r.get_json()["active_job_id"] == first
    env.slots.try_acquire()
    r = client.post("/api/run", json=_payload(env.root, "节目B"))
    assert r.status_code == 429
    # 字段类型不对：照旧由 app 的错误处理回 400 和那句话
    r = client.post("/api/run", json={"entries": "abc"})
    assert r.status_code == 400 and r.get_json()["error"].startswith("请求参数格式不对：AttributeError")


# ---------------------------------------------------------------- 登记接口

@contextlib.contextmanager
def _unregistered():
    impl = meeting_run.HOST.unregister()
    try:
        yield impl
    finally:
        meeting_run.HOST.register(impl)


def test_没登记就调用_直接报错_不留痕(env):
    with _unregistered() as impl:
        assert impl is not None, "apps/summit2md 导入时应当已经登记"
        with pytest.raises(NotRegistered, match="apps/summit2md"):
            meeting_run.start(_payload(env.root))
        # 手机任务那条路也不吞掉
        with pytest.raises(NotRegistered):
            DIRECT.run_meeting(_payload(env.root))
    assert _untouched(env) and env.started == []
    assert set(meeting_run.start(_payload(env.root))) == {"job_id"}   # 登记回来就好了


def test_Hook_不能登记None_再登记就替换():
    hook = services.Hook("试用", "测试")
    with pytest.raises(NotRegistered, match="「试用」没有登记实现：测试"):
        hook.get()
    with pytest.raises(ValueError):
        hook.register(None)
    hook.register(1)
    hook.register(2)
    assert hook.get() == 2 and hook.unregister() == 2
    with pytest.raises(NotRegistered):
        hook.get()


def _apps_imports(path: pathlib.Path) -> list[str]:
    """文件里所有对 apps 的导入，包括函数里的延迟导入和 importlib 拼的模块名。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name == "apps" or a.name.startswith("apps.")]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module \
                and (node.module == "apps" or node.module.startswith("apps.")):
            found.append(node.module)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("apps."):
            found.append(node.value)
    return found


def test_core_services不导入apps():
    files = sorted((ROOT / "core" / "services").rglob("*.py"))
    assert files, "core/services 下应当有文件"
    assert {str(f.relative_to(ROOT)): _apps_imports(f) for f in files if _apps_imports(f)} == {}


def test_导入检查认得出延迟导入(tmp_path):
    f = tmp_path / "x.py"
    f.write_text("def g():\n    from apps.summit2md import tracking\n    import apps.review\n", encoding="utf-8")
    assert _apps_imports(f) == ["apps.summit2md", "apps.review"]


# ---------------------------------------------------------------- 手机任务：入口直接调服务函数

def _via_http(body):
    return HTTP.run_meeting(body)


def test_手机任务入口_这条路不模拟HTTP(env, monkeypatch):
    seen = []
    real = meeting_run.start
    monkeypatch.setattr(meeting_run, "start", lambda data: seen.append(data) or real(data))
    import werkzeug.test

    def no_http(*a, **kw):
        raise AssertionError("不该再模拟 HTTP 请求")
    monkeypatch.setattr(werkzeug.test, "Client", no_http)
    status, body = DIRECT.run_meeting(_payload(env.root))
    assert status == 200 and body["job_id"] in summit_server.JOBS
    assert len(seen) == 1   # 调的就是 meeting_run.start


@pytest.mark.parametrize("case", ["空请求体", "没有条目", "id不合法", "字段类型不对", "原任务不在", "目录冲突", "名额满",
                                  "建日志失败", "线程起不来", "模型配置出错"])
def test_手机任务入口_直接调和走HTTP_返回一样(env, monkeypatch, case):
    body = _payload(env.root)
    patch = contextlib.nullcontext()
    if case == "空请求体":
        body = None
    elif case == "没有条目":
        body = {"entries": []}
    elif case == "id不合法":
        body = {"entries": [{"id": "a/b"}]}
    elif case == "字段类型不对":
        body = {"entries": "abc"}
    elif case == "原任务不在":
        body = _payload(env.root, from_job="没有")
    elif case == "目录冲突":
        meeting_run.start(_payload(env.root))
    elif case == "名额满":
        env.slots.try_acquire()
        env.slots.try_acquire()
    elif case == "建日志失败":
        patch = mock.patch.object(summit_server.os, "makedirs", side_effect=OSError("没权限"))
    elif case == "线程起不来":
        def boom(target, *args):
            env.slots.release()
            raise RuntimeError("线程起不来")
        monkeypatch.setattr(env.slots, "start", boom)
    elif case == "模型配置出错":
        # 真的 _resolve_llm_config 出错时用 jsonify：直接调没有请求上下文，要靠 resolve_llm 补的应用上下文
        body = _payload(env.root, backend="openai_compatible", api_key="")
    before =(dict(summit_server.JOBS), dict(summit_server.ACTIVE_OUTPUT_DIRS), env.slots.running)
    with patch:
        direct = DIRECT.run_meeting(body)
        after_direct = (dict(summit_server.JOBS), dict(summit_server.ACTIVE_OUTPUT_DIRS), env.slots.running)
        http = _via_http(body)
    assert direct == http and direct[0] >= 400
    assert after_direct == before, "拒绝了就不留痕"
    if case == "模型配置出错":
        assert direct == (400, {"error": "已选择第三方 OpenAI 兼容 API，但没有填写 API Key"})


def test_手机任务入口_成功时两条路返回的字段一样(env):
    direct = DIRECT.run_meeting(_payload(env.root, "节目A"))
    http = _via_http(_payload(env.root, "节目B"))
    assert direct[0] == http[0] == 200 and set(direct[1]) == set(http[1]) == {"job_id"}
    a, b = summit_server.JOBS[direct[1]["job_id"]], summit_server.JOBS[http[1]["job_id"]]
    skip = {"id", "summit_title", "created_at", "log_file", "output_key", "task_out_dir", "config"}
    assert {k: v for k, v in a.items() if k not in skip} == {k: v for k, v in b.items() if k not in skip}
    assert {k: v for k, v in a["config"].items() if k != "summit_title"} == \
        {k: v for k, v in b["config"].items() if k != "summit_title"}


def test_手机任务入口_调用方的请求和服务函数不共用对象(env):
    body = _payload(env.root)
    DIRECT.run_meeting(body)
    job = next(iter(summit_server.JOBS.values()))
    body["entries"][0]["title"] = "调用方后来改了"
    assert env.started[0][1][1]["entries"][0]["title"] == "e1"
    assert job["config"]["summit_title"] == "节目A"


# ---------------------------------------------------------------- C6 第 5 小批：查进度、读链接

@pytest.mark.parametrize("case", ["不在", "空记录", "在跑", "暂停中", "结束"])
def test_查进度_直接调和走HTTP_返回一样(env, case):
    job_id = "没有"
    if case == "空记录":
        job_id = "空"
        summit_server.JOBS[job_id] = {}
    elif case != "不在":
        job_id = meeting_run.start(_payload(env.root))["job_id"]
        job = summit_server.JOBS[job_id]
        job["log"].append("第一行")
        if case == "暂停中":
            job["paused"] = True
        elif case == "结束":
            job.update(done=True, result={"output_dir": "/x", "failed_entries": [("a", "b")]})
    direct = DIRECT.meeting_status(job_id)
    assert direct == HTTP.meeting_status(job_id)
    if case in ("不在", "空记录"):
        assert direct == (404, {"error": "任务不存在"})
    else:
        assert direct[0] == 200 and set(direct[1]) == {"log", "stage", "current", "total", "done", "error", "result",
                                                       "paused", "pause_after_current", "log_file"}
        assert direct[1]["paused"] is (case == "暂停中")


def test_查进度_返回副本_改了不影响任务表(env):
    job_id = meeting_run.start(_payload(env.root))["job_id"]
    st = meeting_run.status(job_id)
    st["log"].append("改过")
    assert "改过" not in summit_server.JOBS[job_id]["log"]
    with pytest.raises(ServiceError) as e:
        meeting_run.status("没有")
    assert e.value.kind == "not_found"


DISCOVER_CASES = ["空请求体", "没有链接", "链接是空白", "链接类型不对", "读不了", "成功", "成功带提醒"]


@pytest.mark.parametrize("case", DISCOVER_CASES)
def test_读链接_直接调和走HTTP_返回一样(env, monkeypatch, case):
    body = {"url": " https://youtu.be/abc "}
    if case == "空请求体":
        body = None
    elif case == "没有链接":
        body = {}
    elif case == "链接是空白":
        body = {"url": "  "}
    elif case == "链接类型不对":
        body = {"url": ["x"]}

    def fetch(url):
        if case == "读不了":
            raise RuntimeError("打不开这个链接")
        if case == "成功带提醒":
            from core import sources
            sources._private_address_warning("nas.local", "10.0.0.1")   # 抓取时遇到内网地址：进 warnings
            return {"entries": [{"id": "a"}], "skipped_untitled": 2}
        return {"entries": [{"id": "a"}], "summit_title": "节目"}
    monkeypatch.setattr(summit_server.pipeline, "fetch_playlist", fetch)
    direct = DIRECT.discover(body)
    assert direct == HTTP.discover(body)
    expect = {"空请求体": 400, "没有链接": 400, "链接是空白": 400, "链接类型不对": 400, "读不了": 400}.get(case, 200)
    assert direct[0] == expect
    if case == "读不了":
        assert direct[1] == {"error": "打不开这个链接"}
    if case == "没有链接":
        assert direct[1] == {"error": "请输入 YouTube 播放列表或视频链接"}
    if case == "成功":
        assert direct[1] == {"entries": [{"id": "a"}], "summit_title": "节目",
                             "source_url": "https://youtu.be/abc", "warnings": []}
    if case == "成功带提醒":
        assert len(direct[1]["warnings"]) == 2 and "nas.local" in direct[1]["warnings"][0]
        assert direct[1]["warnings"][1] == summit_server.pipeline.untitled_skip_note(2)


def test_读链接_没登记就调用_直接报错(env):
    with _unregistered():
        with pytest.raises(NotRegistered):
            meeting_run.discover({"url": "https://youtu.be/abc"})
        with pytest.raises(NotRegistered):
            DIRECT.discover({"url": "https://youtu.be/abc"})
