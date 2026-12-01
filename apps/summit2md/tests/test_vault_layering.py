"""笔记库分层第 2 批（docs/笔记库分层方案.md §7）：apps/summit2md 的写入路径，老布局（平铺）和新布局（会议/ 播客/ 信息/）各跑一遍。

- 节目文件夹预查（_podcast_folder_problem）：保留名、新布局不能直接放 Spark/ 下；添加订阅按 §2.6 定下的名字查；
- 「放到」的候选、转写批次扫的目录、处理记录的位置、重做整理稿扫的节目；
- 待续跑会议的旧记录按别名表找新位置；meeting_run 新节目名。
笔记库、订阅列表、SPARK_HOME 都在临时目录里。模型和网络全部 mock 掉。
"""

import json
import os
import tempfile
import unittest
from unittest import mock

import pytest

from apps.summit2md import pending_tasks, pipeline, recording_groups, redo_speech, server, subscriptions_store
from apps.summit2md import transcribe_batch
from core import manifest as core_manifest


def _manifest(folder, **top):
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, ".manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"entries": {}, **top}, f)


class _Base(unittest.TestCase):
    layered = False

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.vault = os.path.realpath(self._tmp.name)
        self.spark = os.path.join(self.vault, "Spark")
        os.makedirs(self.spark)
        if self.layered:
            os.makedirs(os.path.join(self.spark, "播客"))
            os.makedirs(os.path.join(self.spark, "会议"))
            os.makedirs(os.path.join(self.spark, "信息", "a16z"))
        else:
            os.makedirs(os.path.join(self.spark, "信息跟进", "a16z"))
        self._env = mock.patch.dict(os.environ, {"SPARK_VAULT": self.vault,
                                                 "SPARK_HOME": os.path.join(self.vault, "_home")})
        self._env.start()
        self._store = mock.patch.object(subscriptions_store, "STORE_PATH", os.path.join(self.vault, "subs.json"))
        self._store.start()
        self.client = server.app.test_client()

    def tearDown(self):
        self._store.stop()
        self._env.stop()
        self._tmp.cleanup()

    @property
    def shows(self):
        """新节目默认放在哪：新布局 Spark/播客，老布局 Spark。"""
        return os.path.join(self.spark, "播客") if self.layered else self.spark

    def _add(self, title, url="https://yt/c"):
        with mock.patch.object(pipeline, "fetch_playlist",
                               return_value={"entries": [{"id": "e1"}], "summit_title": title, "content_type": "series"}):
            return self.client.post("/api/subscriptions", json={"url": url, "kind": "podcast"})


class FlatTests(_Base):
    layered = False

    def test_节目文件夹不能用保留名(self):
        for name in ("会议", "播客", "信息", "信息跟进", "简报", "剪藏", "论文", "笔记"):
            self.assertIsNotNone(server._podcast_folder_problem(os.path.join(self.spark, name)), name)
        self.assertIsNone(server._podcast_folder_problem(os.path.join(self.spark, "Dwarkesh")))   # 老布局：照旧放 Spark/ 下

    def test_添加订阅_按取名规则定下的名字预查(self):
        seen = []
        real = server._podcast_folder_problem
        with mock.patch.object(server, "_podcast_folder_problem", side_effect=lambda f: seen.append(f) or real(f)):
            r = self._add("a16z - Videos")
        self.assertEqual(r.status_code, 200, r.get_json())
        folder = os.path.join(self.shows, "a16z Podcast")      # 跟 信息/a16z 重名：加「 Podcast」
        self.assertEqual(seen, [folder])
        self.assertEqual((r.get_json()["name"], r.get_json()["folder"]), ("a16z Podcast", folder))

    def test_添加订阅_原名是保留名_直接拒(self):
        for name in ("播客", "信息", "会议"):
            r = self._add(name, url=f"https://yt/{name}")
            self.assertEqual(r.status_code, 400, name)
            self.assertIn("换个名字", r.get_json()["error"])
        self.assertEqual(subscriptions_store.list_all(), [])

    def test_批量导入_同样按定下的名字预查(self):
        with mock.patch.object(pipeline, "fetch_playlist",
                               return_value={"entries": [{"id": "e1"}], "summit_title": "x", "content_type": "series"}):
            r = self.client.post("/api/subscriptions/bulk", json={
                "kind": "podcast", "text": "a16z - Videos : https://yt/a\n播客 : https://yt/b"})
        body = r.get_json()
        self.assertEqual([a["name"] for a in body["added"]], ["a16z Podcast"])
        self.assertEqual([f["name"] for f in body["failed"]], ["播客"])

    def test_放到的候选_跳过保留名(self):
        for name in ("Dwarkesh", "信息跟进"):
            _manifest(os.path.join(self.spark, name), content_type="series", source_url="https://feed/" + name)
        found = self.client.post("/api/subscriptions/podcast_candidates", json={}).get_json()
        self.assertEqual([c["name"] for c in found["candidates"]], ["Dwarkesh"])

    def test_转写批次和处理记录_老布局两层(self):
        _manifest(os.path.join(self.spark, "Dwarkesh"), content_type="series")
        _manifest(os.path.join(self.spark, "大会", "专题"), content_type="summit")
        _manifest(os.path.join(self.spark, "信息跟进", "a16z"))
        got = sorted(str(p.parent.relative_to(self.spark)) for p in recording_groups.manifest_paths(self.spark))
        self.assertEqual(got, ["Dwarkesh", "信息跟进/a16z", "大会/专题"])
        self.assertEqual(sorted(server._transcribe_roots()), [self.spark])
        self.assertEqual(_scan_kinds(self.spark), {"Dwarkesh": "series", "信息跟进/a16z": "track", "大会/专题": "summit"})

    def test_重做整理稿扫的节目(self):
        _manifest(os.path.join(self.spark, "Dwarkesh"), content_type="series")
        with mock.patch.object(redo_speech, "_load", side_effect=lambda d, r: {"show": d}):
            _manifest_with_row(os.path.join(self.spark, "Dwarkesh"))
            self.assertEqual([x["show"] for x in redo_speech.scan(self.spark)], [os.path.join(self.spark, "Dwarkesh")])


class LayeredTests(_Base):
    layered = True

    def test_节目文件夹_新布局不能直接放Spark下(self):
        self.assertIn("播客/", server._podcast_folder_problem(os.path.join(self.spark, "Dwarkesh")))
        self.assertIsNone(server._podcast_folder_problem(os.path.join(self.spark, "播客", "Dwarkesh")))
        self.assertIsNotNone(server._podcast_folder_problem(os.path.join(self.spark, "播客")))
        r = self.client.patch("/api/subscriptions/x", json={"folder": os.path.join(self.spark, "信息")})
        self.assertEqual(r.status_code, 404)   # 没有这条订阅：预查只对 podcast 订阅

    def test_添加订阅_按取名规则定下的名字预查(self):
        r = self._add("a16z - Videos")
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(r.get_json()["folder"], os.path.join(self.spark, "播客", "a16z Podcast"))

    def test_放到的候选_输出目录是播客层或者整个Spark(self):
        _manifest(os.path.join(self.spark, "播客", "Dwarkesh"), content_type="series", source_url="https://feed/d")
        _manifest(os.path.join(self.spark, "会议", "大会"), content_type="summit", source_url="https://feed/s")
        found = self.client.post("/api/subscriptions/podcast_candidates", json={}).get_json()
        self.assertEqual([c["name"] for c in found["candidates"]], ["Dwarkesh"])   # 默认目录 Spark/播客
        found = self.client.post("/api/subscriptions/podcast_candidates", json={"output_dir": self.spark}).get_json()
        self.assertEqual([c["name"] for c in found["candidates"]], ["Dwarkesh"])   # 设置里填的是 Spark/

    def test_转写批次和处理记录_容器里多看一层(self):
        _manifest(os.path.join(self.spark, "播客", "Dwarkesh"), content_type="series")
        _manifest(os.path.join(self.spark, "会议", "大会", "专题"), content_type="summit")
        _manifest(os.path.join(self.spark, "信息", "a16z"))
        got = sorted(str(p.parent.relative_to(self.spark)) for p in recording_groups.manifest_paths(self.spark))
        self.assertEqual(got, ["会议/大会/专题", "信息/a16z", "播客/Dwarkesh"])
        roots = server._transcribe_roots()
        self.assertEqual(sorted(roots), sorted([os.path.join(self.spark, "会议"), os.path.join(self.spark, "播客"),
                                                self.spark]))
        self.assertEqual(_scan_kinds(self.spark),
                         {"播客/Dwarkesh": "series", "信息/a16z": "track", "会议/大会/专题": "summit"})

    def test_重做整理稿扫的节目(self):
        for rel in ("播客/Dwarkesh", "会议/大会"):
            _manifest_with_row(os.path.join(self.spark, *rel.split("/")))
        with mock.patch.object(redo_speech, "_load", side_effect=lambda d, r: {"show": d}):
            got = [os.path.relpath(x["show"], self.spark) for x in redo_speech.scan(self.spark)]
        self.assertEqual(got, ["会议/大会", "播客/Dwarkesh"])

    def test_待续跑的旧记录_按别名表找新位置(self):
        new = os.path.join(self.spark, "会议", "大会")
        _manifest(new, content_type="summit")
        old = os.path.join(self.spark, "大会")
        state = os.path.join(self.vault, "pending.json")
        with mock.patch.object(pending_tasks, "STATE_PATH", state):
            pending_tasks.remember(new, {"content_type": "summit", "summit_title": "大会"},
                                   [{"id": "e1", "title": "一场", "url": "https://x/e1"}])
            # 换成迁移前记下的旧路径
            with open(state, encoding="utf-8") as f:
                records = json.load(f)
            records = {pending_tasks.key(old): dict(next(iter(records.values())), path=old)}
            with open(state, "w", encoding="utf-8") as f:
                json.dump(records, f)
            self.assertEqual(pending_tasks.list_pending(os.path.join(self.vault, "空")), [])   # 没有别名表：旧记录不列
            home = os.environ["SPARK_HOME"]
            os.makedirs(os.path.join(home, "state"))
            with open(os.path.join(home, "state", "vault-moves.json"), "w", encoding="utf-8") as f:
                json.dump({"version": 1, "prefixes": {"Spark/大会/": "Spark/会议/大会/"}}, f)
            items = pending_tasks.list_pending(os.path.join(self.vault, "空"))
        self.assertEqual([i["path"] for i in items], [new])


def _manifest_with_row(folder):
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, ".manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"entries": {"e1": {"ok": True, "entry": {"id": "e1"}}}}, f)


def _scan_kinds(spark):
    rows = {"e1": {"entry": {"id": "e1"}}}
    with mock.patch.object(core_manifest, "awaiting_transcription", return_value=True), \
            mock.patch.object(core_manifest, "load", side_effect=lambda f: {"entries": rows, **_top(f)}), \
            mock.patch.object(transcribe_batch, "_ignored_by_folder", return_value={}):
        items = transcribe_batch.scan([spark])
    return {os.path.relpath(i["folder"], spark): i["kind"] for i in items}


def _top(folder):
    with open(os.path.join(folder, ".manifest.json"), encoding="utf-8") as f:
        data = json.load(f)
    return {k: v for k, v in data.items() if k != "entries"}


# ---------------------------------------------------------------- meeting_run：新节目名

@pytest.fixture
def meeting_env(monkeypatch, tmp_path):
    import contextlib
    from types import SimpleNamespace
    from core import jobs
    slots = jobs.JobSlots(2)
    monkeypatch.setattr(slots, "start", lambda target, *args: None)
    monkeypatch.setattr(server, "HEAVY_JOBS", slots)
    monkeypatch.setattr(subscriptions_store, "STORE_PATH", str(tmp_path / "subs.json"))
    monkeypatch.setenv("SPARK_HOME", str(tmp_path / "_home"))   # 取名对照表（core/show_names）
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(server.JOBS, {}, clear=True))
        stack.enter_context(mock.patch.dict(server.ACTIVE_OUTPUT_DIRS, {}, clear=True))
        yield SimpleNamespace(root=str(tmp_path))


def _start(root, title, content_type="series"):
    from core.services import meeting_run
    out = meeting_run.start({"summit_title": title, "output_dir": root, "content_type": content_type,
                             "backend": "api", "api_key": "k", "do_summary": True,
                             "entries": [{"id": "e1", "title": "e1", "url": "https://x/e1", "source_type": "rss",
                                          "duration": 0}]})
    return server.JOBS[out["job_id"]]


def test_meeting_run_新节目去掉Videos_重名加Podcast(meeting_env):
    os.makedirs(os.path.join(meeting_env.root, "信息跟进", "a16z"))
    job = _start(meeting_env.root, "a16z - Videos")
    assert job["summit_title"] == "a16z Podcast"
    assert job["task_out_dir"] == os.path.join(os.path.realpath(meeting_env.root), "a16z Podcast")


def test_meeting_run_已有文件夹_名字不动(meeting_env):
    os.makedirs(os.path.join(meeting_env.root, "a16z - Videos"))
    assert _start(meeting_env.root, "a16z - Videos")["summit_title"] == "a16z - Videos"


def test_meeting_run_会议不加Podcast(meeting_env):
    os.makedirs(os.path.join(meeting_env.root, "会议", "x"))   # 分层
    os.makedirs(os.path.join(meeting_env.root, "信息", "大会"))
    job = _start(os.path.join(meeting_env.root, "会议"), "大会 - Videos", "summit")
    assert job["summit_title"] == "大会 2"


def test_meeting_run_带keep_title_订阅更新写进订阅记的文件夹_不改名(meeting_env):
    from core.services import meeting_run
    os.makedirs(os.path.join(meeting_env.root, "信息跟进", "a16z"))
    out = meeting_run.start({"summit_title": "a16z - Videos", "output_dir": meeting_env.root, "content_type": "series",
                             "keep_title": True, "backend": "api", "api_key": "k", "do_summary": True,
                             "entries": [{"id": "e1", "title": "e1", "url": "https://x/e1", "source_type": "rss",
                                          "duration": 0}]})
    assert server.JOBS[out["job_id"]]["summit_title"] == "a16z - Videos"


def test_meeting_run_同一频道三次_落进同一个文件夹(meeting_env):
    titles = []
    for _ in range(3):
        job = _start(meeting_env.root, "Foo - Videos")
        os.makedirs(job["task_out_dir"], exist_ok=True)
        titles.append(job["summit_title"])
        server.JOBS.clear()
        server.ACTIVE_OUTPUT_DIRS.clear()
        server.HEAVY_JOBS.release()
    assert titles == ["Foo", "Foo", "Foo"]
