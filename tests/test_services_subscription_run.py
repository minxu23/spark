"""服务函数层（C6 第 2 小批）：订阅类任务 core/services/subscription_run。

- 路由的返回（状态码、内容、字段）同改前：「路由_」开头的用例只走 HTTP、期望写死，
  在 93edafb 的导出上跑过一样通过（新旧对照）；
- 手机任务的入口（core/services/direct.DIRECT）直接调这几个服务函数，(状态码, 内容) 跟走 HTTP 时一样，
  含各种拒绝、信息批量占目录冲突、简报条数上限；
- C6 第 5 小批：信息跟进的进度 track_status 也是服务函数，直接调和走路由一样；
- apps/summit 没登记实现时调用直接报 NotRegistered，不悄悄放行；
- core/services 不 import apps/。"""

import contextlib
import json
import os
import pathlib
import sys
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import spark  # noqa: E402  导入时 apps/summit 把实现登记进来
from core import jobs, subscriptions_store  # noqa: E402
from core.services.direct import DIRECT  # noqa: E402
from tests.http_services import via_http  # noqa: E402

summit_server = spark.summit_server
tracking = summit_server.tracking
ROOT = pathlib.Path(__file__).resolve().parent.parent

EPISODES = [{"id": f"e{i}", "title": f"第{i}期", "url": f"https://x/e{i}", "source_type": "rss",
             "duration": 0, "publish_date": f"2026-01-0{i}"} for i in (1, 2, 3)]


@pytest.fixture
def env(monkeypatch, tmp_path):
    """订阅存储在临时目录；名额 2 个、不起后台线程（start 只记下来）；任务表、占的目录从空开始；
    抓单集列表换成假的，不联网。"""
    monkeypatch.setattr(subscriptions_store, "STORE_PATH", str(tmp_path / "subs.json"))
    slots = jobs.JobSlots(2)
    started = []
    monkeypatch.setattr(slots, "start", lambda target, *args: started.append((target, args)))
    monkeypatch.setattr(summit_server, "HEAVY_JOBS", slots)
    # 笔记库变了的通知（vault_events）：conftest 默认不分发
    feed = {"entries": [dict(e) for e in EPISODES]}
    monkeypatch.setattr(tracking, "podcast_entries", lambda sub: json.loads(json.dumps(feed)))
    monkeypatch.setattr(tracking, "list_entries", lambda sub, recent=0: json.loads(json.dumps(feed)))
    out = tmp_path / "out"
    out.mkdir()
    with contextlib.ExitStack() as stack:
        for table in (summit_server.JOBS, summit_server.TRACK_JOBS, summit_server.ACTIVE_OUTPUT_DIRS):
            stack.enter_context(mock.patch.dict(table, {}, clear=True))
        yield SimpleNamespace(slots=slots, started=started, root=str(out), feed=feed)


def _podcast(env, name="节目A", url=None):
    return subscriptions_store.add(url=url or f"https://feed/{name}", name=name, category="测试",
                                   output_dir=env.root, source_type="rss", kind="podcast")


def _track(env, name="博客A"):
    return subscriptions_store.add(url=f"https://blog/{name}", name=name, category="测试",
                                   output_dir=env.root, source_type="rss", kind="track")


def _track_body(*subs, ids=("e1",), **extra):
    return {"selections": [{"sub_id": s["id"], "entry_ids": list(ids)} for s in subs], "api_key": "k",
            "backend": "api", **extra}


def _state(env):
    """拒绝了就不该变的那些：任务表、占的目录、名额。"""
    return (dict(summit_server.JOBS), dict(summit_server.TRACK_JOBS), dict(summit_server.ACTIVE_OUTPUT_DIRS),
            env.slots.running)


def _thread_fails(monkeypatch, slots):
    def boom(target, *args):
        slots.release()   # 同 JobSlots.start：线程起不来时自己归还名额
        raise RuntimeError("线程起不来")
    monkeypatch.setattr(slots, "start", boom)


def _client():
    return summit_server.app.test_client()


# ================================================================ 路由：返回同改前（只走 HTTP，期望写死）

def test_路由_订阅列表_按种类_播客带主持人(env):
    p, t = _podcast(env), _track(env)
    r = _client().get("/api/subscriptions?kind=podcast")
    assert r.status_code == 200 and [it["id"] for it in r.get_json()] == [p["id"]]
    assert r.get_json()[0]["host_name"] == ""
    r = _client().get("/api/subscriptions?kind=track")
    assert r.status_code == 200 and r.get_json() == [t]
    # 不带 kind 当信息跟进
    assert _client().get("/api/subscriptions").get_json() == [t]


def test_路由_订阅存储坏了回500和那句话(env):
    with open(subscriptions_store.STORE_PATH, "w", encoding="utf-8") as f:
        f.write("{坏的")
    for r in (_client().get("/api/subscriptions?kind=podcast"), _client().post("/api/subscriptions/x/check"),
              _client().post("/api/subscriptions/x/update", json={}), _client().post("/api/track/run", json=_track_body())):
        assert r.status_code == 500 and r.get_json()["error"].startswith("订阅列表文件读不出来")


def test_路由_检查订阅(env, monkeypatch):
    sub = _podcast(env)
    seen = []
    monkeypatch.setattr(tracking, "check", lambda item, **kw: seen.append(kw) or {"id": item["id"], "new_entries": []})
    r = _client().post("/api/subscriptions/没有/check", json={})
    assert (r.status_code, r.get_json()) == (404, {"error": "没有这条订阅"})
    assert _client().post(f"/api/subscriptions/{sub['id']}/check", json={}).get_json() == {"id": sub["id"], "new_entries": []}
    _client().post(f"/api/subscriptions/{sub['id']}/check")                       # 没有请求体也行
    _client().post(f"/api/subscriptions/{sub['id']}/check", json={"fresh": True})
    _client().post(f"/api/subscriptions/{sub['id']}/check", json=["fresh"])       # 别的形状当没带
    assert [kw["fresh"] for kw in seen] == [False, False, True, False]
    assert all(kw["folder_busy"] is summit_server._active_job_for_dir for kw in seen)


def test_路由_播客更新_各种拒绝(env, monkeypatch):
    sub, t = _podcast(env), _track(env)
    c = _client()
    cases = [
        ("/api/subscriptions/没有/update", {}, 404, {"error": "没有这条订阅"}),
        (f"/api/subscriptions/{t['id']}/update", {}, 400, {"error": "只有播客的订阅能这样更新"}),
        (f"/api/subscriptions/{sub['id']}/update", {"entry_ids": "e1"}, 400, {"error": "entry_ids 应该是一个列表"}),
        (f"/api/subscriptions/{sub['id']}/update", {"entry_ids": ["不在"]}, 400,
         {"error": "没有需要处理的新单集（可能刚被处理过，重新检查一下）"}),
    ]
    for path, body, status, expect in cases:
        r = c.post(path, json=body)
        assert (r.status_code, r.get_json()) == (status, expect), path
    r = c.post(f"/api/subscriptions/{sub['id']}/update", json=[1])
    assert r.status_code == 400 and r.get_json()["error"].startswith("请求参数格式不对：AttributeError")

    monkeypatch.setattr(tracking, "podcast_entries", mock.Mock(side_effect=RuntimeError("打不开")))
    r = c.post(f"/api/subscriptions/{sub['id']}/update", json={"api_key": "k"})
    assert (r.status_code, r.get_json()) == (400, {"error": "读取节目单集列表失败：打不开"})

    bad = os.path.join(env.root, subscriptions_store.TRACK_DIRNAME)
    subscriptions_store.update(sub["id"], {"folder": bad})
    r = c.post(f"/api/subscriptions/{sub['id']}/update", json={"api_key": "k"})
    assert r.status_code == 400
    assert r.get_json() == {"error": f"「{subscriptions_store.TRACK_DIRNAME}」是「信息」订阅用的文件夹，节目换个名字吧（在订阅管理里改一下文件夹）"}
    assert summit_server.JOBS == {} and env.slots.running == 0


def test_路由_播客更新_成功_同目录冲突409_名额满429(env):
    sub, sub2 = _podcast(env), _podcast(env, "节目B")
    c = _client()
    r = c.post(f"/api/subscriptions/{sub['id']}/update", json={"api_key": "k", "backend": "api"})
    assert r.status_code == 200
    body = r.get_json()
    assert set(body) == {"job_id", "count", "sub_id", "summit_title", "output_dir"}
    assert (body["count"], body["sub_id"], body["summit_title"], body["output_dir"]) == \
        (3, sub["id"], os.path.basename(sub["folder"]), os.path.dirname(sub["folder"]))
    job = summit_server.JOBS[body["job_id"]]
    assert job["content_type"] == "series" and job["total"] == 3
    # 交给会议任务时按源里原来的顺序
    assert [e["id"] for e in env.started[0][1][1]["entries"]] == ["e1", "e2", "e3"]
    r = c.post(f"/api/subscriptions/{sub['id']}/update", json={"api_key": "k"})
    assert r.status_code == 409
    assert r.get_json() == {"error": "同一输出目录已有任务正在运行，请等待其完成或停止后再试", "active_job_id": body["job_id"]}
    env.slots.try_acquire()
    r = c.post(f"/api/subscriptions/{sub2['id']}/update", json={"api_key": "k"})
    assert (r.status_code, r.get_json()) == (429, {"error": "已经有 2 个任务在跑，等其中一个结束再开始"})


def test_路由_信息批量_拒绝和冲突(env, monkeypatch):
    a, b = _track(env), _track(env, "博客B")
    p = _podcast(env)
    c = _client()
    for body in ({}, {"selections": [{"sub_id": "没有", "entry_ids": ["e1"]}], "api_key": "k"},
                 _track_body(a, ids=()), _track_body(p)):
        r = c.post("/api/track/run", json=body)
        assert (r.status_code, r.get_json()) == (400, {"error": "没有勾选任何内容"}), body
    r = c.post("/api/track/run", json=_track_body(a, backend="openai_compatible", api_key=""))
    assert (r.status_code, r.get_json()) == (400, {"error": "已选择第三方 OpenAI 兼容 API，但没有填写 API Key"})
    r = c.post("/api/track/run", json={"selections": ["x"], "api_key": "k"})
    assert r.status_code == 400 and r.get_json()["error"].startswith("请求参数格式不对：AttributeError")

    r = c.post("/api/track/run", json=_track_body(a))
    assert r.status_code == 200 and set(r.get_json()) == {"job_id"}
    first = r.get_json()["job_id"]
    # 一批里只要有一个文件夹被占：409，占着的是信息跟进就带它的 id
    r = c.post("/api/track/run", json=_track_body(b, a))
    assert (r.status_code, r.get_json()) == (409, {"error": "有订阅的文件夹正被另一个任务使用，等它结束后再试",
                                                   "active_track_job_id": first})
    # 占着的是别的任务（会议任务、导入目录）：active_track_job_id 是 null
    summit_server.ACTIVE_OUTPUT_DIRS[os.path.normcase(os.path.realpath(b["folder"]))] = "sync:别的"
    r = c.post("/api/track/run", json=_track_body(b))
    assert (r.status_code, r.get_json()) == (409, {"error": "有订阅的文件夹正被另一个任务使用，等它结束后再试",
                                                   "active_track_job_id": None})
    del summit_server.ACTIVE_OUTPUT_DIRS[os.path.normcase(os.path.realpath(b["folder"]))]
    env.slots.try_acquire()
    r = c.post("/api/track/run", json=_track_body(b))
    assert (r.status_code, r.get_json()) == (429, {"error": "已经有 2 个任务在跑，等其中一个结束再开始"})
    assert set(summit_server.TRACK_JOBS) == {first}

    env.slots.release()
    _thread_fails(monkeypatch, env.slots)
    r = c.post("/api/track/run", json=_track_body(b))
    assert (r.status_code, r.get_json()) == (500, {"error": "无法启动后台任务：线程起不来"})
    assert set(summit_server.TRACK_JOBS) == {first}


def test_路由_信息批量_条数上限_任务记录(env, monkeypatch):
    monkeypatch.setattr(summit_server, "MAX_TRACK_ITEMS_PER_JOB", 2)
    a, b = _track(env), _track(env, "博客B")
    r = _client().post("/api/track/run", json=_track_body(a, b, ids=("e1", "e2", "e1")))
    job = summit_server.TRACK_JOBS[r.get_json()["job_id"]]
    assert job["total"] == 4 and job["brief"] is True
    assert job["selections"] == [{"sub_id": a["id"], "entry_ids": ["e1", "e2"]},
                                 {"sub_id": b["id"], "entry_ids": ["e1", "e2"]}]
    assert job["log"] == ["这次勾了 4 条，会一条条接着处理，要跑很久；可以随时点「停止」，已处理的都已保存，没处理的下次还能勾。"
                          "简报只用发表时间最近的 2 篇。"]
    assert summit_server.ACTIVE_OUTPUT_DIRS == {os.path.normcase(os.path.realpath(s["folder"])): r.get_json()["job_id"]
                                                for s in (a, b)}
    # 不出简报：不说简报那句；没超过上限：不写日志
    r = _client().post("/api/track/run", json=_track_body(_track(env, "博客C"), ids=("e1", "e2", "e3"), brief=False))
    assert summit_server.TRACK_JOBS[r.get_json()["job_id"]]["log"] == [
        "这次勾了 3 条，会一条条接着处理，要跑很久；可以随时点「停止」，已处理的都已保存，没处理的下次还能勾。"]
    env.slots.release()   # 名额只有 2 个
    r = _client().post("/api/track/run", json=_track_body(_track(env, "博客D"), ids=("e1", "e2")))
    assert summit_server.TRACK_JOBS[r.get_json()["job_id"]]["log"] == []


def test_路由_信息批量_后台线程用的参数(env, monkeypatch):
    monkeypatch.setattr(summit_server, "MAX_TRACK_ITEMS_PER_JOB", 7)
    a = _track(env)
    seen = {}
    monkeypatch.setattr(tracking, "run_batch", lambda selections, **kw: seen.update(kw, selections=selections) or {"processed": 1})
    r = _client().post("/api/track/run", json=_track_body(a, overall_model=" m2 ", summary_length="long",
                                                          max_transcript_chars=123, output_dir=env.root))
    job_id = r.get_json()["job_id"]
    target, args = env.started[0]
    target(*args)
    assert seen["brief_model"] == "m2" and seen["summary_length"] == "long" and seen["max_chars"] == 123
    assert seen["brief_limit"] == 7 and seen["make_brief"] is True and seen["output_dir"] == os.path.realpath(env.root)
    from core import series_fold
    assert seen["after_sub"] is series_fold.after_batch   # 写入新文章后认系列、自动折叠
    assert [(s["id"], ids) for s, ids in seen["selections"]] == [(a["id"], ["e1"])]
    job = summit_server.TRACK_JOBS[job_id]
    assert job["done"] is True and job["result"] == {"processed": 1} and summit_server.ACTIVE_OUTPUT_DIRS == {}
    # overall_model 形状不对：不回 400，这批在后台算意外出错（同改前）
    r = _client().post("/api/track/run", json=_track_body(a, overall_model=["x"]))
    assert r.status_code == 200
    target, args = env.started[1]
    target(*args)
    job = summit_server.TRACK_JOBS[r.get_json()["job_id"]]
    assert job["done"] is True and job["error"].startswith("意外错误：") and summit_server.ACTIVE_OUTPUT_DIRS == {}


# ================================================================ 直接调服务函数

def test_直接调_拒绝时抛ServiceError_kind对(env):
    from core.errors import ServiceError
    from core.services import subscription_run
    sub = _podcast(env)
    with pytest.raises(ServiceError) as e:
        subscription_run.update_podcast("没有", {})
    assert (e.value.kind, e.value.body()) == ("not_found", {"error": "没有这条订阅"})
    with pytest.raises(ServiceError) as e:
        subscription_run.check("没有")
    assert e.value.kind == "not_found"
    with pytest.raises(ServiceError) as e:
        subscription_run.track_run({"api_key": "k"})
    assert (e.value.kind, e.value.message) == ("invalid", "没有勾选任何内容")
    out = subscription_run.update_podcast(sub["id"], {"api_key": "k"})
    with pytest.raises(ServiceError) as e:
        subscription_run.update_podcast(sub["id"], {"api_key": "k"})
    assert e.value.kind == "conflict" and e.value.extra == {"active_job_id": out["job_id"]}
    a = _track(env)
    first = subscription_run.track_run(_track_body(a))["job_id"]
    with pytest.raises(ServiceError) as e:
        subscription_run.track_run(_track_body(a))
    assert e.value.kind == "conflict" and e.value.extra == {"active_track_job_id": first}
    assert subscription_run.list_subscriptions("podcast")[0]["id"] == sub["id"]


# ================================================================ 登记接口

@contextlib.contextmanager
def _unregistered():
    from core.services import subscription_run
    impl = subscription_run.HOST.unregister()
    try:
        yield impl
    finally:
        subscription_run.HOST.register(impl)


def test_没登记就调用_直接报错_不留痕(env):
    from core.errors import NotRegistered
    from core.services import subscription_run
    sub, a = _podcast(env), _track(env)
    before = _state(env)
    with _unregistered() as impl:
        assert impl is not None, "apps/summit 导入时应当已经登记"
        for call in (lambda: subscription_run.list_subscriptions("podcast"),
                     lambda: subscription_run.check(sub["id"], {}),
                     lambda: subscription_run.update_podcast(sub["id"], {"api_key": "k"}),
                     lambda: subscription_run.track_run(_track_body(a))):
            with pytest.raises(NotRegistered, match="apps/summit"):
                call()
        # 手机任务那条路也不吞掉
        for call in (lambda: DIRECT.subscriptions("podcast"),
                     lambda: DIRECT.check_subscription(sub["id"], {}),
                     lambda: DIRECT.update_podcast(sub["id"], {"api_key": "k"}),
                     lambda: DIRECT.track_run(_track_body(a))):
            with pytest.raises(NotRegistered):
                call()
    assert _state(env) == before and env.started == []
    assert set(subscription_run.track_run(_track_body(a))) == {"job_id"}   # 登记回来就好了


def test_core_services_subscription_run不导入apps():
    from tests.test_services_meeting_run import _apps_imports
    f = ROOT / "core" / "services" / "subscription_run.py"
    assert f.exists() and _apps_imports(f) == []


# ================================================================ 手机任务：入口直接调服务函数

_via_http = via_http


def test_手机任务入口_这几条路不模拟HTTP(env, monkeypatch):
    sub, a = _podcast(env), _track(env)
    monkeypatch.setattr(tracking, "check", lambda item, **kw: {"id": item["id"]})
    import werkzeug.test

    def no_http(*a, **kw):
        raise AssertionError("不该再模拟 HTTP 请求")
    monkeypatch.setattr(werkzeug.test, "Client", no_http)
    for kind in ("podcast", "track"):
        status, items = DIRECT.subscriptions(kind)
        assert status == 200 and len(items) == 1
    assert DIRECT.check_subscription(sub["id"], {}) == (200, {"id": sub["id"]})
    status, body = DIRECT.update_podcast(sub["id"], {"api_key": "k"})
    assert status == 200 and body["job_id"] in summit_server.JOBS
    status, body = DIRECT.track_run(_track_body(a))
    assert status == 200 and body["job_id"] in summit_server.TRACK_JOBS
    status, body = DIRECT.track_status(body["job_id"])
    assert status == 200 and body["done"] is False


LIST_CASES = ["podcast", "track", "不带kind", "kind空", "kind重复", "存储坏了"]


@pytest.mark.parametrize("case", LIST_CASES)
def test_手机任务入口_订阅列表_直接调和走HTTP_返回一样(env, case):
    _podcast(env), _track(env)
    path = {"podcast": "/summit/api/subscriptions?kind=podcast", "track": "/summit/api/subscriptions?kind=track",
            "不带kind": "/summit/api/subscriptions", "kind空": "/summit/api/subscriptions?kind=",
            "kind重复": "/summit/api/subscriptions?kind=podcast&kind=track",
            "存储坏了": "/summit/api/subscriptions?kind=podcast"}[case]
    # 路由按 request.args.get 取 kind：同名参数取第一个，空值也算，没有是 None
    kind = {"track": "track", "不带kind": None, "kind空": ""}.get(case, "podcast")
    if case == "存储坏了":
        with open(subscriptions_store.STORE_PATH, "w", encoding="utf-8") as f:
            f.write("[1,")
    direct = DIRECT.subscriptions(kind)
    assert direct == _via_http("GET", path, None)
    assert direct[0] == (500 if case == "存储坏了" else 200)


CHECK_CASES = ["没有这条", "空请求体", "空对象", "fresh", "别的形状", "检查出错", "存储坏了"]


@pytest.mark.parametrize("case", CHECK_CASES)
def test_手机任务入口_检查订阅_直接调和走HTTP_返回一样(env, monkeypatch, case):
    sub = _podcast(env)
    monkeypatch.setattr(tracking, "check", lambda item, **kw: {"id": item["id"], "fresh": kw["fresh"]})
    sub_id, body = sub["id"], {}
    if case == "没有这条":
        sub_id = "没有"
    elif case == "空请求体":
        body = None
    elif case == "fresh":
        body = {"fresh": True}
    elif case == "别的形状":
        body = ["fresh"]
    elif case == "检查出错":
        monkeypatch.setattr(tracking, "check", mock.Mock(side_effect=KeyError("x")))
    elif case == "存储坏了":
        with open(subscriptions_store.STORE_PATH, "w", encoding="utf-8") as f:
            f.write("{")
    direct = DIRECT.check_subscription(sub_id, body)
    assert direct == _via_http("POST", f"/summit/api/subscriptions/{sub_id}/check", body)
    expect = {"没有这条": 404, "检查出错": 500, "存储坏了": 500}.get(case, 200)
    assert direct[0] == expect
    if case == "fresh":
        assert direct[1]["fresh"] is True


UPDATE_CASES = ["没有这条", "不是播客", "entry_ids不是列表", "文件夹不能用", "单集列表读不出", "没有新单集",
                "空请求体", "字段类型不对", "目录冲突", "名额满", "线程起不来", "模型配置出错", "处理记录坏了"]


@pytest.mark.parametrize("case", UPDATE_CASES)
def test_手机任务入口_播客更新_直接调和走HTTP_返回一样(env, monkeypatch, case):
    sub, t = _podcast(env), _track(env)
    sub_id, body = sub["id"], {"api_key": "k", "backend": "api"}
    if case == "没有这条":
        sub_id = "没有"
    elif case == "不是播客":
        sub_id = t["id"]
    elif case == "entry_ids不是列表":
        body["entry_ids"] = "e1"
    elif case == "文件夹不能用":
        subscriptions_store.update(sub_id, {"folder": os.path.join(env.root, subscriptions_store.TRACK_DIRNAME)})
    elif case == "单集列表读不出":
        monkeypatch.setattr(tracking, "podcast_entries", mock.Mock(side_effect=RuntimeError("打不开")))
    elif case == "没有新单集":
        body["entry_ids"] = ["不在"]
    elif case == "空请求体":
        body = None
    elif case == "字段类型不对":
        body = [1]
    elif case == "目录冲突":
        DIRECT.update_podcast(sub_id, dict(body))
    elif case == "名额满":
        env.slots.try_acquire()
        env.slots.try_acquire()
    elif case == "线程起不来":
        _thread_fails(monkeypatch, env.slots)
    elif case == "模型配置出错":
        body = {"backend": "openai_compatible", "api_key": ""}
    elif case == "处理记录坏了":
        os.makedirs(sub["folder"], exist_ok=True)
        with open(os.path.join(sub["folder"], ".manifest.json"), "w", encoding="utf-8") as f:
            f.write("{坏")
    path = f"/summit/api/subscriptions/{sub_id}/update"
    before = _state(env)
    direct = DIRECT.update_podcast(sub_id, body)
    assert _state(env) == before, "拒绝了就不留痕"
    http = _via_http("POST", path, body)
    assert direct == http and direct[0] >= 400
    expect_status = {"没有这条": 404, "目录冲突": 409, "名额满": 429, "线程起不来": 500}.get(case, 400)
    assert direct[0] == expect_status
    if case == "目录冲突":
        assert set(direct[1]) == {"error", "active_job_id"}


def test_手机任务入口_播客更新_成功时两条路返回的字段一样(env):
    a, b = _podcast(env, "节目A"), _podcast(env, "节目B")
    body = {"api_key": "k", "entry_ids": ["e2", "e1"], "summary_length": "long", "speech_lang_mode": "zh"}
    direct = DIRECT.update_podcast(a["id"], body)
    http = _via_http("POST", f"/summit/api/subscriptions/{b['id']}/update", body)
    assert direct[0] == http[0] == 200 and set(direct[1]) == set(http[1])
    assert direct[1]["count"] == http[1]["count"] == 2
    ja, jb = summit_server.JOBS[direct[1]["job_id"]], summit_server.JOBS[http[1]["job_id"]]
    skip = {"id", "summit_title", "created_at", "log_file", "output_key", "task_out_dir", "config"}
    assert {k: v for k, v in ja.items() if k not in skip} == {k: v for k, v in jb.items() if k not in skip}
    diff = {"summit_title", "source_url", "index_title"}
    assert {k: v for k, v in ja["config"].items() if k not in diff} == \
        {k: v for k, v in jb["config"].items() if k not in diff}
    assert ja["config"]["summary_length"] == "long" and ja["config"]["speech_lang_mode"] == "zh"


TRACK_CASES = ["没勾选", "订阅不在", "播客订阅不算", "空请求体", "字段类型不对", "模型配置出错",
               "占目录冲突_信息跟进", "占目录冲突_别的任务", "一批里部分冲突", "名额满", "线程起不来", "存储坏了"]


@pytest.mark.parametrize("case", TRACK_CASES)
def test_手机任务入口_信息批量_直接调和走HTTP_返回一样(env, monkeypatch, case):
    a, b, p = _track(env), _track(env, "博客B"), _podcast(env)
    body = _track_body(a)
    if case == "没勾选":
        body = {"api_key": "k"}
    elif case == "订阅不在":
        body = {"selections": [{"sub_id": "没有", "entry_ids": ["e1"]}], "api_key": "k"}
    elif case == "播客订阅不算":
        body = _track_body(p)
    elif case == "空请求体":
        body = None
    elif case == "字段类型不对":
        body = {"selections": ["x"], "api_key": "k"}
    elif case == "模型配置出错":
        body = _track_body(a, backend="openai_compatible", api_key="")
    elif case == "占目录冲突_信息跟进":
        DIRECT.track_run(_track_body(a))
    elif case == "占目录冲突_别的任务":
        summit_server.ACTIVE_OUTPUT_DIRS[os.path.normcase(os.path.realpath(a["folder"]))] = "sync:x"
    elif case == "一批里部分冲突":
        DIRECT.track_run(_track_body(b))
        body = _track_body(a, b)
    elif case == "名额满":
        env.slots.try_acquire()
        env.slots.try_acquire()
    elif case == "线程起不来":
        _thread_fails(monkeypatch, env.slots)
    elif case == "存储坏了":
        with open(subscriptions_store.STORE_PATH, "w", encoding="utf-8") as f:
            f.write("{")
    before = _state(env)
    direct = DIRECT.track_run(body)
    assert _state(env) == before, "拒绝了就不留痕"
    http = _via_http("POST", "/summit/api/track/run", body)
    assert direct == http and direct[0] >= 400
    expect = {"占目录冲突_信息跟进": 409, "占目录冲突_别的任务": 409, "一批里部分冲突": 409, "名额满": 429,
              "线程起不来": 500, "存储坏了": 500}.get(case, 400)
    assert direct[0] == expect
    if case in ("占目录冲突_信息跟进", "一批里部分冲突"):
        assert direct[1]["active_track_job_id"] in summit_server.TRACK_JOBS
    if case == "占目录冲突_别的任务":
        assert direct[1]["active_track_job_id"] is None


@pytest.mark.parametrize("brief", [True, False])
def test_手机任务入口_信息批量_条数上限_两条路的任务记录一样(env, monkeypatch, brief):
    monkeypatch.setattr(summit_server, "MAX_TRACK_ITEMS_PER_JOB", 1)
    a, b = _track(env), _track(env, "博客B")
    extra = {} if brief else {"brief": False}
    direct = DIRECT.track_run(_track_body(a, ids=("e1", "e2"), **extra))
    http = _via_http("POST", "/summit/api/track/run", _track_body(b, ids=("e1", "e2"), **extra))
    assert direct[0] == http[0] == 200 and set(direct[1]) == set(http[1]) == {"job_id"}
    ja, jb = summit_server.TRACK_JOBS[direct[1]["job_id"]], summit_server.TRACK_JOBS[http[1]["job_id"]]
    skip = {"created_at", "selections"}
    assert {k: v for k, v in ja.items() if k not in skip} == {k: v for k, v in jb.items() if k not in skip}
    assert len(ja["log"]) == 1 and ("简报只用发表时间最近的 1 篇。" in ja["log"][0]) is brief
    # 后台线程拿到的简报上限也一样
    seen = []
    monkeypatch.setattr(tracking, "run_batch", lambda selections, **kw: seen.append(kw["brief_limit"]) or {})
    for target, args in env.started:
        target(*args)
    assert seen == [1, 1]


def test_手机任务入口_调用方的请求和服务函数不共用对象(env):
    a = _track(env)
    body = _track_body(a, ids=("e1",))
    status, out = DIRECT.track_run(body)
    body["selections"][0]["entry_ids"].append("e9")
    assert summit_server.TRACK_JOBS[out["job_id"]]["selections"][0]["entry_ids"] == ["e1"]


# ================================================================ C6 第 5 小批：信息跟进的进度

@pytest.mark.parametrize("case", ["不在", "空记录", "在跑", "暂停中", "结束", "缺字段"])
def test_信息跟进进度_直接调和走HTTP_返回一样(env, case):
    a = _track(env)
    job_id = "没有"
    if case == "空记录":
        job_id = "空"
        summit_server.TRACK_JOBS[job_id] = {}
    elif case != "不在":
        job_id = DIRECT.track_run(_track_body(a))[1]["job_id"]
        job = summit_server.TRACK_JOBS[job_id]
        if case == "暂停中":
            job["paused"] = True
        elif case == "结束":
            job.update(done=True, result={"warnings": ["译文没译全"]})
        elif case == "缺字段":
            del job["selections"]
    direct = DIRECT.track_status(job_id)
    assert direct == _via_http("GET", f"/summit/api/track/status/{job_id}", None)
    if case in ("不在", "空记录"):
        assert direct == (404, {"error": "任务不存在（服务可能重启过）"})
    elif case == "缺字段":
        assert direct == (500, None)
    else:
        assert direct[0] == 200 and direct[1]["paused"] is (case == "暂停中")
        assert set(direct[1]) == {"log", "stage", "current", "total", "done", "error", "result", "stop_requested",
                                  "selections", "brief", "paused"}
