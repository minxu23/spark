"""重任务名额：生成报告、检索、导入链接同时最多跑 MAX_RUNNING_JOBS 个，满了直接拒绝。
名额要在任务跑完、出错、被停止后都还回来。pipeline 用假的替换，不调模型。"""

import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from apps.notes2insight import llm, pipeline, search, server
from core import jobs as jobs_util


# 占位用的笔记库：一个真实存在的临时目录（不依赖仓库放在哪里）
_ROOT_TMP = tempfile.TemporaryDirectory()
_ROOT = _ROOT_TMP.name


def _payload(**kw):
    data = {"notes": ["a.md"], "root": _ROOT, "backend": "api", "api_key": "k"}
    data.update(kw)
    return data


class HeavyJobSlotTests(unittest.TestCase):
    def setUp(self):
        self.client = server.app.test_client()
        # 换一个独立的名额表，免得和别的测试里没结束的线程互相影响
        self.slots = jobs_util.JobSlots(2)
        p = mock.patch.object(server, "HEAVY_JOBS", self.slots)
        p.start()
        self.addCleanup(p.stop)
        self.gate = threading.Event()
        self.addCleanup(self.gate.set)

    def wait_until(self, pred, timeout=5):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pred():
                return
            time.sleep(0.01)
        self.fail("超时")

    def blocking_run(self, cfg, progress):
        # 像真的 pipeline 一样在等待中检查停止
        while not self.gate.wait(0.01):
            if cfg.stop_flag():
                raise llm.Stopped()
        return {"path": "/x.md", "content": "", "filename": "x.md"}

    def test_超过上限的都被拒绝_名额在跑完后归还(self):
        with mock.patch.object(pipeline, "run", side_effect=self.blocking_run):
            ids = [self.client.post("/api/run", json=_payload()).get_json()["job_id"] for _ in range(2)]
            for _ in range(5):
                r = self.client.post("/api/run", json=_payload())
                self.assertEqual(r.status_code, 429)
                self.assertEqual(r.get_json()["error"], "已经有 2 个任务在跑，等其中一个结束再开始")
            # 检索、导入链接也占同一份名额
            r = self.client.post("/api/search", json={"topic": "x", "backend": "api", "api_key": "k"})
            self.assertEqual(r.status_code, 429)
            r = self.client.post("/api/import_links", json={"text": "https://example.com/a"})
            self.assertEqual(r.status_code, 429)
            self.assertEqual(self.slots.running, 2)
            # 被拒绝的请求不留任务记录
            with server.JOBS_LOCK:
                running = [jid for jid, j in server.JOBS.items() if not j["done"]]
            self.assertEqual(sorted(running), sorted(ids))

            self.gate.set()
            self.wait_until(lambda: self.slots.running == 0)
            r = self.client.post("/api/run", json=_payload())
            self.assertEqual(r.status_code, 200)
            self.wait_until(lambda: self.slots.running == 0)

    def test_登记任务时出意外_名额还回去(self):
        with mock.patch.object(server, "_prune_jobs_locked", side_effect=KeyError("boom")):
            r = self.client.post("/api/run", json=_payload())
        self.assertEqual(r.status_code, 500)
        self.assertEqual(self.slots.running, 0)

    def test_停止后归还名额(self):
        with mock.patch.object(pipeline, "run", side_effect=self.blocking_run):
            job_id = self.client.post("/api/run", json=_payload()).get_json()["job_id"]
            self.client.post("/api/run", json=_payload())
            self.assertEqual(self.client.post("/api/run", json=_payload()).status_code, 429)
            self.client.post(f"/api/stop/{job_id}")
            self.wait_until(lambda: self.slots.running == 1)
            d = self.client.get(f"/api/progress/{job_id}").get_json()
            self.assertTrue(d["done"] and d["stopped"])
            self.assertEqual(self.client.post("/api/run", json=_payload()).status_code, 200)

    def test_出错后归还名额(self):
        with mock.patch.object(pipeline, "run", side_effect=RuntimeError("坏了")), \
                mock.patch.object(search, "find", side_effect=RuntimeError("也坏了")):
            for _ in range(3):
                job_id = self.client.post("/api/run", json=_payload()).get_json()["job_id"]
                self.wait_until(lambda: self.slots.running == 0)
                self.assertIn("坏了", self.client.get(f"/api/progress/{job_id}").get_json()["error"])
                r = self.client.post("/api/search", json={"topic": "x", "backend": "api", "api_key": "k"})
                self.assertEqual(r.status_code, 200)
                self.wait_until(lambda: self.slots.running == 0)


class SlotFailurePathTests(unittest.TestCase):
    """占了名额以后的失败路径：每个名额恰好还一次，不漏还、不多还。"""

    def setUp(self):
        self.client = server.app.test_client()
        self.slots = jobs_util.JobSlots(2)
        p = mock.patch.object(server, "HEAVY_JOBS", self.slots)
        p.start()
        self.addCleanup(p.stop)

    def _no_thread(self):
        # 只在同步的请求里换掉：JobSlots.start 起线程时抛错
        return mock.patch.object(jobs_util.threading, "Thread", side_effect=RuntimeError("起不了线程"))

    def _job_ids(self):
        with server.JOBS_LOCK:
            return set(server.JOBS)

    def test_检索登记任务出意外_名额还回去(self):
        with mock.patch.object(server, "_prune_jobs_locked", side_effect=KeyError("boom")):
            r = self.client.post("/api/search", json={"topic": "x", "backend": "api", "api_key": "k"})
        self.assertEqual(r.status_code, 500)
        self.assertEqual(self.slots.running, 0)

    def test_导入链接登记任务出意外_名额还回去(self):
        with mock.patch.object(server, "_prune_jobs_locked", side_effect=KeyError("boom")):
            r = self.client.post("/api/import_links", json={"text": "https://example.com/a"})
        self.assertEqual(r.status_code, 500)
        self.assertEqual(self.slots.running, 0)

    def test_出报告线程起不来_名额回到原值_不留记录(self):
        before = self._job_ids()
        with self._no_thread():
            r = self.client.post("/api/run", json=_payload())
        self.assertEqual(r.status_code, 500)
        self.assertEqual(self.slots.running, 0)
        self.assertEqual(self._job_ids(), before)

    def test_出报告线程起不来_不会还掉别的任务的名额(self):
        self.assertTrue(self.slots.try_acquire())   # 当作另一个任务正占着一个名额
        with self._no_thread():
            r = self.client.post("/api/run", json=_payload())
        self.assertEqual(r.status_code, 500)
        self.assertEqual(self.slots.running, 1)
        self.slots.release()

    def test_检索线程起不来_不会还掉别的任务的名额(self):
        self.assertTrue(self.slots.try_acquire())
        before = self._job_ids()
        with self._no_thread():
            r = self.client.post("/api/search", json={"topic": "x", "backend": "api", "api_key": "k"})
        leftover = self._drop_new_jobs(before)
        self.assertEqual(r.status_code, 500)
        self.assertEqual(self.slots.running, 1)
        self.assertEqual(leftover, set())
        self.slots.release()

    def _drop_new_jobs(self, before):
        """返回比 before 多出来的记录，并清掉（断言失败时也不留给别的测试）。"""
        with server.JOBS_LOCK:
            extra = set(server.JOBS) - before
            for jid in extra:
                server.JOBS.pop(jid, None)
        return extra

    def test_检索线程起不来_不留记录_活动数回到原值(self):
        import spark
        from werkzeug.test import Client
        hub = Client(spark.application)
        jobs_before = hub.get("/api/activity").get_json()["jobs"]
        before = self._job_ids()
        with self._no_thread():
            r = self.client.post("/api/search", json={"topic": "x", "backend": "api", "api_key": "k"})
        jobs_after = hub.get("/api/activity").get_json()["jobs"]
        leftover = self._drop_new_jobs(before)
        self.assertEqual(r.status_code, 500)
        self.assertEqual(self.slots.running, 0)
        self.assertEqual(leftover, set())
        self.assertEqual(jobs_after, jobs_before)


class DeckSlotTests(unittest.TestCase):
    """生成演示也占 HEAVY_JOBS 名额：跑完还、满了回跟出报告一样的忙、线程起不来只还一次且不留记录。
    deck.generate 用假的替换，不调模型。"""

    def setUp(self):
        self.client = server.app.test_client()
        self.slots = jobs_util.JobSlots(2)
        p = mock.patch.object(server, "HEAVY_JOBS", self.slots)
        p.start()
        self.addCleanup(p.stop)
        self.gate = threading.Event()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(self.gate.set)   # 先放行后台线程，再删临时目录（addCleanup 倒序执行）
        self.out = tmp.name
        self.report = os.path.join(self.out, "报告.md")
        with open(self.report, "w", encoding="utf-8") as f:
            f.write("# 标题\n\n## 结论\n正文\n")

    def payload(self):
        return {"path": self.report, "root": self.out, "output_dir": self.out, "backend": "cli"}

    def wait_until(self, pred, timeout=5):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pred():
                return
            time.sleep(0.01)
        self.fail("超时")

    def blocking_generate(self, *a, stop_flag=None, **k):
        while not self.gate.wait(0.01):
            if stop_flag and stop_flag():
                raise llm.Stopped()
        return "<html>ok</html>", {"title": "T", "slides": [], "sources": []}

    def _job_ids(self):
        with server.JOBS_LOCK:
            return set(server.JOBS)

    def test_演示占名额_跑完归还(self):
        with mock.patch.object(server.deck, "generate", side_effect=self.blocking_generate):
            r = self.client.post("/api/deck", json=self.payload())
            self.assertEqual(r.status_code, 200, r.get_json())
            job_id = r.get_json()["job_id"]
            self.assertEqual(self.slots.running, 1)
            self.gate.set()
            self.wait_until(lambda: self.slots.running == 0)
            self.wait_until(lambda: self.client.get(f"/api/progress/{job_id}").get_json()["done"])
            self.assertTrue(self.client.get(f"/api/progress/{job_id}").get_json()["ok"])

    def test_名额满了_演示回跟出报告一样的忙(self):
        with mock.patch.object(pipeline, "run", side_effect=lambda cfg, progress: self.gate.wait(5)):
            for _ in range(2):
                self.assertEqual(self.client.post("/api/run", json=_payload()).status_code, 200)
            report_busy = self.client.post("/api/run", json=_payload())
            before = self._job_ids()
            deck_busy = self.client.post("/api/deck", json=self.payload())
            self.assertEqual(deck_busy.status_code, 429)
            self.assertEqual(deck_busy.status_code, report_busy.status_code)
            self.assertEqual(deck_busy.get_json(), report_busy.get_json())
            self.assertEqual(deck_busy.get_json()["error"], self.slots.busy_message())
            self.assertEqual(self._job_ids(), before)   # 被拒绝的演示不留记录
            self.assertEqual(self.slots.running, 2)
            self.gate.set()
            self.wait_until(lambda: self.slots.running == 0)

    def test_演示线程起不来_名额只还一次_不留记录(self):
        self.assertTrue(self.slots.try_acquire())   # 当作另一个任务正占着一个名额
        before = self._job_ids()
        with mock.patch.object(jobs_util.threading, "Thread", side_effect=RuntimeError("起不了线程")):
            r = self.client.post("/api/deck", json=self.payload())
        with server.JOBS_LOCK:
            leftover = set(server.JOBS) - before
            for jid in leftover:
                server.JOBS.pop(jid, None)
        self.assertEqual(r.status_code, 500)
        self.assertEqual(self.slots.running, 1)
        self.assertEqual(leftover, set())
        self.slots.release()

    def test_演示登记任务出意外_名额还回去(self):
        with mock.patch.object(server, "_prune_jobs_locked", side_effect=KeyError("boom")):
            r = self.client.post("/api/deck", json=self.payload())
        self.assertEqual(r.status_code, 500)
        self.assertEqual(self.slots.running, 0)
