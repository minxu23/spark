"""生成报告这一套路由：启动、参数整理、进度、结果、停止。pipeline.run 用假的替换，不调模型。"""

import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock

from apps.notes2insight import llm, pipeline, server


# 占位用的笔记库：一个真实存在的临时目录（不依赖仓库放在哪里）
_ROOT_TMP = tempfile.TemporaryDirectory()
_ROOT = _ROOT_TMP.name


def _payload(**kw):
    data = {"notes": ["a.md"], "root": _ROOT, "backend": "api", "api_key": "k"}
    data.update(kw)
    return data


class ReportRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = server.app.test_client()

    def wait_done(self, job_id, timeout=5):
        deadline = time.time() + timeout
        while time.time() < deadline:
            d = self.client.get(f"/api/progress/{job_id}").get_json()
            if d["done"]:
                return d
            time.sleep(0.02)
        self.fail("任务在超时前没有结束")

    def test_跑完能取到结果_参数被整理好(self):
        seen = {}

        def fake_run(cfg, progress):
            seen["cfg"] = cfg
            progress("digest", 1, 1, "摘取完成")
            return {"path": "/x/报告.md", "content": "# 报告", "filename": "报告.md"}

        with mock.patch.object(pipeline, "run", side_effect=fake_run):
            r = self.client.post("/api/run", json=_payload(
                output_dir="~/报告目录", concurrency="99", timeout="", max_note_chars=-5))
            self.assertEqual(r.status_code, 200, r.get_json())
            d = self.wait_done(r.get_json()["job_id"])
            result = self.client.get(f"/api/result/{r.get_json()['job_id']}").get_json()

        self.assertTrue(d["ok"])
        self.assertNotIn("content", d.get("result", {}))   # 进度接口不带正文
        self.assertEqual(result["content"], "# 报告")
        cfg = seen["cfg"]
        self.assertEqual(cfg.output_dir, os.path.join(os.path.expanduser("~"), "报告目录"))
        self.assertEqual((cfg.concurrency, cfg.timeout, cfg.max_note_chars), (16, 900, 0))

    def test_输出目录只填空格时落回默认目录(self):
        for raw in ("   ", "", None):
            # 默认目录是「当前笔记库/output」；测试里默认笔记库被 conftest 指到了临时目录（不碰真实库）
            from core import vault as core_vault
            self.assertEqual(server._out_dir({"output_dir": raw}), os.path.abspath(os.path.join(core_vault.vault_root(), "output")))

    def test_数字参数不是数字时返回400而不是500(self):
        for key in ("concurrency", "timeout", "max_note_chars"):
            r = self.client.post("/api/run", json=_payload(**{key: "三"}))
            self.assertEqual(r.status_code, 400, key)
            self.assertIn(key, r.get_json()["error"])
        r = self.client.post("/api/search", json={"topic": "推理", "backend": "api", "api_key": "k",
                                                   "candidates": "很多"})
        self.assertEqual(r.status_code, 400)

    def test_检索也能停止_停了不再调后面的模型(self):
        from apps.notes2insight import search
        started, release = threading.Event(), threading.Event()
        calls = []

        def fake_complete(prompt, backend, **kw):
            calls.append(prompt[:10])
            started.set()
            release.wait(5)
            return "3|推理"

        # 库里至少要有一篇笔记，空库不调模型直接返回
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        with open(os.path.join(root, "a.md"), "w", encoding="utf-8") as f:
            f.write("讲推理成本")
        with mock.patch.object(search.llm, "complete", side_effect=fake_complete):
            r = self.client.post("/api/search", json={"topic": "推理", "backend": "api", "api_key": "k",
                                                       "root": root})
            job_id = r.get_json()["job_id"]
            self.assertTrue(started.wait(5))
            self.client.post(f"/api/stop/{job_id}")
            release.set()
            d = self.wait_done(job_id)
        self.assertTrue(d["stopped"], d)
        self.assertEqual(len(calls), 1)   # 扩展关键词那一次之后就停了，没有进入筛选

    def test_停止后任务标成已停止(self):
        started = threading.Event()

        def fake_run(cfg, progress):
            started.set()
            for _ in range(250):
                if cfg.stop_flag():
                    raise llm.Stopped("已停止")
                time.sleep(0.02)
            return {}

        with mock.patch.object(pipeline, "run", side_effect=fake_run):
            job_id = self.client.post("/api/run", json=_payload()).get_json()["job_id"]
            self.assertTrue(started.wait(5))
            self.assertEqual(self.client.post(f"/api/stop/{job_id}").get_json(), {"ok": True})
            d = self.wait_done(job_id)
        self.assertTrue(d["stopped"])
        self.assertFalse(d["ok"])
        self.assertEqual(self.client.get(f"/api/result/{job_id}").status_code, 404)

    def test_出错时带回错误信息(self):
        with mock.patch.object(pipeline, "run", side_effect=RuntimeError("笔记读不到")):
            job_id = self.client.post("/api/run", json=_payload()).get_json()["job_id"]
            d = self.wait_done(job_id)
        self.assertIn("笔记读不到", d["error"])

    def test_没勾笔记和不存在的任务(self):
        self.assertEqual(self.client.post("/api/run", json=_payload(notes=[])).status_code, 400)
        self.assertEqual(self.client.get("/api/progress/nope").status_code, 404)
        self.assertEqual(self.client.post("/api/stop/nope").status_code, 404)

    def test_最近任务列表里有刚跑的报告(self):
        with mock.patch.object(pipeline, "run", return_value={"path": "/x.md", "content": ""}):
            job_id = self.client.post("/api/run", json=_payload()).get_json()["job_id"]
            self.wait_done(job_id)
        jobs = self.client.get("/api/jobs?limit=abc").get_json()["jobs"]
        self.assertIn(job_id, [j["job_id"] for j in jobs])


if __name__ == "__main__":
    unittest.main()


def test_报告目录里有悬空软链时列表照常(tmp_path):
    from apps.notes2insight import server
    (tmp_path / "报告A.md").write_text("# A\n", encoding="utf-8")
    os.symlink(str(tmp_path / "不存在.md"), str(tmp_path / "坏链.md"))
    r = server.app.test_client().get("/api/reports", query_string={"output_dir": str(tmp_path)})
    assert r.status_code == 200, r.get_json()
    assert [x["name"] for x in r.get_json()["reports"]] == ["报告A.md"]


def test_已完成任务按类型各留一份_检索不会把报告挤出去():
    from apps.notes2insight import server
    with server.JOBS_LOCK:
        saved = dict(server.JOBS)
        server.JOBS.clear()
        try:
            now = time.time()
            for i in range(3):
                server.JOBS[f"r{i}"] = {"kind": "report", "done": True, "created_at": now - 100 + i,
                                         "finished_at": now - 100 + i}
            for i in range(server.MAX_COMPLETED_JOBS + 5):
                server.JOBS[f"s{i}"] = {"kind": "search", "done": True, "created_at": now - 50 + i,
                                         "finished_at": now - 50 + i}
            server._prune_jobs_locked(now=now)
            kinds = {}
            for j in server.JOBS.values():
                kinds[j["kind"]] = kinds.get(j["kind"], 0) + 1
            assert kinds["report"] == 3, "报告任务不该被别的类型挤掉"
            assert kinds["search"] == server.MAX_COMPLETED_JOBS
        finally:
            server.JOBS.clear()
            server.JOBS.update(saved)


def test_主题目录报告可列出和生成演示_字幕目录不当报告(tmp_path, monkeypatch):
    from apps.notes2insight import server
    monkeypatch.setattr(server, '_default_root', lambda: str(tmp_path / 'vault'))
    topic = tmp_path / 'Scale Across'
    topic.mkdir()
    report = topic / '技术洞察报告_跨园区AI训练的scale_across工程路线_20261018.md'
    report.write_text('# report')
    video = topic / 'Video title'
    video.mkdir()
    (video / 'transcript.md').write_text('text')
    r = server.app.test_client().get('/api/reports', query_string={'output_dir': str(tmp_path)})
    assert r.status_code == 200
    assert [x['path'] for x in r.json['reports']] == [str(report)]
    assert server._safe_report_path(str(report), '', str(tmp_path)) == str(report)
    with __import__('pytest').raises(ValueError):
        server._safe_report_path(str(video / 'transcript.md'), '', str(tmp_path))


def _跑一次检索拿排除目录(root, out):
    """起一次检索，截下传给 search.find 的 exclude_folder。"""
    from apps.notes2insight import search, server
    seen = {}

    def fake_find(r, topic, **kw):
        seen["exclude"] = kw.get("exclude_folder")
        return {"candidates": [], "senses": [], "chosen": ""}

    client = server.app.test_client()
    with mock.patch.object(search, "find", side_effect=fake_find):
        r = client.post("/api/search", json={"topic": "x", "backend": "api", "api_key": "k",
                                              "root": str(root), "output_dir": str(out)})
        job_id = r.get_json()["job_id"]
        for _ in range(250):
            if client.get(f"/api/progress/{job_id}").get_json()["done"]:
                break
            time.sleep(0.02)
    return seen["exclude"]


def test_检索排除目录_输出目录在库里面时排除(tmp_path):
    root = tmp_path / "vault"
    (root / "output").mkdir(parents=True)
    assert _跑一次检索拿排除目录(root, root / "output") == "output"


def test_检索排除目录_同前缀的兄弟目录不算在库里面(tmp_path):
    root = tmp_path / "vault"
    evil = tmp_path / "vault-evil" / "output"
    root.mkdir()
    evil.mkdir(parents=True)
    assert _跑一次检索拿排除目录(root, evil) == ""
