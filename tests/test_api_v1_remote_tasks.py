"""/api/v1/tasks 的手机组合任务和转写批次（阶段 E3）。约定见 docs/api-v1.md「手机组合任务、转写批次（E3）」。

- 组合任务（link、check、report、image_cleanup）在 core/services/remote_run 里跑，执行用 core/remote_tasks.Runner；
  子任务的服务函数换成假的（FakeServices），不起真任务、不连网、不调模型；
- 白名单、越界路径、进度查询、名额满（Busy）、暂停/续跑/取消、幂等重放；
- transcribe：提交、语音识别没配好时的错误、详情、取消、等转写的条数。
临时笔记库，不碰真实笔记库和 ~/.spark。
"""

import contextlib
import json
import os
import sys
import threading
import time
import uuid
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import spark  # noqa: E402  导入时各模块把自己的任务类型、服务函数的实现登记上
from core import cable_sync, cleanup, jobs  # noqa: E402
from core.api_v1 import app as api_app, task_params, tasks  # noqa: E402
from core.services import job_control, remote_run, transcribe_run  # noqa: E402
from core.services.direct import DirectServices  # noqa: E402

HOST = {"Host": "127.0.0.1:8760"}
V = {api_app.CLIENT_VERSION_HEADER: str(api_app.MIN_CLIENT_VERSION)}
summit_server = spark.summit_server
notes_server = spark.notes_server


def _w(key=None):
    return {**HOST, **V, "Idempotency-Key": key or uuid.uuid4().hex}


def _err(resp):
    body = resp.get_json()
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message"}, body
    return body["error"]["code"], body["error"]["message"]


class FakeServices:
    """假的服务函数入口：方法名同 DirectServices。answers 的键是方法名或 (方法名, 第一个参数)，
    值是 (状态码, 内容)、或返回它的函数；列表就按调用次数依次取（取完用最后一个）。"""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []
        self._n: dict = {}

    def __getattr__(self, name):
        if name.startswith("_") or not callable(getattr(DirectServices, name, None)):
            raise AttributeError(name)

        def call(*args):
            self.calls.append((name, args))
            for key in ((name, args[0]) if args and isinstance(args[0], str) else None, name):
                if key in self.answers:
                    ans = self.answers[key]
                    if isinstance(ans, list):
                        i = self._n.get(key, 0)
                        self._n[key] = i + 1
                        ans = ans[min(i, len(ans) - 1)]
                    return ans() if callable(ans) else ans
            return 404, {"error": "没有这个接口"}
        return call

    def names(self):
        return [n for n, _ in self.calls]


@pytest.fixture
def vault(tmp_path, monkeypatch):
    v = tmp_path / "vault"
    show = v / "Spark" / "Dwarkesh"
    show.mkdir(parents=True)
    (show / ".manifest.json").write_text(json.dumps({"content_type": "series", "source_url": "https://feed"}))
    (v / "Spark" / "attachments").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (v / "Spark" / "out").symlink_to(outside, target_is_directory=True)
    monkeypatch.setenv("SPARK_VAULT", str(v))
    return v


@pytest.fixture
def env(vault, monkeypatch):
    """组合任务表、会议任务表清空；后台睡眠很短；名额从空开始。"""
    monkeypatch.setattr(remote_run, "SLEEP", lambda s: time.sleep(0.005))
    monkeypatch.setattr(remote_run, "BUSY_RETRY_SECONDS", 3)
    slots = jobs.JobSlots(2)
    nslots = jobs.JobSlots(3)
    monkeypatch.setattr(summit_server, "HEAVY_JOBS", slots)
    monkeypatch.setattr(notes_server, "HEAVY_JOBS", nslots)
    with contextlib.ExitStack() as stack:
        for table in (remote_run._JOBS, summit_server.JOBS, summit_server.TRACK_JOBS,
                      summit_server.TRANSCRIBE_JOBS, notes_server.JOBS):
            stack.enter_context(mock.patch.dict(table, {}, clear=True))
        yield SimpleNamespace(vault=vault, slots=slots, nslots=nslots)


@pytest.fixture
def v1():
    return api_app.create_app(api_app.LOCAL).test_client()


def _use(monkeypatch, answers):
    fake = FakeServices(answers)
    monkeypatch.setattr(remote_run, "_runner_services", lambda: fake)
    return fake


def _wait_done(job_id, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        rec = jobs.REGISTRY.handle("remote", job_id).snapshot() or {}
        if rec.get("done"):
            return rec
        time.sleep(0.01)
    raise AssertionError(f"组合任务没结束：{jobs.REGISTRY.handle('remote', job_id).snapshot()}")


def _wait(cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("等不到")


def _submit(v1, kind, params, key=None):
    return v1.post("/tasks", json={"kind": kind, "params": params}, headers=_w(key))


LINK = {"url": "https://youtu.be/abc", "dest": {"kind": "show", "folder": "Dwarkesh"}, "summary_length": "short"}
LINK_OK = {
    "discover": (200, {"entries": [{"id": "e1"}, {"id": "e2"}], "summit_title": "T"}),
    "run_meeting": (200, {"job_id": "m1"}),
    ("meeting_status", "m1"): (200, {"done": True, "result": {"output_dir": "", "failed_entries": []}}),
}


# ---------------------------------------------------------------- 提交、执行、进度

def test_link_只排进转写队列_完成文字写明没有字幕(env, v1, monkeypatch):
    res = {"output_dir": "", "failed_entries": [], "waiting_entries": [{"id": "e1"}]}
    _use(monkeypatch, {**LINK_OK, "discover": (200, {"entries": [{"id": "e1"}], "summit_title": "T"}),
                       ("meeting_status", "m1"): (200, {"done": True, "result": res})})
    rec = _wait_done(_submit(v1, "link", LINK).get_json()["id"])
    assert rec["state"] == "done" and "1 条没有字幕，已排进转写队列" in rec["text"], rec
    assert "处理完" not in rec["text"], rec


def test_link_部分排进转写队列_完成文字两样都写(env, v1, monkeypatch):
    res = {"output_dir": "", "failed_entries": [], "waiting_entries": [{"id": "e2"}]}
    _use(monkeypatch, {**LINK_OK, ("meeting_status", "m1"): (200, {"done": True, "result": res})})
    rec = _wait_done(_submit(v1, "link", LINK).get_json()["id"])
    assert "处理完 1 条" in rec["text"] and "1 条没有字幕，已排进转写队列" in rec["text"], rec


def test_link_提交_走Runner_进度字段同数据线(env, v1, monkeypatch):
    fake = _use(monkeypatch, LINK_OK)
    r = _submit(v1, "link", LINK)
    assert r.status_code == 202, r.get_data(as_text=True)
    got = r.get_json()
    assert got["kind"] == "remote" and r.headers["Location"] == f"/tasks/remote/{got['id']}"
    rec = _wait_done(got["id"])
    assert rec["state"] == "done" and rec["text"].startswith("完成：处理完 2 条"), rec
    assert fake.names() == ["discover", "run_meeting", "meeting_status"]
    payload = fake.calls[1][1][0]
    assert payload["summit_title"] == "Dwarkesh" and payload["summary_length"] == "short"
    assert payload["output_dir"] == os.path.join(str(env.vault), "Spark"), "放进已有文件夹"
    d = v1.get(f"/tasks/remote/{got['id']}", headers=HOST).get_json()
    assert set(d["progress"]) == set(cable_sync.PROGRESS_KEYS) | {"child"}
    assert d["progress"]["child"] == {"kind": "summit", "id": "m1"}
    assert d["progress"]["title"] == "处理链接：https://youtu.be/abc"
    assert d["done"] is True and d["stage"] == "done"
    assert str(env.vault) not in json.dumps(d, ensure_ascii=False)
    listed = v1.get("/tasks", headers=HOST).get_json()["tasks"]
    assert any(t["kind"] == "remote" and t["id"] == got["id"] for t in listed)


def test_check_提交_播客和信息跟进(env, v1, monkeypatch):
    fake = _use(monkeypatch, {
        ("subscriptions", "podcast"): (200, [{"id": "p1", "name": "播客", "folder": "/x/播客", "kind": "podcast"}]),
        ("subscriptions", "track"): (200, [{"id": "t1", "name": "量子位", "folder": "/x/量子位", "kind": "track"}]),
        ("check_subscription", "p1"): (200, {"new_entries": [{"id": "a", "publish_date": "2026-11-01"}]}),
        ("check_subscription", "t1"): (200, {"new_entries": []}),
        ("update_podcast", "p1"): (200, {"job_id": "m2"}),
        ("meeting_status", "m2"): (200, {"done": True, "result": {}}),
    })
    r = _submit(v1, "check", {"subscriptions": ["播客", "量子位"], "max_new": 3})
    assert r.status_code == 202
    rec = _wait_done(r.get_json()["id"])
    assert rec["state"] == "done" and "「播客」处理了 1 条新内容" in rec["text"] and "「量子位」没有新内容" in rec["text"]
    assert ("update_podcast", ("p1", {"entry_ids": ["a"]})) in fake.calls
    # 进度里整个任务的位置：最后检查的是第 2 个订阅（一共 2 个）
    p = v1.get(f"/tasks/remote/{r.get_json()['id']}", headers=HOST).get_json()["progress"]
    assert (p["part"], p["parts"], p["subject"]) == (2, 2, "量子位")


def test_report_提交_检索再写报告(env, v1, monkeypatch):
    fake = _use(monkeypatch, {
        "notes_search": (200, {"job_id": "s1"}),
        ("notes_progress", "s1"): (200, {"done": True}),
        ("notes_result", "s1"): (200, {"candidates": [{"path": "Spark/a.md", "relevance": 4}]}),
        "notes_run": (200, {"job_id": "r1"}),
        ("notes_progress", "r1"): (200, {"done": True, "result": {}}),
    })
    r = _submit(v1, "report", {"topic": "芯片", "scope": "Dwarkesh"})
    assert r.status_code == 202
    rec = _wait_done(r.get_json()["id"])
    assert rec["state"] == "done" and "用 1 篇笔记写好了报告" in rec["text"]
    assert fake.calls[0] == ("notes_search", ({"topic": "芯片", "folder": "Spark/Dwarkesh"},))
    assert rec["child"] == {"kind": "notes", "id": "r1"}


def test_image_cleanup_提交_走清理工具(env, v1, monkeypatch):
    seen = []
    monkeypatch.setattr(cleanup, "run_task", lambda task: seen.append(task) or "扫描完了")
    r = _submit(v1, "image_cleanup", {"action": "scan"})
    assert r.status_code == 202
    rec = _wait_done(r.get_json()["id"])
    assert rec["state"] == "done" and rec["text"] == "完成：扫描完了"
    assert seen == [{"type": "cleanup", "action": "scan"}]
    rel = "Spark/attachments/a.png"
    r = _submit(v1, "image_cleanup", {"action": "apply", "scan_id": "0123456789abcdef", "clean": [rel],
                                      "keep": [], "delegate": "all", "certain": True})
    assert r.status_code == 202
    _wait_done(r.get_json()["id"])
    assert seen[1]["clean"] == [rel] and seen[1]["delegate"] == "all"


def test_子任务失败_组合任务记失败_话照原样(env, v1, monkeypatch):
    _use(monkeypatch, {"discover": (200, {"entries": []})})
    r = _submit(v1, "link", {"url": "https://x.com/a"})
    rec = _wait_done(r.get_json()["id"])
    assert rec["state"] == "failed" and rec["error"] == "这个链接里没有找到能处理的内容"
    d = v1.get(f"/tasks/remote/{r.get_json()['id']}", headers=HOST).get_json()
    assert d["progress"]["text"] == "没成功：这个链接里没有找到能处理的内容"


# ---------------------------------------------------------------- 白名单、越界路径、内容校验

NEW_KINDS = {
    "link": LINK,
    "check": {"subscriptions": ["a"], "max_new": 2},
    "report": {"topic": "t"},
    "image_cleanup": {"action": "scan"},
    "transcribe": {},
}


@pytest.mark.parametrize("kind", sorted(NEW_KINDS))
@pytest.mark.parametrize("extra", ["api_key", "backend", "api_base", "model", "root", "type", "没有这个"])
def test_白名单外的参数回400_不建任务(kind, extra, env, v1, monkeypatch):
    fake = _use(monkeypatch, LINK_OK)
    r = _submit(v1, kind, dict(NEW_KINDS[kind], **{extra: "x"}))
    assert r.status_code == 400 and _err(r)[0] == "unknown_param"
    assert fake.calls == [] and remote_run._JOBS == {} and summit_server.TRANSCRIBE_JOBS == {}


def test_dest多出来的键回400(env, v1, monkeypatch):
    _use(monkeypatch, LINK_OK)
    r = _submit(v1, "link", {"url": "https://x.com/a", "dest": {"kind": "show", "folder": "Dwarkesh", "path": "/"}})
    assert r.status_code == 400 and _err(r)[0] == "unknown_param"
    r = _submit(v1, "link", {"url": "https://x.com/a", "dest": "Dwarkesh"})
    assert r.status_code == 400 and _err(r)[0] == "invalid_request"
    assert remote_run._JOBS == {}


BAD_FOLDERS = ["..", "../outside", "a/b", ".obsidian", "out", "out/x", "/etc", "a\\b"]


@pytest.mark.parametrize("bad", BAD_FOLDERS)
def test_文件夹名越界一律拒(bad, env, v1, monkeypatch):
    fake = _use(monkeypatch, LINK_OK)
    for kind, params in (("link", {"url": "https://x.com/a", "dest": {"kind": "show", "folder": bad}}),
                         ("report", {"topic": "t", "scope": bad})):
        r = _submit(v1, kind, params)
        assert r.status_code == 400 and _err(r)[0] == "bad_path", (kind, bad, r.get_data(as_text=True))
        assert str(env.vault) not in r.get_data(as_text=True)
    assert fake.calls == [] and remote_run._JOBS == {}


@pytest.mark.parametrize("field", ["clean", "keep", "delegate"])
@pytest.mark.parametrize("bad", ["../x.png", "/etc/passwd", "Spark/out/x.png", ".git/x", "~/x"])
def test_清理的图片路径越界一律拒(field, bad, env, v1, monkeypatch):
    monkeypatch.setattr(cleanup, "run_task", lambda task: pytest.fail("不该跑"))
    r = _submit(v1, "image_cleanup", {"action": "apply", field: ["Spark/attachments/a.png", bad]})
    assert r.status_code == 400 and _err(r)[0] == "bad_path"
    assert remote_run._JOBS == {}


def test_路径参数列全了():
    assert {k: task_params.path_keys(k) for k in tasks.REMOTE_KINDS} == {
        "link": {"dest.folder": "spark_folder"},
        "check": {},
        "report": {"scope": "spark_folder"},
        "image_cleanup": {"clean": "rel_list", "keep": "rel_list", "delegate": "rel_list"},
    }
    assert task_params.path_keys("transcribe") == {} and task_params.allowed("transcribe") == set()


def test_手机交的字段都在白名单里():
    """手机 Shared/SparkTask.swift、CleanupView 交给 GitHub Issue 的字段（去掉 type）都能从 v1 提交。"""
    phone = {
        "link": {"url", "dest", "summary_length"},
        "check": {"subscriptions", "max_new"},
        "report": {"topic", "scope"},
        "image_cleanup": {"action", "key", "scan_id", "certain", "clean", "keep", "delegate", "merge"},
    }
    for kind, keys in phone.items():
        assert keys <= task_params.allowed(kind), kind


@pytest.mark.parametrize("kind, params, msg", [
    ("link", {"url": "file:///etc/passwd"}, "url"),
    ("link", {"url": "https://x.com/a", "dest": {"kind": "show", "folder": "不存在"}}, "没有文件夹"),
    ("check", {"subscriptions": []}, "subscriptions"),
    ("check", {"subscriptions": ["a"], "max_new": 500}, "max_new"),
    ("report", {"topic": ""}, "topic"),
    ("report", {"topic": "t", "scope": "不存在"}, "没有文件夹"),
    ("image_cleanup", {"action": "rm"}, "action"),
])
def test_任务内容不对回400_话同parse_task(kind, params, msg, env, v1, monkeypatch):
    fake = _use(monkeypatch, LINK_OK)
    r = _submit(v1, kind, params)
    code, message = _err(r)
    assert r.status_code == 400 and code == "invalid_request" and msg in message
    assert fake.calls == [] and remote_run._JOBS == {}


def test_不认识的类型_cleanup照旧不能提交(env, v1):
    r = _submit(v1, "cleanup", {"action": "scan"})
    assert r.status_code == 400 and _err(r)[0] == "unknown_kind"
    assert "image_cleanup" in _err(r)[1] and "transcribe" in _err(r)[1]


# ---------------------------------------------------------------- 名额满（Busy）

def test_会议名额满_link和check回429_不建任务_同一个键稍后能再交(env, v1, monkeypatch):
    fake = _use(monkeypatch, LINK_OK)
    assert env.slots.try_acquire() and env.slots.try_acquire()
    for kind in ("link", "check"):
        r = _submit(v1, kind, NEW_KINDS[kind], key=f"k-{kind}")
        assert r.status_code == 429 and _err(r) == ("busy", env.slots.busy_message())
    assert fake.calls == [] and remote_run._JOBS == {}
    env.slots.release()
    r = _submit(v1, "link", LINK, key="k-link")
    assert r.status_code == 202 and "Idempotency-Replayed" not in r.headers, "429 不记幂等结果"
    _wait_done(r.get_json()["id"])


def test_报告名额满回429(env, v1, monkeypatch):
    _use(monkeypatch, {})
    for _ in range(3):
        assert env.nslots.try_acquire()
    r = _submit(v1, "report", {"topic": "t"})
    assert r.status_code == 429 and _err(r) == ("busy", env.nslots.busy_message())


def test_清理工具在跑回429(env, v1, monkeypatch):
    monkeypatch.setattr(cleanup, "active", lambda: 1)
    r = _submit(v1, "image_cleanup", {"action": "scan"})
    assert r.status_code == 429 and _err(r) == ("busy", "数据清理正在跑，等它跑完")


def test_没跑完的组合任务最多MAX_ACTIVE个(env, v1, monkeypatch):
    gate = threading.Event()
    _use(monkeypatch, {"discover": lambda: (gate.wait(5), (200, {"entries": []}))[1]})
    ids = [_submit(v1, "link", {"url": "https://x.com/a"}).get_json()["id"] for _ in range(remote_run.MAX_ACTIVE)]
    r = _submit(v1, "link", {"url": "https://x.com/a"})
    assert r.status_code == 429 and _err(r)[0] == "busy" and str(remote_run.MAX_ACTIVE) in _err(r)[1]
    gate.set()
    for i in ids:
        _wait_done(i)


def test_子任务起的时候名额被占了_等一会儿从头再跑(env, v1, monkeypatch):
    fake = _use(monkeypatch, dict(LINK_OK, run_meeting=[(429, {"error": "满了"}), (200, {"job_id": "m1"})]))
    r = _submit(v1, "link", LINK)
    job_id = r.get_json()["id"]
    _wait(lambda: (jobs.REGISTRY.handle("remote", job_id).snapshot() or {}).get("text") == remote_run.BUSY_TEXT
          or (jobs.REGISTRY.handle("remote", job_id).snapshot() or {}).get("done"))
    rec = _wait_done(job_id)
    assert rec["state"] == "done"
    assert fake.names().count("run_meeting") == 2 and fake.names().count("discover") == 2


# ---------------------------------------------------------------- 暂停、续跑、取消

def _child_env(monkeypatch):
    """会议子任务记录放进真的任务表；meeting_status 读它（跟真的一样）。"""
    def start_child():
        summit_server.JOBS["c1"] = {"done": False, "stage": "running", "current": 1, "total": 3, "log": [],
                                    "created_at": time.time()}
        return 200, {"job_id": "c1"}

    def status():
        job = dict(summit_server.JOBS["c1"])
        if job.get("stop_requested"):
            job.update(done=True, stopped=True)
        return 200, job
    return _use(monkeypatch, {"discover": LINK_OK["discover"], "run_meeting": start_child,
                              ("meeting_status", "c1"): status})


def _ctl(v1, job_id, action):
    return v1.post(f"/tasks/remote/{job_id}/{action}", headers=_w())


def test_暂停续跑取消_转给当前子任务(env, v1, monkeypatch):
    _child_env(monkeypatch)
    job_id = _submit(v1, "link", LINK).get_json()["id"]
    _wait(lambda: "c1" in summit_server.JOBS)
    assert _ctl(v1, job_id, "pause").get_json() == {"ok": True}
    d = v1.get(f"/tasks/remote/{job_id}", headers=HOST).get_json()
    assert d["paused"] is True and d["progress"]["state"] == "paused" and d["stage"] == "paused", "手机看 state：马上是 paused"
    _wait(lambda: summit_server.JOBS["c1"].get("paused") is True)
    time.sleep(0.05)
    assert v1.get(f"/tasks/remote/{job_id}", headers=HOST).get_json()["progress"]["state"] == "paused", "进度更新不改回 running"
    assert _ctl(v1, job_id, "resume").get_json() == {"ok": True}
    assert v1.get(f"/tasks/remote/{job_id}", headers=HOST).get_json()["progress"]["state"] == "running"
    _wait(lambda: summit_server.JOBS["c1"].get("paused") is False)
    assert _ctl(v1, job_id, "cancel").get_json() == {"ok": True}
    rec = _wait_done(job_id)
    assert summit_server.JOBS["c1"].get("stop_requested") is True
    assert rec["state"] == "stopped" and rec["text"] == "停止了"
    r = _ctl(v1, job_id, "pause")
    assert r.status_code == 400 and _err(r) == ("invalid_state", "任务已结束或正在停止，无法暂停")
    assert _ctl(v1, job_id, "cancel").get_json() == {"ok": True}, "已结束的也能取消（同会议任务）"


def test_暂停在起子任务之前生效_续跑后接着做_取消后不再起(env, v1, monkeypatch):
    gate = threading.Event()
    fake = _use(monkeypatch, dict(LINK_OK, discover=lambda: (gate.wait(5), LINK_OK["discover"])[1]))
    job_id = _submit(v1, "link", LINK).get_json()["id"]
    _wait(lambda: "discover" in fake.names())
    assert _ctl(v1, job_id, "pause").get_json() == {"ok": True}
    gate.set()
    _wait(lambda: (jobs.REGISTRY.handle("remote", job_id).snapshot() or {}).get("state") == "paused")
    time.sleep(0.05)
    assert "run_meeting" not in fake.names(), "暂停中不起子任务"
    assert _ctl(v1, job_id, "resume").get_json() == {"ok": True}
    assert _wait_done(job_id)["state"] == "done"

    gate2 = threading.Event()
    fake2 = _use(monkeypatch, dict(LINK_OK, discover=lambda: (gate2.wait(5), LINK_OK["discover"])[1]))
    job2 = _submit(v1, "link", LINK).get_json()["id"]
    _wait(lambda: "discover" in fake2.names())
    assert _ctl(v1, job2, "cancel").get_json() == {"ok": True}
    gate2.set()
    assert _wait_done(job2)["state"] == "stopped"
    assert "run_meeting" not in fake2.names()


def test_等名额的时候能取消(env, v1, monkeypatch):
    fake = _use(monkeypatch, dict(LINK_OK, run_meeting=(429, {"error": "满了"})))
    monkeypatch.setattr(remote_run, "BUSY_RETRY_SECONDS", 10_000)
    job_id = _submit(v1, "link", LINK).get_json()["id"]
    _wait(lambda: (jobs.REGISTRY.handle("remote", job_id).snapshot() or {}).get("text") == remote_run.BUSY_TEXT)
    assert _ctl(v1, job_id, "cancel").get_json() == {"ok": True}
    assert _wait_done(job_id)["state"] == "stopped"
    assert fake.names().count("run_meeting") == 1


def test_出报告的子任务不能暂停_暂停不转_取消照转(env, monkeypatch):
    handle = jobs.REGISTRY.start("remote", "r1", {"done": False, "paused": True, "stop_requested": False,
                                                  "child": {"kind": "notes", "id": "n1"}})
    notes_server.JOBS["n1"] = {"done": False, "kind": "report"}
    job = remote_run._Job(handle, {"type": "report"}, services_obj=FakeServices({}))
    job._sync_child()
    assert "paused" not in notes_server.JOBS["n1"] and handle.snapshot().get("child_paused") is not True
    job_control.cancel("remote", "r1")
    job._sync_child()
    assert notes_server.JOBS["n1"]["stop_requested"] is True


def test_规则在job_control里():
    for action in job_control.ACTIONS:
        assert job_control.supports("remote", action)
    assert job_control.supports("transcribe", "cancel")
    assert job_control.supports("transcribe", "pause") and job_control.supports("transcribe", "resume")


# ---------------------------------------------------------------- 幂等

def test_同一个键重放是同一个任务_换键是新任务(env, v1, monkeypatch):
    fake = _use(monkeypatch, LINK_OK)
    a = _submit(v1, "link", LINK, key="same")
    b = _submit(v1, "link", LINK, key="same")
    assert a.status_code == b.status_code == 202 and a.get_json() == b.get_json()
    assert b.headers.get("Idempotency-Replayed") == "true"
    _wait_done(a.get_json()["id"])
    c = _submit(v1, "link", LINK, key="other")
    assert c.get_json()["id"] != a.get_json()["id"]
    _wait_done(c.get_json()["id"])
    assert len(remote_run._JOBS) == 2 and fake.names().count("discover") == 2
    r = _submit(v1, "link", dict(LINK, summary_length="long"), key="same")
    assert r.status_code == 422 and _err(r)[0] == "idempotency_key_reused"


def test_清理工具看的任务数_只不数清理类的组合任务(env, monkeypatch):
    remote_run._JOBS["x"] = {"done": False, "type": "cleanup"}
    assert spark._other_jobs() == 0, "手机交的清理不挡自己"
    assert jobs.REGISTRY.count("remote") == 1
    remote_run._JOBS["y"] = {"done": False, "type": "check", "child": None}   # 两个子任务之间的空档
    assert spark._other_jobs() == 1
    with pytest.raises(cleanup.CleanupError, match="有任务在跑"):
        cleanup.apply({"scan_id": "0123456789abcdef", "certain": True}, "手机")
    remote_run._JOBS["y"]["done"] = True
    assert spark._other_jobs() == 0


def test_等名额时暂停_state是paused_续跑回到waiting(env, v1, monkeypatch):
    _use(monkeypatch, dict(LINK_OK, run_meeting=(429, {"error": "满了"})))
    monkeypatch.setattr(remote_run, "BUSY_RETRY_SECONDS", 10_000)
    job_id = _submit(v1, "link", LINK).get_json()["id"]
    snap = lambda: jobs.REGISTRY.handle("remote", job_id).snapshot() or {}  # noqa: E731
    _wait(lambda: snap().get("text") == remote_run.BUSY_TEXT)
    assert _ctl(v1, job_id, "pause").get_json() == {"ok": True}
    time.sleep(0.05)
    assert v1.get(f"/tasks/remote/{job_id}", headers=HOST).get_json()["progress"]["state"] == "paused"
    assert _ctl(v1, job_id, "resume").get_json() == {"ok": True}
    _wait(lambda: snap().get("state") == "waiting")
    assert _ctl(v1, job_id, "cancel").get_json() == {"ok": True}
    assert _wait_done(job_id)["state"] == "stopped"


def test_重启后标成中断的_进度给failed和原因(env, v1):
    from core import job_store
    rec = {"type": "link", "title": "处理链接：x", "state": "running", "stage": "running", "text": "第 1/3 条",
           "done": False, "paused": False, "created_at": 1.0}
    job_store.mark_interrupted(rec, 2.0)
    remote_run._JOBS["old"] = rec
    d = v1.get("/tasks/remote/old", headers=HOST).get_json()
    assert d["done"] is True and d["progress"]["state"] == "failed"
    assert d["progress"]["text"] == f"没成功：{job_store.INTERRUPTED_MESSAGE}"


def test_意外错误_原文只进日志(env, v1, monkeypatch, caplog):
    def boom():
        raise RuntimeError(f"读不了 {env.vault}/秘密.md")
    _use(monkeypatch, {"discover": boom})
    job_id = _submit(v1, "link", {"url": "https://x.com/a"}).get_json()["id"]
    rec = _wait_done(job_id)
    assert rec["state"] == "failed" and rec["error"] == "意外错误"
    assert rec["text"] == "没成功：意外错误，详情看电脑上的日志"
    d = v1.get(f"/tasks/remote/{job_id}", headers=HOST).get_data(as_text=True)
    assert "秘密" not in d and "读不了" not in d
    assert any("秘密" in (r.exc_text or "") or "秘密" in str(r.exc_info) for r in caplog.records)


# ---------------------------------------------------------------- 转写批次

@pytest.fixture
def tx(env, monkeypatch):
    started = []
    monkeypatch.setattr(env.slots, "start", lambda target, *args: started.append(target))
    monkeypatch.setattr(summit_server.transcribe_batch, "scan",
                        lambda roots: [{"rows": {"a": {"entry": {"duration": 3600}}, "b": {"entry": {"duration": 1800}}}}])
    monkeypatch.setattr(summit_server.transcribe_batch.local_asr, "unavailable_reason", lambda cfg=None: "")
    monkeypatch.setattr(summit_server.llm_config, "resolve", lambda *a, **k: {"backend": "api"})
    monkeypatch.setattr(summit_server.transcribe_batch, "run",
                        lambda items, **kw: kw["progress_cb"]({"log": "一行", "stage": "overview"}) or {"ok": 2})
    monkeypatch.setattr(summit_server.vault_events, "notify", lambda *a, **k: None)
    return started


def test_transcribe_提交_详情_取消(tx, env, v1):
    r = _submit(v1, "transcribe", {})
    assert r.status_code == 202, r.get_data(as_text=True)
    got = r.get_json()
    assert got["kind"] == "transcribe" and got["id"] in summit_server.TRANSCRIBE_JOBS
    d = v1.get(f"/tasks/transcribe/{got['id']}", headers=HOST).get_json()
    assert set(d["progress"]) == set(transcribe_run.STATUS_KEYS) and d["progress"]["total"] == 2
    q = v1.get("/transcribe-queue", headers=HOST).get_json()
    assert q == {"count": 2, "seconds": 5400, "unknown": 0, "text": "2 条等转写，共 1.5 小时", "job_id": got["id"]}
    r = _submit(v1, "transcribe", {})
    assert r.status_code == 409 and _err(r) == ("conflict", "转写批次已经在跑了")
    assert v1.post(f"/tasks/transcribe/{got['id']}/cancel", headers=_w()).get_json() == {"ok": True}
    assert summit_server.TRANSCRIBE_JOBS[got["id"]]["stop_requested"] is True
    # 正在停止的不能暂停（规则同信息跟进）
    r = v1.post(f"/tasks/transcribe/{got['id']}/pause", headers=_w())
    assert r.status_code == 400 and _err(r)[0] == "invalid_state"
    tx[0]()
    d = v1.get(f"/tasks/transcribe/{got['id']}", headers=HOST).get_json()
    assert d["done"] is True and d["progress"]["result"] == {"ok": 2}


def test_transcribe_没配语音识别_回人能看懂的错误_不建记录不占名额(tx, env, v1, monkeypatch):
    from apps.summit2md import asr_backends
    monkeypatch.setattr(summit_server.transcribe_batch.local_asr, "unavailable_reason",
                        lambda cfg=None: asr_backends.NOT_CONFIGURED)
    r = _submit(v1, "transcribe", {})
    assert r.status_code == 400 and _err(r) == ("asr_unavailable", asr_backends.NOT_CONFIGURED)
    assert summit_server.TRANSCRIBE_JOBS == {} and env.slots.running == 0 and tx == []
    # 旧路由不查这一条（行为不变）：照常开始，批次自己在日志里写明原因
    r = summit_server.app.test_client().post("/api/transcribe_queue/start")
    assert r.status_code == 200


def test_transcribe_没有等转写的条目_名额满(tx, env, v1, monkeypatch):
    monkeypatch.setattr(summit_server.transcribe_batch, "scan", lambda roots: [])
    r = _submit(v1, "transcribe", {})
    assert r.status_code == 400 and _err(r) == ("invalid_request", "没有等转写的条目")
    monkeypatch.setattr(summit_server.transcribe_batch, "scan", lambda roots: [{"rows": [1]}])
    assert env.slots.try_acquire() and env.slots.try_acquire()
    r = _submit(v1, "transcribe", {}, key="tx")
    assert r.status_code == 429 and _err(r) == ("busy", env.slots.busy_message())
    env.slots.release()
    assert _submit(v1, "transcribe", {}, key="tx").status_code == 202


def test_transcribe_queue_detail_每一条和识别状态_路径相对Spark_不带detail时不变(tx, env, v1, monkeypatch, tmp_path):
    """Mac 原生转写队列（第 5 批）：detail=1 给 items、truncated、asr；不带时字段跟以前一样。"""
    from core import vault as core_vault
    from core.services import transcribe_run as tr
    vault = tmp_path / "vault"
    inside = vault / "Spark" / "播客" / "节目甲"
    inside.mkdir(parents=True)
    outside = tmp_path / "别处" / "节目乙"
    outside.mkdir(parents=True)
    monkeypatch.setattr(core_vault, "vault_root", lambda: str(vault))
    rows_in = {
        "e2": {"entry": {"title": "第二期", "duration": 1800}, "awaiting": {"do_speech_script": True, "do_summary": True}},
        "e1": {"entry": {"duration": 0}, "awaiting": {"do_speech_script": False, "do_summary": False}},
    }
    monkeypatch.setattr(summit_server.transcribe_batch, "scan", lambda roots: [
        {"folder": str(outside), "kind": "series", "rows": {"x": {"entry": {"title": "外面那期", "duration": 60}}}},
        {"folder": str(inside), "kind": "series", "rows": rows_in},
    ])
    from core import manifest as core_manifest
    for row in rows_in.values():
        row[core_manifest.WAIT_KEY] = row.pop("awaiting")
    monkeypatch.setattr(summit_server.transcribe_batch.local_asr, "unavailable_reason", lambda cfg=None: "")
    monkeypatch.setattr(summit_server._TranscribeHost, "asr_label", lambda self: "语音识别服务")

    plain = v1.get("/transcribe-queue", headers=HOST).get_json()
    assert set(plain) == {"count", "seconds", "unknown", "text", "job_id"}

    d = v1.get("/transcribe-queue?detail=1", headers=HOST).get_json()
    assert d["count"] == 3 and d["truncated"] is False
    assert d["asr"] == {"ready": True, "label": "语音识别服务", "problem": ""}
    by_title = {i["title"]: i for i in d["items"]}
    assert by_title["第二期"] == {"rel": "播客/节目甲", "source": "节目甲", "kind": "series", "entry_id": "e2",
                                 "title": "第二期", "seconds": 1800, "speech": True, "summary": True}
    assert by_title["e1"]["summary"] is False and by_title["e1"]["seconds"] == 0   # 没标题用条目 id
    assert by_title["外面那期"]["rel"] == "" and by_title["外面那期"]["source"] == "节目乙"   # 不露绝对路径
    assert str(tmp_path) not in json.dumps(d, ensure_ascii=False)

    monkeypatch.setattr(tr, "DETAIL_LIMIT", 2)
    monkeypatch.setattr(tr.queue_detail, "__defaults__", (2,))
    d2 = v1.get("/transcribe-queue?detail=1", headers=HOST).get_json()
    assert len(d2["items"]) == 2 and d2["truncated"] is True and d2["count"] == 3

    from apps.summit2md import asr_backends
    monkeypatch.setattr(summit_server.transcribe_batch.local_asr, "unavailable_reason",
                        lambda cfg=None: asr_backends.NOT_CONFIGURED)
    monkeypatch.setattr(summit_server._TranscribeHost, "asr_label", lambda self: "")
    d3 = v1.get("/transcribe-queue?detail=1", headers=HOST).get_json()
    assert d3["asr"]["ready"] is False and d3["asr"]["problem"] == asr_backends.NOT_CONFIGURED and d3["asr"]["label"] == ""


@pytest.mark.parametrize("backend, model, want", [
    ("asr_server", "x", "语音识别服务"),
    ("openai_audio", "whisper-1", "云端语音识别（whisper-1）"),
    ("openai_audio", "", "云端语音识别"),
    ("", "", ""),
])
def test_转写队列_识别后端的名字不含地址(monkeypatch, backend, model, want):
    from apps.summit2md import asr_backends
    cfg = asr_backends.current_config()
    monkeypatch.setattr(asr_backends, "current_config", lambda: cfg.__class__(**{**cfg.__dict__, "backend": backend, "model": model}))
    assert summit_server._TranscribeHost().asr_label() == want
