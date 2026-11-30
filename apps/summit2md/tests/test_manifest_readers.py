"""server.py 读、写处理记录的几处：走 core.manifest 以后各自还认得对（B3）。"""
import json
import os
import tempfile
import unittest
from unittest import mock

from apps.summit2md import server
from core import manifest as core_manifest


class _FrozenThread:
    def __init__(self, *args, **kwargs):
        pass

    def start(self):
        pass


def _write(folder, data):
    os.makedirs(folder, exist_ok=True)
    with open(core_manifest.path(folder), "w", encoding="utf-8") as f:
        json.dump(data, f)


class SubHostNameTests(unittest.TestCase):
    def test_订阅上没记主持人就取文件夹里处理记录记的(self):
        with tempfile.TemporaryDirectory() as root:
            _write(root, {"entries": {}, "host_name": "老主持"})
            self.assertEqual(server._sub_host_name({"folder": root}), "老主持")
            self.assertEqual(server._sub_host_name({"folder": root, "host_name": "订阅上的"}), "订阅上的")

    def test_处理记录坏了或没有文件夹都当没填(self):
        with tempfile.TemporaryDirectory() as root:
            with open(core_manifest.path(root), "w", encoding="utf-8") as f:
                f.write("{坏的")
            self.assertEqual(server._sub_host_name({"folder": root}), "")
            self.assertEqual(server._sub_host_name({"folder": os.path.join(root, "没有")}), "")


class RetryPendingMeetingTests(unittest.TestCase):
    def test_重试待完成会议时来源链接取处理记录里的(self):
        with tempfile.TemporaryDirectory() as root:
            folder = os.path.join(root, "会")
            _write(folder, {"entries": {}, "source_url": "https://example.com/list"})
            item = {"id": "m1", "running": False, "config": None, "title": "会", "path": folder,
                    "pending_entries": [{"id": "a"}], "entries": [{"id": "a"}], "overall_needed": False}
            with mock.patch.object(server, "_pending_meetings", return_value=[item]), \
                 mock.patch.object(server, "_launch_run", return_value=({"job_id": "j"}, 200)) as launch:
                r = server.app.test_client().post("/api/pending_meetings/m1/retry", json={"output_dir": root})
            self.assertEqual(r.status_code, 200, r.get_json())
            self.assertEqual(launch.call_args[0][0]["source_url"], "https://example.com/list")


class BatchManifestTests(unittest.TestCase):
    def setUp(self):
        with server.JOBS_LOCK:
            server.JOBS.clear()
            server.ACTIVE_OUTPUT_DIRS.clear()

    def tearDown(self):
        self.setUp()

    def test_分组批次先给每个专题文件夹建一份空记录(self):
        with tempfile.TemporaryDirectory() as root:
            root = os.path.realpath(root)
            dirs = [os.path.join(root, "大会", n) for n in ("甲", "乙")]
            batches = [{"output_dir": d, "collection": {"conference_title": "大会", "group_title": os.path.basename(d)},
                        "source_url": "https://e/" + os.path.basename(d),
                        "entries": [{"id": "v" + str(i), "title": "t", "duration": 1, "url": "https://e/v"}]}
                       for i, d in enumerate(dirs)]
            plan = {"batches": batches, "root": os.path.join(root, "大会"), "title": "大会"}
            payload = {"summit_title": "大会", "source_url": "https://e/", "output_dir": root, "backend": "cli",
                       "entries": [e for b in batches for e in b["entries"]],
                       "do_summary": False, "do_speaker_label": False, "do_speech_script": False,
                       "do_topic_summary": True}
            with mock.patch.object(server.recording_batch, "partition", return_value=plan), \
                 mock.patch.object(server.threading, "Thread", _FrozenThread), \
                 mock.patch.object(server.pending_tasks, "remember"):
                r = server.app.test_client().post("/api/run", json=payload)
            self.assertEqual(r.status_code, 200, r.get_json())
            for d, b in zip(dirs, batches):
                saved = core_manifest.load(d)
                self.assertEqual(saved["collection"], b["collection"])
                self.assertEqual(saved["content_type"], "summit")
                self.assertEqual(saved["entries"], {})


if __name__ == "__main__":
    unittest.main()
