"""信息跟进的暂停、续跑（C4）。

- tracking.run_batch：暂停在条目之间生效，不打断正在处理的那一条；续跑接着做剩下的，已做完的不重做；
  暂停中停止能结束这一批；最后一条处理中点的暂停，在出简报前停下。
- 任务接口：状态里有 paused；暂停中占着重任务名额和订阅文件夹，让出 Ollama 闸门（同会议任务）；
  暂停中停止能结束任务、归还名额和文件夹；暂停、续跑接口的拒绝规则。
不联网、不调模型：条目处理、列表都换成假的；Ollama 闸门的锁文件在 conftest 的临时设置目录里。"""

import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from apps.summit2md import server, subscriptions_store, tracking
from core import jobs as jobs_util
from core import llm_gate

LLM = {"backend": "api", "api_key": "k", "model": "m", "api_base": ""}
OLLAMA = "http://127.0.0.1:11434"


def _wait_until(pred, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.005)
    return False


class _FakeItems:
    """假的条目处理：记下处理了哪些；e1 处理中可以挡住（等 release），用来在「一条做到一半」时点暂停。"""

    def __init__(self, block_first=False):
        self.calls = []
        self.started = threading.Event()
        self.release = threading.Event()
        if not block_first:
            self.release.set()
        self.on_first = None   # e1 处理中要做的事（比如点暂停）

    def __call__(self, sub, entry, **kw):
        self.calls.append(entry["id"])
        if entry["id"] == "e1":
            if self.on_first:
                self.on_first()
            self.started.set()
            self.release.wait(5)
        return {"ok": True, "title": entry["title"], "summary": {"tldr": "s", "body": "b"}, "relative_path": f"{entry['id']}.md"}


class RunBatchPauseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.sub = {"id": "s1", "name": "博客A", "folder": os.path.join(self._tmp.name, "博客A")}
        entries = [{"id": f"e{i}", "title": f"第{i}篇", "url": f"https://x/{i}"} for i in (1, 2, 3)]
        self.items = _FakeItems()
        for name, value in (("list_entries", lambda sub, **kw: {"entries": [dict(e) for e in entries]}),
                            ("_adopt_moved", lambda folder, entries: {}),
                            ("folder_tags", lambda folder: []),
                            ("_network_down", lambda: False),
                            ("process_item", self.items),
                            ("PAUSE_POLL_SECONDS", 0.005)):
            p = mock.patch.object(tracking, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.state = {"paused": False, "stop": False}
        self.log = []
        self.result = []

    def start(self, **kw):
        def run():
            self.result.append(tracking.run_batch(
                [(self.sub, ["e1", "e2", "e3"])], output_dir=self._tmp.name, llm=LLM,
                stop_flag=lambda: self.state["stop"], pause_flag=lambda: self.state["paused"],
                progress_cb=lambda d: self.log.append(d), **kw))
        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.addCleanup(lambda: (self.state.update(paused=False, stop=True), t.join(5)))
        return t

    def paused_logged(self):
        return any(d.get("stage") == "paused" for d in self.log)

    def test_暂停在条目之间生效_续跑接着做_已做完的不重做(self):
        self.items.on_first = lambda: self.state.update(paused=True)   # 第 1 条做到一半点暂停
        t = self.start(make_brief=False)
        self.assertTrue(_wait_until(self.paused_logged), "没有停下")
        time.sleep(0.05)
        # 第 1 条照常做完（不打断），第 2 条没开始
        self.assertEqual(self.items.calls, ["e1"])
        self.assertTrue(t.is_alive())
        self.state["paused"] = False
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(self.items.calls, ["e1", "e2", "e3"])   # 每条只做一次
        self.assertEqual(self.result[0]["processed"], 3)
        self.assertFalse(self.result[0]["stopped"])
        logs = [d.get("log") for d in self.log]
        self.assertIn("⏸️ 已暂停，等待继续……", logs)
        self.assertIn("▶️ 已继续", logs)

    def test_暂停中停止_结束这一批(self):
        self.items.on_first = lambda: self.state.update(paused=True)
        t = self.start(make_brief=False)
        self.assertTrue(_wait_until(self.paused_logged))
        self.state["stop"] = True   # 只停、不续跑
        t.join(2)
        self.assertFalse(t.is_alive(), "暂停中点停止没有结束")
        self.assertEqual(self.items.calls, ["e1"])
        self.assertTrue(self.result[0]["stopped"])
        self.assertEqual(self.result[0]["processed"], 1)
        self.assertNotIn("▶️ 已继续", [d.get("log") for d in self.log])

    def test_暂停时让出Ollama闸门_续跑后拿回(self):
        seen = []
        real = llm_gate.released

        def spy(**kw):
            seen.append("让出")
            return real(**kw)
        with mock.patch.object(llm_gate, "released", side_effect=spy):
            self.items.on_first = lambda: self.state.update(paused=True)
            t = self.start(make_brief=False)
            self.assertTrue(_wait_until(self.paused_logged))
            self.assertEqual(seen, ["让出"])
            self.state["paused"] = False
            t.join(5)
        self.assertEqual(seen, ["让出"])

    def test_最后一条处理中点暂停_出简报前停下(self):
        summarized = []
        last = {"n": 0}

        def process(sub, entry, **kw):
            last["n"] += 1
            if last["n"] == 3:
                self.state["paused"] = True   # 最后一条做到一半点暂停
            return {"ok": True, "title": entry["title"], "summary": {"tldr": "s", "body": "b"}, "relative_path": f"{entry['id']}.md"}
        with mock.patch.object(tracking, "process_item", process), \
             mock.patch.object(tracking.pipeline, "_cached_summarize",
                               side_effect=lambda *a, **kw: summarized.append(1) or "主题：x\n\n正文"):
            t = self.start(make_brief=True)
            self.assertTrue(_wait_until(self.paused_logged))
            time.sleep(0.05)
            self.assertEqual(summarized, [], "暂停中不该出简报")
            self.state["paused"] = False
            t.join(5)
        self.assertEqual(summarized, [1])
        self.assertTrue(self.result[0]["brief_path"])

    def test_出简报前暂停中停止_不出简报(self):
        def process(sub, entry, **kw):
            if entry["id"] == "e3":
                self.state["paused"] = True
            return {"ok": True, "title": entry["title"], "summary": {"tldr": "s", "body": "b"}, "relative_path": f"{entry['id']}.md"}
        with mock.patch.object(tracking, "process_item", process), \
             mock.patch.object(tracking.pipeline, "_cached_summarize", side_effect=AssertionError("不该出简报")):
            t = self.start(make_brief=True)
            self.assertTrue(_wait_until(self.paused_logged))
            self.state["stop"] = True
            t.join(2)
        self.assertFalse(t.is_alive())
        self.assertTrue(self.result[0]["stopped"])
        self.assertIsNone(self.result[0]["brief_path"])
        self.assertEqual(self.result[0]["processed"], 3)

    def test_过了最后一个暂停点才调pause_closed_cb_此后点的暂停被清掉(self):
        order = []
        paused_at_cb = []

        def process(sub, entry, **kw):
            order.append(entry["id"])
            if entry["id"] == "e3":
                self.state["paused"] = True   # 最后一条处理中点暂停：出简报前还有一个暂停点
            return {"ok": True, "title": entry["title"], "summary": {"tldr": "s", "body": "b"}, "relative_path": f"{entry['id']}.md"}

        def closed():
            order.append("closed")
            paused_at_cb.append(self.state["paused"])

        with mock.patch.object(tracking, "process_item", process), \
             mock.patch.object(tracking.pipeline, "_cached_summarize",
                               side_effect=lambda *a, **kw: order.append("brief") or "主题：x\n\n正文"):
            t = self.start(make_brief=True, pause_closed_cb=closed)
            self.assertTrue(_wait_until(self.paused_logged))   # 出简报前的暂停点生效
            self.assertNotIn("closed", order)
            self.state["paused"] = False
            t.join(5)
        self.assertEqual(order, ["e1", "e2", "e3", "closed", "brief"])
        self.assertEqual(paused_at_cb, [False])

    def test_不出简报_循环结束就调pause_closed_cb(self):
        calls = []
        t = self.start(make_brief=False, pause_closed_cb=lambda: calls.append(list(self.items.calls)))
        t.join(5)
        self.assertEqual(calls, [["e1", "e2", "e3"]])

    def test_不传pause_flag时照旧(self):
        t = threading.Thread(target=lambda: self.result.append(tracking.run_batch(
            [(self.sub, ["e1", "e2"])], output_dir=self._tmp.name, llm=LLM, make_brief=False)))
        t.start()
        t.join(5)
        self.assertEqual(self.items.calls, ["e1", "e2"])
        self.assertEqual(self.result[0]["processed"], 2)


class TrackJobPauseRouteTests(unittest.TestCase):
    """走 /api/track/*：真的后台线程、真的 run_batch，条目处理是假的。"""

    def setUp(self):
        self.client = server.app.test_client()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        p = mock.patch.object(subscriptions_store, "STORE_PATH", os.path.join(self.root, "subs.json"))
        p.start()
        self.addCleanup(p.stop)
        self.slots = jobs_util.JobSlots(2)
        entries = [{"id": f"e{i}", "title": f"第{i}篇", "url": f"https://x/{i}"} for i in (1, 2, 3)]
        self.items = _FakeItems(block_first=True)
        self.addCleanup(self.items.release.set)
        for target, name, value in ((server, "HEAVY_JOBS", self.slots),
                                    (tracking, "list_entries", lambda sub, **kw: {"entries": [dict(e) for e in entries]}),
                                    (tracking, "_adopt_moved", lambda folder, entries: {}),
                                    (tracking, "folder_tags", lambda folder: []),
                                    (tracking, "_network_down", lambda: False),
                                    (tracking, "process_item", self.items),
                                    (tracking, "PAUSE_POLL_SECONDS", 0.005)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.sub = subscriptions_store.add(url="https://blog/a", name="博客A", category="测试",
                                           output_dir=self.root, source_type="rss", kind="track")
        self.key = os.path.normcase(os.path.realpath(self.sub["folder"]))

    def run_job(self, **llm):
        body = {"selections": [{"sub_id": self.sub["id"], "entry_ids": ["e1", "e2", "e3"]}],
                "output_dir": self.root, "brief": False, **(llm or {"backend": "api", "api_key": "k"})}
        r = self.client.post("/api/track/run", json=body)
        self.assertEqual(r.status_code, 200, r.get_json())
        job_id = r.get_json()["job_id"]
        self.addCleanup(self._finish_job, job_id)
        return job_id

    def _finish_job(self, job_id):
        # 清理顺序：先放开假条目、请求停止（停止同时清掉暂停），最后才等线程结束；
        # 用例中途失败时这里不会白等 5 秒，也不会把线程留给下一个用例
        try:
            self.items.release.set()
            self.client.post(f"/api/track/stop/{job_id}")
        finally:
            ok = _wait_until(lambda: self.status(job_id).get("done", True))
            if not ok:
                self.fail(f"任务 {job_id} 清理时没有结束")

    def status(self, job_id):
        return self.client.get(f"/api/track/status/{job_id}").get_json()

    def test_暂停续跑_状态有paused_暂停中占着名额和文件夹_让出Ollama闸门(self):
        job_id = self.run_job(backend="ollama", api_base=OLLAMA, model="m")
        self.assertTrue(self.items.started.wait(5))
        self.assertIs(self.status(job_id)["paused"], False)
        # 跑的时候闸门被这批占着
        self.assertIsNone(llm_gate.try_hold(OLLAMA))
        self.assertEqual(self.client.post(f"/api/track/pause/{job_id}").get_json(), {"ok": True})
        st = self.status(job_id)
        self.assertIs(st["paused"], True)
        self.assertNotEqual(st["stage"], "paused", "第 1 条还没做完，不该已经停下")
        self.items.release.set()   # 第 1 条做完
        self.assertTrue(_wait_until(lambda: self.status(job_id)["stage"] == "paused"))
        time.sleep(0.05)
        self.assertEqual(self.items.calls, ["e1"])
        # 暂停中：名额和订阅文件夹照样占着，页面刷新后列表里也是暂停
        self.assertEqual(self.slots.running, 1)
        self.assertEqual(server.ACTIVE_OUTPUT_DIRS.get(self.key), job_id)
        listed = next(j for j in self.client.get("/api/track/jobs").get_json()["jobs"] if j["job_id"] == job_id)
        self.assertIs(listed["paused"], True)
        # Ollama 闸门让出来了：别的任务拿得到
        held = llm_gate.try_hold(OLLAMA)
        self.assertIsNotNone(held, "暂停中没有让出 Ollama 闸门")
        with held:
            pass
        self.assertEqual(self.client.post(f"/api/track/resume/{job_id}").get_json(), {"ok": True})
        self.assertTrue(_wait_until(lambda: self.status(job_id)["done"]))
        st = self.status(job_id)
        self.assertIs(st["paused"], False)
        self.assertEqual(self.items.calls, ["e1", "e2", "e3"])
        self.assertEqual(st["result"]["processed"], 3)
        self.assertFalse(st["result"]["stopped"])
        self.assertTrue(_wait_until(lambda: self.slots.running == 0))
        self.assertNotIn(self.key, server.ACTIVE_OUTPUT_DIRS)

    def test_暂停中停止_任务结束_归还名额和文件夹(self):
        job_id = self.run_job()
        self.assertTrue(self.items.started.wait(5))
        self.client.post(f"/api/track/pause/{job_id}")
        self.items.release.set()
        self.assertTrue(_wait_until(lambda: self.status(job_id)["stage"] == "paused"))
        self.assertEqual(self.client.post(f"/api/track/stop/{job_id}").get_json(), {"ok": True})
        self.assertTrue(_wait_until(lambda: self.status(job_id)["done"], timeout=2), "暂停中点停止没有结束")
        st = self.status(job_id)
        self.assertIs(st["paused"], False)
        self.assertTrue(st["result"]["stopped"])
        self.assertEqual(self.items.calls, ["e1"])
        self.assertTrue(_wait_until(lambda: self.slots.running == 0))
        self.assertNotIn(self.key, server.ACTIVE_OUTPUT_DIRS)
        self.assertTrue(st["stop_requested"])

    def test_暂停续跑接口的拒绝规则(self):
        c = self.client
        self.assertEqual(c.post("/api/track/pause/没有").status_code, 404)
        self.assertEqual(c.post("/api/track/resume/没有").status_code, 404)
        job_id = self.run_job()
        self.assertTrue(self.items.started.wait(5))
        self.assertEqual(c.post(f"/api/track/pause/{job_id}").get_json(), {"ok": True})
        c.post(f"/api/track/stop/{job_id}")
        # 停止时就放开暂停（同会议任务）：第 1 条还没做完，状态里已经不是暂停
        st = self.status(job_id)
        self.assertFalse(st["done"])
        self.assertIs(st["paused"], False)
        r = c.post(f"/api/track/pause/{job_id}")
        self.assertEqual((r.status_code, r.get_json()), (400, {"error": "任务已结束或正在停止，无法暂停"}))
        self.items.release.set()
        self.assertTrue(_wait_until(lambda: self.status(job_id)["done"]))
        self.assertEqual(c.post(f"/api/track/pause/{job_id}").status_code, 400)
        self.assertEqual(c.post(f"/api/track/resume/{job_id}").get_json(), {"ok": True})   # 同会议任务：续跑总回 ok
        self.assertIs(self.status(job_id)["paused"], False)

    def test_出简报前的检查做完后点暂停_被拒绝(self):
        # 出简报：简报里调模型时（已过最后的暂停点）点暂停
        in_brief = threading.Event()
        release_brief = threading.Event()
        self.addCleanup(release_brief.set)

        def summarize(*a, **kw):
            in_brief.set()
            release_brief.wait(5)
            return "主题：x\n\n正文"
        self.items.release.set()
        with mock.patch.object(tracking.pipeline, "_cached_summarize", side_effect=summarize):
            job_id = self.run_job(brief=True)
            self.assertTrue(in_brief.wait(5), "没有走到出简报")
            r = self.client.post(f"/api/track/pause/{job_id}")
            self.assertEqual((r.status_code, r.get_json()), (400, {"error": "已经过了最后一个可以暂停的地方，马上就结束"}))
            self.assertIs(self.status(job_id)["paused"], False)
            release_brief.set()
            self.assertTrue(_wait_until(lambda: self.status(job_id)["done"]))
        self.assertIs(self.status(job_id)["paused"], False)



if __name__ == "__main__":
    unittest.main()
