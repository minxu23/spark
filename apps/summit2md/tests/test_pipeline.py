import json
import os
import re
import tempfile
import unittest
from unittest import mock

from apps.summit2md import pipeline


class ProcessJobRegressionTests(unittest.TestCase):
    def _prepare_existing_topic(self, root, summit_title, *, failed_summary=False):
        out_dir = os.path.join(root, pipeline.sanitize_filename(summit_title))
        transcripts_dir = os.path.join(out_dir, "transcripts")
        speech_dir = os.path.join(out_dir, "speech")
        os.makedirs(transcripts_dir, exist_ok=True)
        os.makedirs(speech_dir, exist_ok=True)

        entry = {
            "id": "existing-video",
            "title": "Test Speaker - Existing Talk",
            "url": "https://www.youtube.com/watch?v=existing-video",
            "duration": 60,
            "index": 1,
            "is_raw_session": False,
        }
        transcript_rel = "transcripts/001_Test Speaker - Existing Talk.md"
        speech_rel = "speech/001_Test Speaker - Existing Talk.md"
        summary = (
            {"tldr": "", "body": "_（摘要生成失败：temporary error）_"}
            if failed_summary else
            {"tldr": "Existing summary", "body": "- Existing point"}
        )
        transcript = pipeline.render_transcript_md(
            entry, summit_title, [(0, "Existing transcript paragraph.")], summary, "en",
            include_summary=False, speech_relative_path=speech_rel,
        )
        with open(os.path.join(out_dir, transcript_rel), "w", encoding="utf-8") as f:
            f.write(transcript)
        speech = pipeline.render_speech_md(
            entry, summit_title, "ORIGINAL SPEECH BODY", None, None,
            summary=summary, transcript_relative_path=transcript_rel, speech_lang_mode="original",
        )
        with open(os.path.join(out_dir, speech_rel), "w", encoding="utf-8") as f:
            f.write(speech)

        manifest = {
            "entries": {
                entry["id"]: {
                    "rank": 1,
                    "entry": entry,
                    "ok": True,
                    "error": None,
                    "relative_path": transcript_rel,
                    "speech_relative_path": speech_rel,
                    "summary": summary,
                }
            },
            "overall_summary": "Existing overall summary",
        }
        with open(os.path.join(out_dir, ".manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f)
        return out_dir, entry, speech_rel

    def test_topic_and_overall_summary_switches_are_independent(self):
        for per_topic in (False, True):
            for overall in (False, True):
                with self.subTest(per_topic=per_topic, overall=overall), tempfile.TemporaryDirectory() as root:
                    out_dir, entry, _ = self._prepare_existing_topic(root, "Independent", failed_summary=True)
                    manifest = pipeline._load_manifest(out_dir)
                    # 两个已下载议题，避免触发单视频不写大会总结的规则。
                    other = dict(entry, id="second-video", title="Second Talk", index=2)
                    manifest["entries"][other["id"]] = dict(manifest["entries"][entry["id"]], entry=other, rank=2)
                    pipeline._save_manifest(out_dir, manifest)
                    calls = []

                    def summarize(prompt, *args, **kwargs):
                        calls.append("overall" if kwargs.get("max_tokens") == 20000 else "topic")
                        return "TLDR: Updated summary\n- Updated point" if calls[-1] == "topic" else "New overall"

                    with mock.patch.object(pipeline, "summarize", side_effect=summarize), \
                         mock.patch.object(pipeline, "download_subtitle", side_effect=AssertionError("已有字幕不应重下")):
                        pipeline.process_job(
                            summit_title="Independent", source_url="https://www.youtube.com/playlist?list=t",
                            entries=[entry, other], output_base_dir=root, backend="api", api_key="test", model="test",
                            lang_prefs=["en"], do_summary=per_topic, do_overall_summary=overall,
                            skip_existing=True,
                        )
                    self.assertEqual(calls.count("topic"), 2 if per_topic else 0)
                    self.assertEqual(calls.count("overall"), 1 if overall else 0)
                    if not overall:
                        self.assertEqual(pipeline._load_manifest(out_dir)["overall_summary"], "Existing overall summary")

    def test_stop_skips_overall_summary_and_reports_unprocessed_entries(self):
        with tempfile.TemporaryDirectory() as root:
            summit_title = "Stop Regression"
            out_dir = self._prepare_existing_topic(root, summit_title)[0]
            pending = {
                "id": "pending-video",
                "title": "Pending Talk",
                "url": "https://www.youtube.com/watch?v=pending-video",
                "duration": 30,
                "index": 2,
                "is_raw_session": False,
            }
            logs = []
            with mock.patch.object(
                pipeline, "summarize", side_effect=AssertionError("summary must not run after stop")
            ):
                result = pipeline.process_job(
                    summit_title=summit_title,
                    source_url="https://www.youtube.com/playlist?list=test",
                    entries=[pending],
                    output_base_dir=root,
                    backend="cli",
                    api_key="",
                    model="",
                    lang_prefs=["en"],
                    do_summary=True,
                    stop_flag=lambda: True,
                    progress_cb=logs.append,
                )

            self.assertTrue(result["stopped"])
            self.assertEqual([pending], result["unprocessed_entries"])
            self.assertEqual([], result["rows"])
            self.assertEqual("stopped", logs[-1]["stage"])
            self.assertTrue(os.path.exists(result["index_path"]))
            # 没做完的记在处理记录里，订阅「检查」靠它把这一期列回新单集
            self.assertEqual(["pending-video"], pipeline._load_manifest(out_dir).get(pipeline.QUEUED_KEY))

            # 再跑一次做完了，就从记录里划掉
            done_row = {"ok": True, "relative_path": "transcripts/pending.md"}
            with mock.patch.object(pipeline, "_process_entry", return_value=done_row), \
                 mock.patch.object(pipeline, "summarize", return_value="TLDR: x"):
                pipeline.process_job(
                    summit_title=summit_title,
                    source_url="https://www.youtube.com/playlist?list=test",
                    entries=[pending], output_base_dir=root, backend="cli", api_key="", model="",
                    lang_prefs=["en"], do_summary=False, progress_cb=logs.append,
                )
            self.assertNotIn(pipeline.QUEUED_KEY, pipeline._load_manifest(out_dir))

    def test_summary_retry_does_not_regenerate_existing_speech(self):
        with tempfile.TemporaryDirectory() as root:
            summit_title = "Backfill Regression"
            out_dir, entry, speech_rel = self._prepare_existing_topic(
                root, summit_title, failed_summary=True
            )

            def fake_summarize(prompt, *_args, **_kwargs):
                if "议题标题" in prompt:
                    return "TLDR: Updated summary\n- Updated point"
                return "Updated overall summary"

            with mock.patch.object(pipeline, "summarize", side_effect=fake_summarize), mock.patch.object(
                pipeline, "generate_speech_script",
                side_effect=AssertionError("existing speech must not be regenerated"),
            ):
                result = pipeline.process_job(
                    summit_title=summit_title,
                    source_url="https://www.youtube.com/playlist?list=test",
                    entries=[entry],
                    output_base_dir=root,
                    backend="cli",
                    api_key="",
                    model="",
                    lang_prefs=["en"],
                    do_summary=True,
                    do_speech_script=True,
                    skip_existing=True,
                )

            self.assertFalse(result["stopped"])
            with open(os.path.join(out_dir, speech_rel), encoding="utf-8") as f:
                speech = f.read()
            self.assertIn("ORIGINAL SPEECH BODY", speech)
            self.assertIn("Updated summary", speech)
            self.assertNotIn("摘要生成失败", speech)

    def test_single_topic_gets_no_made_up_overall_summary(self):
        # 临时链接只贴了一个视频：没有「大会」可总结，不调模型写大会总结，旧的也不留
        with tempfile.TemporaryDirectory() as root:
            out_dir, entry, _ = self._prepare_existing_topic(root, "One Video", failed_summary=True)
            prompts = []

            def fake_summarize(prompt, *_args, **_kwargs):
                prompts.append(prompt)
                return "TLDR: Updated summary\n- Updated point"

            logs = []
            with mock.patch.object(pipeline, "summarize", side_effect=fake_summarize):
                result = pipeline.process_job(
                    summit_title="One Video", source_url="https://www.youtube.com/watch?v=x",
                    entries=[entry], output_base_dir=root, backend="cli", api_key="", model="",
                    lang_prefs=["en"], do_summary=True, skip_existing=True, progress_cb=logs.append,
                )
            self.assertEqual(1, len(prompts))           # 只有议题小结那一次
            with open(result["index_path"], encoding="utf-8") as f:
                index = f.read()
            self.assertNotIn("## 大会总结", index)
            self.assertNotIn("Existing overall summary", index)
            with open(os.path.join(out_dir, ".manifest.json"), encoding="utf-8") as f:
                self.assertNotIn("overall_summary", json.load(f))
            self.assertTrue(any("只有一个议题" in (l.get("log") or "") for l in logs))

    def test_force_rerun_keeps_inline_highlights_and_my_highlights_section(self):
        # 阅读页的高亮是 ==…== 直接写在整理稿 / 文字记录里的，强制重跑整篇重渲染时要标回去
        with tempfile.TemporaryDirectory() as root:
            out_dir, entry, speech_rel = self._prepare_existing_topic(root, "Highlight Rerun")
            speech_path = os.path.join(out_dir, speech_rel)
            with open(speech_path, encoding="utf-8") as f:
                speech = f.read()
            speech = speech.replace("ORIGINAL SPEECH BODY", "Alpha ==keep this== omega")
            speech += "\n\n## 我的高亮\n\n- keep this\n"
            with open(speech_path, "w", encoding="utf-8") as f:
                f.write(speech)
            transcript_path = os.path.join(out_dir, "transcripts", "001_Test Speaker - Existing Talk.md")
            with open(transcript_path, encoding="utf-8") as f:
                transcript = f.read()
            with open(transcript_path, "w", encoding="utf-8") as f:
                f.write(transcript.replace("Existing transcript paragraph.", "Existing ==transcript== paragraph."))

            def fake_summarize(prompt, *_a, **_kw):
                return "TLDR: New summary\n- New point" if "议题标题" in prompt else "New overall"

            vtt = os.path.join(root, "x.vtt")
            with open(vtt, "w", encoding="utf-8") as f:
                f.write("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nExisting transcript paragraph.\n")
            sub = {"lang": "en", "path": vtt, "description": "", "upload_date": "", "kind": "auto"}
            with mock.patch.object(pipeline, "summarize", side_effect=fake_summarize), \
                 mock.patch.object(pipeline, "download_subtitle", return_value=sub), \
                 mock.patch.object(pipeline, "generate_speech_script",
                                   return_value=("Alpha keep this omega", "original")):
                pipeline.process_job(
                    summit_title="Highlight Rerun", source_url="https://www.youtube.com/playlist?list=t",
                    entries=[entry], output_base_dir=root, backend="cli", api_key="", model="",
                    lang_prefs=["en"], do_summary=True, do_speech_script=True, skip_existing=False,
                    progress_cb=lambda kw: None)
            with open(speech_path, encoding="utf-8") as f:
                new_speech = f.read()
            self.assertIn("New summary", new_speech)          # 文件确实被重写了
            self.assertIn("==keep this==", new_speech)
            self.assertIn("## 我的高亮", new_speech)
            with open(transcript_path, encoding="utf-8") as f:
                self.assertIn("==transcript==", f.read())

    def test_summary_only_rerun_updates_summary_inside_existing_speech(self):
        with tempfile.TemporaryDirectory() as root:
            out_dir, entry, speech_rel = self._prepare_existing_topic(root, "Summary Only")
            vtt = os.path.join(root, "x.vtt")
            with open(vtt, "w", encoding="utf-8") as f:
                f.write("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nExisting transcript paragraph.\n")
            sub = {"lang": "en", "path": vtt, "description": "", "upload_date": "", "kind": "auto"}

            def fake_summarize(prompt, *_a, **_kw):
                return "TLDR: Brand new summary\n- New point" if "议题标题" in prompt else "New overall"

            with mock.patch.object(pipeline, "summarize", side_effect=fake_summarize), \
                 mock.patch.object(pipeline, "download_subtitle", return_value=sub), \
                 mock.patch.object(pipeline, "generate_speech_script",
                                   side_effect=AssertionError("没勾整理稿，不该重做")):
                pipeline.process_job(
                    summit_title="Summary Only", source_url="https://www.youtube.com/playlist?list=t",
                    entries=[entry], output_base_dir=root, backend="cli", api_key="", model="",
                    lang_prefs=["en"], do_summary=True, do_speech_script=False, skip_existing=False,
                    progress_cb=lambda kw: None)
            with open(os.path.join(out_dir, speech_rel), encoding="utf-8") as f:
                speech = f.read()
            self.assertIn("Brand new summary", speech)
            self.assertNotIn("Existing summary", speech)
            self.assertIn("ORIGINAL SPEECH BODY", speech)

    def test_speech_only_run_is_not_marked_truncated(self):
        # 整理稿是分块全量生成的，只勾整理稿不该出现"只读了前一部分"的提示
        with tempfile.TemporaryDirectory() as root:
            entry = {"id": "long-video", "title": "Long", "url": "https://www.youtube.com/watch?v=long-video",
                     "duration": 60, "index": 1, "is_raw_session": False}
            vtt = os.path.join(root, "x.vtt")
            with open(vtt, "w", encoding="utf-8") as f:
                f.write("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n" + "word " * 200 + "\n")
            sub = {"lang": "en", "path": vtt, "description": "", "upload_date": "", "kind": "auto"}
            with mock.patch.object(pipeline, "download_subtitle", return_value=sub), \
                 mock.patch.object(pipeline, "generate_speech_script", return_value=("script", "original")):
                result = pipeline.process_job(
                    summit_title="Trunc", source_url="https://www.youtube.com/playlist?list=t",
                    entries=[entry], output_base_dir=root, backend="cli", api_key="", model="",
                    lang_prefs=["en"], do_summary=False, do_speech_script=True,
                    max_transcript_chars=100, progress_cb=lambda kw: None)
            self.assertFalse(result["rows"][0].get("truncated"))

    def test_multi_topic_rerun_with_failures_keeps_existing_overall_summary(self):
        # 10 个议题的峰会重跑时只有 1 个成功（其余被限流）：不能当成"只有一个议题"把旧总结删掉
        with tempfile.TemporaryDirectory() as root:
            out_dir, entry, _ = self._prepare_existing_topic(root, "Many Topics")
            manifest_path = os.path.join(out_dir, ".manifest.json")
            with open(manifest_path, encoding="utf-8") as f:
                manifest = json.load(f)
            manifest["entries"]["failed-video"] = {
                "rank": 2, "entry": {"id": "failed-video", "title": "Failed Talk",
                                     "url": "https://www.youtube.com/watch?v=failed-video", "duration": 60,
                                     "index": 2, "is_raw_session": False},
                "ok": False, "error": "x", "relative_path": None, "speech_relative_path": None, "summary": None}
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump(manifest, f)
            with mock.patch.object(pipeline, "summarize", return_value="TLDR: s\n- p"), \
                 mock.patch.object(pipeline, "download_subtitle", return_value=None):
                pipeline.process_job(
                    summit_title="Many Topics", source_url="https://www.youtube.com/playlist?list=t",
                    entries=[manifest["entries"]["failed-video"]["entry"]], output_base_dir=root,
                    backend="cli", api_key="", model="", lang_prefs=["en"], do_summary=True,
                    regenerate_summary=False, progress_cb=lambda kw: None)
            with open(manifest_path, encoding="utf-8") as f:
                self.assertEqual(json.load(f).get("overall_summary"), "Existing overall summary")


class RenumberByOrderTests(unittest.TestCase):
    def test_互相换位的改名能完成_总结里的链接也跟着改(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "transcripts"))
            os.makedirs(os.path.join(d, "speech"))
            manifest = {"entries": {}, "overall_summary": "索引：[a](<speech/001_a.md>) [c](<speech/003_c.md>)"}
            for rank, vid in ((1, "a"), (2, "b"), (3, "c")):
                for sub in ("transcripts", "speech"):
                    with open(os.path.join(d, sub, f"{rank:03d}_{vid}.md"), "w", encoding="utf-8") as f:
                        f.write(f"# {vid}\n")
                manifest["entries"][vid] = {"rank": rank, "ok": True, "entry": {"id": vid, "title": vid},
                                            "relative_path": f"transcripts/{rank:03d}_{vid}.md",
                                            "speech_relative_path": f"speech/{rank:03d}_{vid}.md"}
            logs = []
            pipeline._save_manifest(d, manifest)   # 重编号按磁盘上的记录算（B6 第 3 批）
            rank_map = pipeline._renumber_by_order(d, manifest, {"c": 1, "a": 2, "b": 3}, lambda **kw: logs.append(kw))
        self.assertEqual(rank_map, {"c": 1, "a": 2, "b": 3})
        rows = manifest["entries"]
        self.assertEqual(rows["c"]["speech_relative_path"], "speech/001_c.md")
        self.assertEqual(rows["a"]["relative_path"], "transcripts/002_a.md")
        self.assertEqual(rows["b"]["relative_path"], "transcripts/003_b.md")
        self.assertIn("(<speech/002_a.md>)", manifest["overall_summary"])
        self.assertIn("(<speech/001_c.md>)", manifest["overall_summary"])
        self.assertNotIn("003_c", manifest["overall_summary"])
        self.assertTrue(any("3" in (l.get("log") or "") or "6" in (l.get("log") or "") for l in logs))


    def test_目标名被不相关文件占着_不动它_这一篇换个带后缀的名字且编号照改(self):
        with tempfile.TemporaryDirectory() as d:
            for sub in ("transcripts", "speech"):
                os.makedirs(os.path.join(d, sub))
                with open(os.path.join(d, sub, "002_a.md"), "w", encoding="utf-8") as f:
                    f.write("# a\n")
            # 用户自己放进来的文件，正好叫 001_a.md
            with open(os.path.join(d, "transcripts", "001_a.md"), "w", encoding="utf-8") as f:
                f.write("我的笔记")
            manifest = {"entries": {"a": {"rank": 2, "ok": True, "entry": {"id": "a", "title": "a"},
                                          "relative_path": "transcripts/002_a.md",
                                          "speech_relative_path": "speech/002_a.md"}}}
            logs = []
            pipeline._save_manifest(d, manifest)   # 重编号按磁盘上的记录算（B6 第 3 批）
            pipeline._renumber_by_order(d, manifest, {"a": 1}, lambda **kw: logs.append(kw))
            row = manifest["entries"]["a"]
            self.assertEqual(row["rank"], 1)
            self.assertEqual(row["relative_path"], "transcripts/001_a_2.md")
            self.assertEqual(row["speech_relative_path"], "speech/001_a.md")
            with open(os.path.join(d, "transcripts", "001_a.md"), encoding="utf-8") as f:
                self.assertEqual(f.read(), "我的笔记")
            self.assertTrue(os.path.exists(os.path.join(d, "transcripts", "001_a_2.md")))
            self.assertFalse(os.path.exists(os.path.join(d, "transcripts", "002_a.md")))
        self.assertTrue(any("001_a_2.md" in (l.get("log") or "") for l in logs))


class BootstrapManifestTests(unittest.TestCase):
    def test_按链接接上已有的RSS条目_不造幽灵记录_并记下来源类型(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "transcripts"))
            with open(os.path.join(d, "transcripts", "20260101_文章.md"), "w", encoding="utf-8") as f:
                f.write("# 文章\n\n- 所属节目：S\n- 链接：https://example.com/p/1\n- 时长：约 0:00\n"
                        "- 文字记录来源：RSS/Atom 订阅源抓取的文章正文（非语音识别）\n\n## 文字记录\n\n正文\n")
            with open(os.path.join(d, "transcripts", "20260102_公众号.md"), "w", encoding="utf-8") as f:
                f.write("# 公众号\n\n- 所属节目：S\n- 链接：https://mp.weixin.qq.com/s/abc\n- 时长：约 0:00\n"
                        "- 文字记录来源：微信公众号文章正文（非语音识别）\n\n## 文字记录\n\n正文\n")
            manifest = {"entries": {"guid-hash": {
                "rank": 1, "entry": {"id": "guid-hash", "title": "文章", "url": "https://example.com/p/1",
                                     "source_type": "rss"},
                "ok": True, "relative_path": None, "speech_relative_path": None, "summary": None}}}
            self.assertTrue(pipeline._bootstrap_manifest_from_disk(d, manifest))
        rows = manifest["entries"]
        self.assertEqual(rows["guid-hash"]["relative_path"], "transcripts/20260101_文章.md")
        self.assertEqual(len(rows), 2, "RSS 那篇要接到已有条目上，不能另造一条")
        new_row = next(r for k, r in rows.items() if k != "guid-hash")
        self.assertEqual(new_row["entry"]["source_type"], "wechat")


if __name__ == "__main__":
    unittest.main()


class ProbeOverallSummaryTests(unittest.TestCase):
    """probe_overall_summary()：给"重新发现"流程用的探测，判断要不要在开始生成前
    把"沿用/重新生成"这个选择露给用户看。见 2026-09-18 那次 bug——重新粘贴同一个
    播放列表链接（不是走「导入目录」）发现新议题、开始生成，命中"有真实旧总结"这个
    条件时会在用户完全没看到任何选择的情况下默默沿用旧总结，新议题没被纳入。
    """

    def _write_manifest(self, output_base_dir, summit_title, overall_summary):
        out_dir = os.path.join(output_base_dir, pipeline.sanitize_filename(summit_title))
        os.makedirs(out_dir, exist_ok=True)
        pipeline._save_manifest(out_dir, {"entries": {}, "overall_summary": overall_summary})

    def test_目录还不存在时探测到没有旧总结(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertFalse(pipeline.probe_overall_summary(root, "全新播放列表"))

    def test_有真实旧总结时探测到True(self):
        with tempfile.TemporaryDirectory() as root:
            self._write_manifest(root, "老节目", "这是一份真正生成成功的大会总结。")
            self.assertTrue(pipeline.probe_overall_summary(root, "老节目"))

    def test_失败占位符不算真实旧总结(self):
        with tempfile.TemporaryDirectory() as root:
            self._write_manifest(root, "上次生成失败的节目", "_（大会总结生成失败：timeout）_")
            self.assertFalse(pipeline.probe_overall_summary(root, "上次生成失败的节目"))

    def test_空字符串不算真实旧总结(self):
        with tempfile.TemporaryDirectory() as root:
            self._write_manifest(root, "空总结的节目", "")
            self.assertFalse(pipeline.probe_overall_summary(root, "空总结的节目"))

    def test_标题决定的目录名和实际生成时一致(self):
        """探测用的路径推导必须和 process_job() 里真正落盘时用的是同一个函数
        （sanitize_filename），否则探测的是另一个不相关的目录，永远探测不到。"""
        with tempfile.TemporaryDirectory() as root:
            title = "Some / Weird : Title?"
            self._write_manifest(root, title, "真实总结")
            self.assertTrue(pipeline.probe_overall_summary(root, title))


class CustomTopicSummaryTests(unittest.TestCase):
    """手选议题生成聚焦总结：不依赖大会/节目总结解析出的"主题索引"，直接按用户
    手工勾出来的 entry_ids 生成一份聚焦总结。"""

    def _seed(self, out_dir, *, with_failed=False):
        entries = {
            "vid1": {"rank": 1, "ok": True, "entry": {"title": "Talk A"},
                    "summary": {"tldr": "要点A"}},
            "vid2": {"rank": 2, "ok": True, "entry": {"title": "Talk B"},
                    "summary": {"tldr": "要点B"}},
        }
        if with_failed:
            entries["vid3"] = {"rank": 3, "ok": False, "entry": {"title": "Talk C（失败）"},
                               "error": "超时"}
        pipeline._save_manifest(out_dir, {"entries": entries})
        return entries

    def test_按手选的_entry_ids_生成_不依赖主题分组(self):
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir)
            with mock.patch.object(pipeline, "_cached_summarize", return_value="正文内容"):
                r = pipeline.generate_custom_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    entry_ids=["vid1", "vid2"], label="我关心的两个",
                    backend="api", api_key="k", model="m", api_base="",
                )
            self.assertEqual(r["count"], 2)
            self.assertEqual(r["relative_path"], os.path.join("topics", "我关心的两个.md"))
            self.assertIn("Talk A", r["content"])
            self.assertIn("Talk B", r["content"])

    def test_不给标题时模型没按格式给标题_退回手选N个(self):
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir)
            with mock.patch.object(pipeline, "_cached_summarize", return_value="正文内容"):
                r = pipeline.generate_custom_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    entry_ids=["vid1", "vid2"], label="  ",  # 只有空白
                    backend="api", api_key="k", model="m", api_base="",
                )
            self.assertIn("手选 2 个", r["content"])
            self.assertEqual(r["relative_path"], os.path.join("topics", "手选 2 个.md"))

    def test_不给标题时用模型概括出的标题(self):
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir)
            with mock.patch.object(
                pipeline, "_cached_summarize",
                return_value="标题：AI 芯片路线之争\n\n### 主题综述\n正文内容",
            ) as mocked:
                r = pipeline.generate_custom_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    entry_ids=["vid1", "vid2"], label="",
                    backend="api", api_key="k", model="m", api_base="",
                )
            self.assertIn("# AI 芯片路线之争", r["content"])
            self.assertEqual(r["relative_path"], os.path.join("topics", "AI 芯片路线之争.md"))
            # 标题行不该在正文里重复出现
            self.assertNotIn("标题：AI 芯片路线之争", r["content"])
            self.assertIn("### 主题综述", r["content"])
            # 用的是自动出标题那份 prompt，不是需要现成 theme_name 的那份
            prompt_used = mocked.call_args[0][0]
            self.assertIn("标题：xxx", prompt_used)

    def test_给了标题时不请模型概括_直接用手填的(self):
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir)
            with mock.patch.object(pipeline, "_cached_summarize", return_value="正文内容") as mocked:
                r = pipeline.generate_custom_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    entry_ids=["vid1", "vid2"], label="我自己起的标题",
                    backend="api", api_key="k", model="m", api_base="",
                )
            self.assertIn("# 我自己起的标题", r["content"])
            prompt_used = mocked.call_args[0][0]
            self.assertNotIn("标题：xxx", prompt_used)

    def test_失败的议题不会被算进去(self):
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir, with_failed=True)
            with mock.patch.object(pipeline, "_cached_summarize", return_value="正文内容"):
                r = pipeline.generate_custom_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    entry_ids=["vid1", "vid2", "vid3"], label="混着选",
                    backend="api", api_key="k", model="m", api_base="",
                )
            self.assertEqual(r["count"], 2)  # vid3 处理失败，不算
            self.assertNotIn("Talk C", r["content"])

    def test_重复的_entry_id_只算一次(self):
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir)
            with mock.patch.object(pipeline, "_cached_summarize", return_value="正文内容"):
                r = pipeline.generate_custom_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    entry_ids=["vid1", "vid1", "vid2"], label="重复测试",
                    backend="api", api_key="k", model="m", api_base="",
                )
            self.assertEqual(r["count"], 2)

    def test_一个都没处理成功时报错(self):
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir, with_failed=True)
            with self.assertRaises(pipeline.SummarizeError):
                pipeline.generate_custom_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    entry_ids=["vid3"], label="只选了失败的",
                    backend="api", api_key="k", model="m", api_base="",
                )

    def test_主题路径的行为在重构后没有变化(self):
        """回归用例：把公共部分抽成 _compose_topic_summary() 之后，原来按主题分组
        生成的路径不能变。"""
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir)
            manifest = pipeline._load_manifest(out_dir)
            manifest["topic_groups"] = {"AI 安全": ["vid1", "vid2"]}
            pipeline._save_manifest(out_dir, manifest)
            with mock.patch.object(pipeline, "_cached_summarize", return_value="正文内容"):
                r = pipeline.generate_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    theme_names=["AI 安全"], backend="api", api_key="k", model="m", api_base="",
                )
            self.assertEqual(r["count"], 2)
            self.assertEqual(r["relative_path"], os.path.join("topics", "AI 安全.md"))

    def test_选的主题在新总结里都没了_说清楚是分组换了并列出现在的主题(self):
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir)
            manifest = pipeline._load_manifest(out_dir)
            manifest["topic_groups"] = {"Nvidia、算力与能源瓶颈": ["vid1"]}
            pipeline._save_manifest(out_dir, manifest)
            with mock.patch.object(pipeline, "_cached_summarize") as mocked, \
                    self.assertRaises(pipeline.SummarizeError) as cm:
                pipeline.generate_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    theme_names=["芯片与算力军备竞赛"], backend="api", api_key="k", model="m", api_base="",
                )
            mocked.assert_not_called()
        msg = str(cm.exception)
        self.assertIn("主题分组换了", msg)
        self.assertIn("Nvidia、算力与能源瓶颈", msg)

    def test_reuse为True且文件已存在时直接读文件_不调模型(self):
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir)
            with mock.patch.object(pipeline, "_cached_summarize", return_value="第一次生成的正文"):
                pipeline.generate_custom_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    entry_ids=["vid1", "vid2"], label="老选择",
                    backend="api", api_key="k", model="m", api_base="",
                )
            with mock.patch.object(pipeline, "_cached_summarize") as mocked:
                r = pipeline.generate_custom_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    entry_ids=["vid1", "vid2"], label="老选择",
                    backend="api", api_key="k", model="m", api_base="", reuse=True,
                )
            mocked.assert_not_called()
            self.assertIn("第一次生成的正文", r["content"])

    def test_reuse为True但文件还不存在时照常生成(self):
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir)
            with mock.patch.object(pipeline, "_cached_summarize", return_value="正文内容") as mocked:
                r = pipeline.generate_custom_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    entry_ids=["vid1", "vid2"], label="第一次选这个标签",
                    backend="api", api_key="k", model="m", api_base="", reuse=True,
                )
            mocked.assert_called_once()
            self.assertIn("正文内容", r["content"])

    def test_reuse为True但留空标题走自动概括时照常调模型(self):
        """自动概括标题那条路没法提前知道文件名，reuse 对它不生效，不会误判成
        "文件不存在所以直接跳过复用逻辑走正常生成"之外的任何奇怪行为。"""
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir)
            with mock.patch.object(pipeline, "_cached_summarize", return_value="正文内容") as mocked:
                r = pipeline.generate_custom_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    entry_ids=["vid1", "vid2"], label="",
                    backend="api", api_key="k", model="m", api_base="", reuse=True,
                )
            mocked.assert_called_once()
            self.assertIn("正文内容", r["content"])

    def test_reuse为False时强制跳过缓存_不是原样走一遍命中缓存(self):
        """这是这个功能存在的意义：选了"重新生成一遍"，就算勾选和标题都跟上次
        一模一样、提示词逐字相同，也不能只是走一遍普通流程再命中缓存拿回旧文本
        （用户会觉得"重新生成根本没用"）——必须真正把 force=True 传给
        _cached_summarize，让它跳过缓存读取。"""
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir)
            with mock.patch.object(pipeline, "_cached_summarize", return_value="正文") as mocked:
                pipeline.generate_custom_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    entry_ids=["vid1", "vid2"], label="老选择",
                    backend="api", api_key="k", model="m", api_base="", reuse=False,
                )
            self.assertTrue(mocked.call_args.kwargs.get("force"))

    def test_reuse为True时不强制跳过缓存(self):
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir)
            with mock.patch.object(pipeline, "_cached_summarize", return_value="正文") as mocked:
                pipeline.generate_custom_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    entry_ids=["vid1", "vid2"], label="第一次选这个标签",
                    backend="api", api_key="k", model="m", api_base="", reuse=True,
                )
            self.assertFalse(mocked.call_args.kwargs.get("force"))

    def test_主题路径的reuse也能直接读文件(self):
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir)
            manifest = pipeline._load_manifest(out_dir)
            manifest["topic_groups"] = {"AI 安全": ["vid1", "vid2"]}
            pipeline._save_manifest(out_dir, manifest)
            with mock.patch.object(pipeline, "_cached_summarize", return_value="主题总结正文"):
                pipeline.generate_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    theme_names=["AI 安全"], backend="api", api_key="k", model="m", api_base="",
                )
            with mock.patch.object(pipeline, "_cached_summarize") as mocked:
                r = pipeline.generate_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    theme_names=["AI 安全"], backend="api", api_key="k", model="m", api_base="",
                    reuse=True,
                )
            mocked.assert_not_called()
            self.assertIn("主题总结正文", r["content"])


class ProbeTopicSummaryTests(unittest.TestCase):
    """probe_topic_summary()：给"沿用/重新生成"这个选择判断要不要露出来。"""

    def test_目录不存在时返回False(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertFalse(pipeline.probe_topic_summary(root, "随便什么标签"))

    def test_标题留空时直接返回False(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertFalse(pipeline.probe_topic_summary(root, "   "))

    def test_文件已生成时返回True(self):
        with tempfile.TemporaryDirectory() as out_dir:
            topics_dir = os.path.join(out_dir, "topics")
            os.makedirs(topics_dir, exist_ok=True)
            with open(os.path.join(topics_dir, "老选择.md"), "w", encoding="utf-8") as f:
                f.write("# 老选择\n\n正文")
            self.assertTrue(pipeline.probe_topic_summary(out_dir, "老选择"))

    def test_文件名推导和真正生成时用的是同一个函数(self):
        with tempfile.TemporaryDirectory() as out_dir:
            label = "Some / Weird : Label?"
            topics_dir = os.path.join(out_dir, "topics")
            os.makedirs(topics_dir, exist_ok=True)
            fname = pipeline.sanitize_filename(label, 80) + ".md"
            with open(os.path.join(topics_dir, fname), "w", encoding="utf-8") as f:
                f.write("正文")
            self.assertTrue(pipeline.probe_topic_summary(out_dir, label))


class ProbeCustomTopicSummaryTests(unittest.TestCase):
    """probe_custom_topic_summary()：手选议题那条路标题常年留空（走 AI 自动概括），
    单靠 label 探测不到任何东西——这组测试专门覆盖"标题留空、靠 entry_ids 查记录"
    这条路径，是之前那次真实使用中发现的缺口：生成过一次之后，标题没填就永远
    探测不到已有文件，"沿用/重新生成"的选择也就永远不会出现。"""

    def _seed(self, out_dir):
        pipeline._save_manifest(out_dir, {"entries": {
            "vid1": {"rank": 1, "ok": True, "entry": {"title": "Talk A"}, "summary": {"tldr": "x"}},
            "vid2": {"rank": 2, "ok": True, "entry": {"title": "Talk B"}, "summary": {"tldr": "y"}},
        }})

    def test_标题手填时和probe_topic_summary行为一致(self):
        with tempfile.TemporaryDirectory() as out_dir:
            topics_dir = os.path.join(out_dir, "topics")
            os.makedirs(topics_dir, exist_ok=True)
            with open(os.path.join(topics_dir, "手填的标题.md"), "w", encoding="utf-8") as f:
                f.write("正文")
            r = pipeline.probe_custom_topic_summary(out_dir, ["vid1", "vid2"], "手填的标题")
            self.assertEqual(r, {"exists": True, "label": "手填的标题"})

    def test_标题留空且从没生成过时返回False(self):
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir)
            r = pipeline.probe_custom_topic_summary(out_dir, ["vid1", "vid2"], "")
            self.assertEqual(r, {"exists": False, "label": ""})

    def test_标题留空但这批议题生成过_能查到记录并探测到文件(self):
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir)
            with mock.patch.object(
                pipeline, "_cached_summarize",
                return_value="标题：真实概括出的标题\n\n正文",
            ):
                pipeline.generate_custom_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    entry_ids=["vid1", "vid2"], label="",
                    backend="api", api_key="k", model="m", api_base="",
                )
            r = pipeline.probe_custom_topic_summary(out_dir, ["vid1", "vid2"], "")
            self.assertEqual(r, {"exists": True, "label": "真实概括出的标题"})

    def test_entry_ids顺序不影响查到同一条记录(self):
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir)
            with mock.patch.object(
                pipeline, "_cached_summarize", return_value="标题：某个标题\n\n正文",
            ):
                pipeline.generate_custom_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    entry_ids=["vid1", "vid2"], label="",
                    backend="api", api_key="k", model="m", api_base="",
                )
            r = pipeline.probe_custom_topic_summary(out_dir, ["vid2", "vid1"], "")
            self.assertEqual(r, {"exists": True, "label": "某个标题"})

    def test_reuse为True且标题留空但有记录时直接读文件_不调模型(self):
        with tempfile.TemporaryDirectory() as out_dir:
            self._seed(out_dir)
            with mock.patch.object(
                pipeline, "_cached_summarize", return_value="标题：记住的标题\n\n第一次的正文",
            ):
                pipeline.generate_custom_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    entry_ids=["vid1", "vid2"], label="",
                    backend="api", api_key="k", model="m", api_base="",
                )
            with mock.patch.object(pipeline, "_cached_summarize") as mocked:
                r = pipeline.generate_custom_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    entry_ids=["vid1", "vid2"], label="",
                    backend="api", api_key="k", model="m", api_base="", reuse=True,
                )
            mocked.assert_not_called()
            self.assertIn("第一次的正文", r["content"])
            self.assertIn("记住的标题", r["content"])

    def test_不同的entry_ids选择不会串到别的记录(self):
        with tempfile.TemporaryDirectory() as out_dir:
            pipeline._save_manifest(out_dir, {"entries": {
                "vid1": {"rank": 1, "ok": True, "entry": {"title": "Talk A"}, "summary": {"tldr": "x"}},
                "vid2": {"rank": 2, "ok": True, "entry": {"title": "Talk B"}, "summary": {"tldr": "y"}},
                "vid3": {"rank": 3, "ok": True, "entry": {"title": "Talk C"}, "summary": {"tldr": "z"}},
            }})
            with mock.patch.object(
                pipeline, "_cached_summarize", return_value="标题：第一批的标题\n\n正文",
            ):
                pipeline.generate_custom_topic_summary(
                    out_dir=out_dir, summit_title="测试大会", content_type="summit",
                    entry_ids=["vid1", "vid2"], label="",
                    backend="api", api_key="k", model="m", api_base="",
                )
            r = pipeline.probe_custom_topic_summary(out_dir, ["vid1", "vid3"], "")
            self.assertEqual(r, {"exists": False, "label": ""})


class ListManifestEntriesTests(unittest.TestCase):
    def test_按_rank_排序_含成功和失败的(self):
        with tempfile.TemporaryDirectory() as out_dir:
            pipeline._save_manifest(out_dir, {"entries": {
                "b": {"rank": 2, "ok": True, "entry": {"title": "第二个"}},
                "a": {"rank": 1, "ok": False, "entry": {"title": "第一个"}},
            }})
            entries = pipeline.list_manifest_entries(out_dir)
            self.assertEqual([e["id"] for e in entries], ["a", "b"])
            self.assertEqual(entries[0]["ok"], False)
            self.assertEqual(entries[1]["ok"], True)

    def test_空目录返回空列表(self):
        with tempfile.TemporaryDirectory() as out_dir:
            self.assertEqual(pipeline.list_manifest_entries(out_dir), [])


class PlainArticleTranscriptRenderTests(unittest.TestCase):
    """RSS/公众号这类文章来源没有真实的语音时间戳（全篇段落时间戳都是 0），
    渲染时不该像播客一样在每段前面都摆一个没意义的"[0:00]"——见用户反馈
    "直接呈现文章内容就可以，不用像播客一样"。"""

    _ARTICLE_ENTRY = {
        "title": "测试文章", "url": "https://example.com/a", "duration": 0,
        "source_type": "rss",
    }

    def test_全篇时间戳都是0时不渲染时间戳标记行(self):
        md = pipeline.render_transcript_md(
            self._ARTICLE_ENTRY, "测试节目", [(0.0, "第一段。"), (0.0, "第二段。")],
            None, "en", content_type="series",
        )
        self.assertNotIn("**[0:00]", md)
        self.assertIn("第一段。", md)
        self.assertIn("第二段。", md)

    def test_有真实时间戳时仍然渲染时间戳标记行(self):
        # 回归保护：这条改动只该影响全篇都是 0 占位的文章类来源，YouTube/播客
        # 真正带时间信息的转写不该受影响。
        entry = {**self._ARTICLE_ENTRY, "source_type": None}
        md = pipeline.render_transcript_md(
            entry, "测试节目", [(0.0, "开场。"), (63.0, "第二段。")], None, "en",
        )
        self.assertIn("**[0:00]", md)
        self.assertIn("**[1:03]", md)

    def test_纯文章渲染出来的文件能被重新解析回同样的段落(self):
        paragraphs = [(0.0, "第一段正文。"), (0.0, "第二段正文。")]
        md = pipeline.render_transcript_md(
            self._ARTICLE_ENTRY, "测试节目", paragraphs, None, "en", content_type="series",
        )
        parsed_paragraphs, speakers, speaker_mode = pipeline._parse_transcript_body(md)
        self.assertEqual(parsed_paragraphs, paragraphs)
        self.assertIsNone(speakers)
        self.assertIsNone(speaker_mode)

    def test_没有时间戳的对话转写_发言人标题不会变成正文(self):
        # Substack 的转写没有章节时间时时间戳全是 0：不写时间戳行，但发言人标题还在
        entry = {"id": "s1", "title": "T", "url": "https://x.substack.com/p/t", "duration": 60,
                 "source_type": "substack"}
        paragraphs = [(0.0, "大家好。"), (0.0, "你好。"), (0.0, "开始吧。")]
        speakers = ["Alice", "Bob", "Bob"]
        md = pipeline.render_transcript_md(entry, "节目", paragraphs, None, "zh", speakers=speakers,
                                           speaker_mode="multi", content_type="series")
        parsed, got_speakers, mode = pipeline._parse_transcript_body(md)
        self.assertEqual(parsed, paragraphs)
        self.assertEqual(got_speakers, speakers)
        self.assertEqual(mode, "multi")
        self.assertIn("- 转写语言：zh", md)

    def test_复用文字记录时的语言_老文件按正文判断(self):
        zh_paras = [(0.0, "这是一期中文播客，讲的是推理成本。")] * 3
        self.assertEqual(pipeline._transcript_lang_from_file("# T\n\n## 文字记录\n", zh_paras, ["en"]), "zh")
        self.assertEqual(pipeline._transcript_lang_from_file("- 转写语言：ja\n", zh_paras, ["en"]), "ja")
        en_paras = [(0.0, "This is an English podcast about inference costs.")] * 3
        self.assertEqual(pipeline._transcript_lang_from_file("- 字幕来源：YouTube 自动生成字幕（en-orig），已去重整理",
                                                             en_paras, ["zh"]), "en-orig")
        # 字幕标的是英文、内容却是中文（上传者标错了）：按中文
        self.assertEqual(pipeline._transcript_lang_from_file("- 字幕来源：YouTube 上传者提供的字幕（en-US），已去重整理",
                                                             zh_paras, ["en"]), "zh")
        self.assertEqual(pipeline._transcript_lang_from_file("", [(0.0, "english words only")], ["en"]), "en")


class FetchSingleEntryTests(unittest.TestCase):
    """从剪贴板批量提取链接场景：整份列表/订阅源类链接该被跳过并说明原因，
    不能被当成"一条"内容展开或者被通用文章抓取逻辑误吞。"""

    def test_youtube播放列表链接被跳过(self):
        entry, reason = pipeline.fetch_single_entry("https://www.youtube.com/playlist?list=PLxxx")
        self.assertIsNone(entry)
        self.assertIn("播放列表", reason)

    def test_youtube单条视频链接解析成一条entry(self):
        fake_playlist = {"entries": [{"id": "abc123", "title": "测试视频"}]}
        with mock.patch.object(pipeline, "_fetch_youtube_playlist", return_value=fake_playlist) as fake:
            entry, reason = pipeline.fetch_single_entry("https://www.youtube.com/watch?v=abc123def45&list=PLxxx")
        fake.assert_called_once_with("https://www.youtube.com/watch?v=abc123def45")
        self.assertIsNone(reason)
        self.assertEqual(entry["title"], "测试视频")

    def test_apple_podcast节目主页链接被跳过(self):
        entry, reason = pipeline.fetch_single_entry("https://podcasts.apple.com/us/podcast/x/id123")
        self.assertIsNone(entry)
        self.assertIn("不是单集", reason)

    def test_rss订阅源链接被跳过(self):
        entry, reason = pipeline.fetch_single_entry("https://example.com/feed.xml")
        self.assertIsNone(entry)
        self.assertIn("订阅源", reason)

    def test_微信文章链接解析失败时给出人话原因(self):
        with mock.patch("core.sources._http_get", side_effect=OSError("boom")):
            entry, reason = pipeline.fetch_single_entry("https://mp.weixin.qq.com/s/x")
        self.assertIsNone(entry)
        self.assertIn("解析失败", reason)

    def test_普通网页文章走通用抓取(self):
        fake_entry = {"id": "x", "title": "一篇普通文章", "source_type": "article"}
        with mock.patch("core.sources.fetch_generic_article_entry", return_value=fake_entry):
            entry, reason = pipeline.fetch_single_entry("https://example.com/blog/post-1")
        self.assertIsNone(reason)
        self.assertEqual(entry["title"], "一篇普通文章")


class FetchEntriesFromTextTests(unittest.TestCase):
    def test_混合链接按各自类型解析_失败的进入skipped(self):
        def fake_single(url):
            if "good" in url:
                return {"id": url, "title": url}, None
            return None, "解析失败：故意失败"

        text = "https://example.com/good1 https://example.com/bad https://example.com/good2"
        with mock.patch.object(pipeline, "fetch_single_entry", side_effect=fake_single):
            result = pipeline.fetch_entries_from_text(text)
        self.assertEqual(len(result["entries"]), 2)
        self.assertEqual(len(result["skipped"]), 1)
        self.assertEqual(result["content_type"], "series")
        self.assertEqual(result["entries"][0]["index"], 1)
        self.assertEqual(result["entries"][1]["index"], 2)

    def test_没有链接直接报错(self):
        with self.assertRaises(RuntimeError):
            pipeline.fetch_entries_from_text("这段话里啥链接都没有")

    def test_全部解析失败也报错(self):
        with mock.patch.object(pipeline, "fetch_single_entry", return_value=(None, "解析失败")):
            with self.assertRaises(RuntimeError):
                pipeline.fetch_entries_from_text("https://example.com/a")


class FetchPlaylistFallbackChainTests(unittest.TestCase):
    """既不是 YouTube/Apple Podcast/公众号，路径也没有 RSS 常见后缀的链接——
    依次试 Substack、RSS、sitemap，都不行才报错。"""

    def test_substack和rss都失败就试sitemap(self):
        sitemap_result = {"summit_title": "x", "entries": [], "content_type": "series"}
        with mock.patch.object(pipeline, "_fetch_substack_playlist",
                                side_effect=RuntimeError("不是 Substack")), \
             mock.patch.object(pipeline.sources, "fetch_rss_playlist",
                                side_effect=RuntimeError("不是 RSS")), \
             mock.patch.object(pipeline.sources, "fetch_sitemap_playlist",
                                return_value=sitemap_result) as fake_sitemap:
            result = pipeline.fetch_playlist("https://example.com/news")
        fake_sitemap.assert_called_once_with("https://example.com/news", fetch_bodies=True)
        self.assertEqual(result, sitemap_result)

    def test_三条路都失败时抛出substack的报错(self):
        with mock.patch.object(pipeline, "_fetch_substack_playlist",
                                side_effect=RuntimeError("原始报错：确认链接有效")), \
             mock.patch.object(pipeline.sources, "fetch_rss_playlist",
                                side_effect=RuntimeError("不是 RSS")), \
             mock.patch.object(pipeline.sources, "fetch_sitemap_playlist",
                                side_effect=RuntimeError("没有 sitemap")):
            with self.assertRaises(RuntimeError) as ctx:
                pipeline.fetch_playlist("https://example.com/news")
        self.assertIn("原始报错", str(ctx.exception))

    def test_rss能解析就不会走到sitemap(self):
        rss_result = {"summit_title": "x", "entries": [], "content_type": "series"}
        with mock.patch.object(pipeline, "_fetch_substack_playlist",
                                side_effect=RuntimeError("不是 Substack")), \
             mock.patch.object(pipeline.sources, "fetch_rss_playlist", return_value=rss_result), \
             mock.patch.object(pipeline.sources, "fetch_sitemap_playlist") as fake_sitemap:
            result = pipeline.fetch_playlist("https://example.com/news")
        fake_sitemap.assert_not_called()
        self.assertEqual(result, rss_result)


class YouTubeLinkTests(unittest.TestCase):
    """YouTube 链接按主机名整段比对，交给 yt-dlp 的是自己拼的规范链接。"""
    VID = "dQw4w9WgXcQ"

    def test_各种写法都规范成同一种链接(self):
        v = self.VID
        cases = {
            f"https://www.youtube.com/watch?v={v}": f"https://www.youtube.com/watch?v={v}",
            f"http://youtube.com/watch?feature=share&v={v}&t=42s": f"https://www.youtube.com/watch?v={v}",
            f"https://m.youtube.com/watch?v={v}": f"https://www.youtube.com/watch?v={v}",
            f"https://music.youtube.com/watch?v={v}": f"https://www.youtube.com/watch?v={v}",
            f"https://youtu.be/{v}?si=abc": f"https://www.youtube.com/watch?v={v}",
            f"youtu.be/{v}": f"https://www.youtube.com/watch?v={v}",
            f"https://www.youtube.com/shorts/{v}": f"https://www.youtube.com/watch?v={v}",
            f"https://www.youtube.com/live/{v}?feature=share": f"https://www.youtube.com/watch?v={v}",
            f"https://www.youtube-nocookie.com/embed/{v}": f"https://www.youtube.com/watch?v={v}",
            f"https://WWW.YouTube.com./watch?v={v}": f"https://www.youtube.com/watch?v={v}",
            "https://www.youtube.com/playlist?list=PLabc_-123": "https://www.youtube.com/playlist?list=PLabc_-123",
            "https://www.youtube.com/watch?list=PLabc": "https://www.youtube.com/playlist?list=PLabc",
            f"https://www.youtube.com/watch?v={v}&list=PLabc": f"https://www.youtube.com/watch?v={v}&list=PLabc",
            "https://www.youtube.com/@a16z": "https://www.youtube.com/@a16z",
            "https://www.youtube.com/@a16z/videos?view=0": "https://www.youtube.com/@a16z/videos",
            "https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv/streams":
                "https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv/streams",
            "https://www.youtube.com/c/SomeName/weird": "https://www.youtube.com/c/SomeName",
        }
        for raw, want in cases.items():
            self.assertEqual(pipeline.parse_youtube_url(raw).url, want, raw)
        link = pipeline.parse_youtube_url(f"https://youtu.be/{v}")
        self.assertEqual((link.video_id, link.playlist_id), (v, None))

    def test_长得像的假域名不算YouTube(self):
        for raw in (f"https://youtube.com.evil.net/watch?v={self.VID}", f"https://evil-youtube.com/watch?v={self.VID}",
                    f"https://notyoutube.com/watch?v={self.VID}", f"https://youtu.be.evil.net/{self.VID}",
                    f"https://evil.net/?u=youtube.com/watch?v={self.VID}",
                    f"https://www.youtube.com@evil.net/watch?v={self.VID}"):
            self.assertIsNone(pipeline.parse_youtube_url(raw), raw)

    def test_怪协议和认不出的路径直接报错(self):
        for raw in (f"file://www.youtube.com/watch?v={self.VID}", f"ftp://youtu.be/{self.VID}",
                    "https://www.youtube.com/watch?v=short", f"https://www.youtube.com/watch?v={self.VID}x",
                    "https://www.youtube.com/watch?v=abc/../../x1", "https://youtu.be/",
                    "https://www.youtube.com/feed/subscriptions", "https://www.youtube.com/",
                    "https://www.youtube.com/playlist?list=PL%2F..%2Fx"):
            with self.assertRaises(pipeline.NotYouTubeLink, msg=raw):
                pipeline.parse_youtube_url(raw)

    def test_假域名走普通来源的路子_不进yt_dlp(self):
        with mock.patch.object(pipeline, "_fetch_youtube_playlist") as fake_yt, \
             mock.patch.object(pipeline, "_fetch_substack_playlist", side_effect=RuntimeError("不是 Substack")), \
             mock.patch.object(pipeline.sources, "fetch_rss_playlist", side_effect=RuntimeError("不是 RSS")), \
             mock.patch.object(pipeline.sources, "fetch_sitemap_playlist", side_effect=RuntimeError("没有")):
            with self.assertRaises(RuntimeError):
                pipeline.fetch_playlist(f"https://youtube.com.evil.net/watch?v={self.VID}")
        fake_yt.assert_not_called()

    def test_交给yt_dlp的是规范链接(self):
        ydl = mock.MagicMock()
        ydl.__enter__.return_value = ydl
        ydl.extract_info.return_value = {"id": self.VID, "title": "t"}
        with mock.patch.object(pipeline.yt_dlp, "YoutubeDL", return_value=ydl):
            pipeline.fetch_playlist(f"https://youtu.be/{self.VID}?si=tracking")
            with self.assertRaises(pipeline.NotYouTubeLink):
                pipeline._fetch_youtube_playlist(f"https://youtube.com.evil.net/watch?v={self.VID}")
            with self.assertRaises(pipeline.NotYouTubeLink):
                pipeline.fetch_subtitle_languages("https://www.youtube.com/playlist?list=PLx")
        self.assertEqual([c.args[0] for c in ydl.extract_info.call_args_list],
                         [f"https://www.youtube.com/watch?v={self.VID}"])

    def test_单条链接里视频id不对时给出原因(self):
        entry, reason = pipeline.fetch_single_entry("https://www.youtube.com/watch?v=bad")
        self.assertIsNone(entry)
        self.assertIn("视频 id", reason)

    def test_字幕下载不认带路径字符的id(self):
        with mock.patch.object(pipeline.yt_dlp, "YoutubeDL") as ydl, tempfile.TemporaryDirectory() as d:
            self.assertIsNone(pipeline.download_subtitle("../../etc/x", d, ["en"]))
            self.assertIsNone(pipeline.download_subtitle("abc&list=PL", d, ["en"]))
        ydl.assert_not_called()


class ArticleEntryIdTests(unittest.TestCase):
    def test_文章链接算出的id和发现阶段一致(self):
        from core import sources
        url = "https://example.com/blog/post-1?utm=x"
        self.assertEqual(pipeline._extract_entry_id(url), sources._stable_id(url))
        self.assertEqual(pipeline._extract_entry_id("https://www.youtube.com/watch?v=abcdefghijk"), "abcdefghijk")

    def test_手动改过文件名的_RSS_文章按链接找回来(self):
        # RSS 条目的 id 来自 guid、从链接算不回来；manifest 里记着链接，按链接也要能对上
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "transcripts"))
            with open(os.path.join(d, "transcripts", "改过名.md"), "w", encoding="utf-8") as f:
                f.write("# T\n\n- 链接：https://example.com/p/1\n\n正文\n")
            manifest = {"entries": {"guid-hash": {
                "entry": {"id": "guid-hash", "title": "T", "url": "https://example.com/p/1", "source_type": "rss"},
                "ok": True, "relative_path": "transcripts/旧名.md", "summary": {"tldr": "x", "body": "y"}}}}
            changed, reset = pipeline._repair_manifest_paths(d, manifest)
        self.assertTrue(changed)
        self.assertEqual(reset, 0)
        self.assertEqual(manifest["entries"]["guid-hash"]["relative_path"], "transcripts/改过名.md")


class InferSpeakersBatchTests(unittest.TestCase):
    def test_超长圆桌分批标注_编号全局连续_后半段不再全是未知(self):
        paras = [(float(i), f"para {i} " + "x" * 600) for i in range(1, 401)]   # ≈ 24 万字符
        prompts = []

        def fake(prompt, *_a, **_kw):
            prompts.append(prompt)
            nums = [int(m) for m in __import__("re").findall(r"^\[(\d+)\]", prompt, __import__("re").M)]
            return "\n".join(f"{n}: {'Alice' if n % 2 else 'Bob'}" for n in nums)

        with mock.patch.object(pipeline, "summarize", side_effect=fake):
            labels = pipeline.infer_speakers(paras, "T", "", "api", "k", "m")
        self.assertGreaterEqual(len(prompts), 3)
        self.assertEqual(len(labels), 400)
        self.assertEqual(labels[400], "Bob")
        self.assertIn("Alice", prompts[1])   # 后一批带着前面认出来的名字


class InferSpeakersLocalModelTests(unittest.TestCase):
    def test_本地Ollama模型上下文小_分批更细(self):
        paras = [(float(i), f"para {i} " + "x" * 600) for i in range(1, 401)]   # ≈ 24 万字符
        prompts = []

        def fake(prompt, *_a, **_kw):
            prompts.append(prompt)
            nums = [int(m) for m in __import__("re").findall(r"^\[(\d+)\]", prompt, __import__("re").M)]
            return "\n".join(f"{n}: A" for n in nums)

        with mock.patch.object(pipeline, "summarize", side_effect=fake):
            labels = pipeline.infer_speakers(paras, "T", "", "ollama", "", "qwen")
        self.assertEqual(len(labels), 400)
        self.assertTrue(all(len(p) < pipeline.SPEAKER_LABEL_BATCH_CHARS_LOCAL + 3000 for p in prompts))
        self.assertGreaterEqual(len(prompts), 12)


class InferSpeakersShortParagraphTests(unittest.TestCase):
    def test_语音识别的短段落_每批段数封顶_回答不会超出输出上限(self):
        paras = [(float(i), "短短一句话" * 30) for i in range(1, 1258)]   # 1257 段、每段 150 字
        calls = []

        def fake(prompt, *_a, **kw):
            nums = [int(m) for m in re.findall(r"^\[(\d+)\]", prompt, re.M)]
            calls.append((len(nums), kw.get("max_tokens")))
            return "\n".join(f"{n}: 甲" for n in nums)

        with mock.patch.object(pipeline, "summarize", side_effect=fake):
            labels = pipeline.infer_speakers(paras, "T", "", "api", "k", "m")
        self.assertEqual(len(labels), 1257)
        self.assertTrue(all(n <= pipeline.SPEAKER_LABEL_BATCH_PARAS and mt >= 4000 for n, mt in calls))


class SubstackTranscriptSpeakerTests(unittest.TestCase):
    def test_粗体人名后面跟时间戳也算发言人标记_时间取这一句的(self):
        html = ("<h2>Transcript</h2><h3>00:00:00 – Intro</h3>"
                "<p><strong>Dwarkesh Patel </strong><em>00:00:00</em></p><p>Welcome.</p>"
                "<p><strong>Andrej Karpathy </strong><em>01:02:07</em></p><p>Thanks.</p>"
                "<p><strong>Bold claim</strong> followed by more words.</p>"
                "<p><strong>Dwarkesh Patel</strong></p><p>Next question.</p>")
        r = pipeline._parse_substack_transcript_html(html)
        self.assertEqual(r["speakers"], ["Dwarkesh Patel", "Andrej Karpathy", "Andrej Karpathy", "Dwarkesh Patel"])
        self.assertEqual([t for t, _ in r["paragraphs"]], [0.0, 3727.0, 3727.0, 3727.0])
        self.assertEqual(r["paragraphs"][2][1], "Bold claim followed by more words.")


class InferSpeakersBatchAnswerTests(unittest.TestCase):
    PARAS = [(float(i), "短短一句话" * 30) for i in range(1, 401)]   # 两批：1-200、201-400

    def test_提示里的格式示例用这一批自己的编号(self):
        prompts = []

        def fake(prompt, *_a, **_kw):
            prompts.append(prompt)
            nums = [int(m) for m in re.findall(r"^\[(\d+)\]", prompt, re.M)]
            return "\n".join(f"{n}: 甲" for n in nums)

        with mock.patch.object(pipeline, "summarize", side_effect=fake):
            pipeline.infer_speakers(self.PARAS, "T", "", "api", "k", "m")
        self.assertIn("第 201 到第 400 段（共 200 段）", prompts[1])
        self.assertIn("\n201: <发言人>\n202: <发言人>\n...\n400: <发言人>", prompts[1])

    def test_后面一批从1重新编号_换算回全文编号(self):
        def fake(prompt, *_a, **_kw):
            nums = [int(m) for m in re.findall(r"^\[(\d+)\]", prompt, re.M)]
            return "\n".join(f"{i}: {'乙' if nums[0] > 1 else '甲'}" for i in range(1, len(nums) + 1))

        with mock.patch.object(pipeline, "summarize", side_effect=fake):
            labels = pipeline.infer_speakers(self.PARAS, "T", "", "api", "k", "m")
        self.assertEqual(len(labels), 400)
        self.assertEqual((labels[200], labels[201], labels[400]), ("甲", "乙", "乙"))

    def test_先写解释只答了一部分_重问一次取答得全的(self):
        calls = []

        def fake(prompt, *_a, **_kw):
            calls.append(prompt)
            nums = [int(m) for m in re.findall(r"^\[(\d+)\]", prompt, re.M)]
            if len(calls) == 1:
                return "这段对话主要是问答，我按语气区分如下：\n" + "\n".join(f"{n}: 甲" for n in nums[:50])
            return "\n".join(f"{n}: 甲" for n in nums)

        with mock.patch.object(pipeline, "summarize", side_effect=fake):
            labels = pipeline.infer_speakers(self.PARAS[:200], "T", "", "api", "k", "m")
        self.assertEqual(len(calls), 2)
        self.assertIn("直接从「1:」开始写", calls[1])
        self.assertEqual(len(labels), 200)


class InferSpeakersHostNameTests(unittest.TestCase):
    def test_给了主持人姓名_提示里写明_主持人标签换成姓名(self):
        prompts = []

        def fake(prompt, *_a, **_kw):
            prompts.append(prompt)
            return "1: 主持人（小俊）\n2: 谢晨\n3: 主持人"

        paras = [(0.0, "大家好我是小俊"), (5.0, "大家好"), (9.0, "那我们开始")]
        with mock.patch.object(pipeline, "summarize", side_effect=fake):
            labels = pipeline.infer_speakers(paras, "134. 和谢晨聊", "", "api", "k", "m",
                                             show_title="张小珺商业访谈录", host_name="张小珺")
        self.assertIn("所属节目/会议：张小珺商业访谈录", prompts[0])
        self.assertIn("主持人：张小珺", prompts[0])
        self.assertEqual(labels, {1: "张小珺", 2: "谢晨", 3: "张小珺"})

    def test_已有文字记录_主持人标签直接换_不调模型(self):
        with mock.patch.object(pipeline, "summarize") as m:
            out = pipeline.apply_host_name(["主持人（小军）", "阳萌", "主持人（小军）"], [(0.0, "a")] * 3,
                                           "张小珺", "张小珺商业访谈录", "api", "k", "m")
        self.assertEqual(out, ["张小珺", "阳萌", "张小珺"])
        m.assert_not_called()

    def test_已有文字记录_主持人被标成听错的名字_问模型认出来(self):
        prompts = []

        def fake(prompt, *_a, **_kw):
            prompts.append(prompt)
            return "【小俊】"   # 模型常照着提示里的写法带上括号

        paras = [(0.0, "大家好我是小俊"), (5.0, "我是谢晨"), (9.0, "那我们开始")]
        with mock.patch.object(pipeline, "summarize", side_effect=fake):
            out = pipeline.apply_host_name(["小俊", "谢晨", "小俊"], paras, "张小珺", "张小珺商业访谈录",
                                           "api", "k", "m")
        self.assertEqual(out, ["张小珺", "谢晨", "张小珺"])
        self.assertIn("【小俊】\n大家好我是小俊\n那我们开始", prompts[0])

    def test_已有文字记录_模型认不出或姓名已在就不动(self):
        with mock.patch.object(pipeline, "summarize", return_value="无"):
            self.assertEqual(pipeline.apply_host_name(["甲", "乙"], [(0.0, "a")] * 2, "张小珺", "节目",
                                                      "api", "k", "m"), ["甲", "乙"])
        with mock.patch.object(pipeline, "summarize") as m:
            pipeline.apply_host_name(["张小珺", "乙"], [(0.0, "a")] * 2, "张小珺", "节目", "api", "k", "m")
        m.assert_not_called()

    def test_没给姓名时照旧(self):
        with mock.patch.object(pipeline, "summarize", return_value="1: 主持人"):
            labels = pipeline.infer_speakers([(0.0, "hi")], "T", "", "api", "k", "m")
        self.assertEqual(labels, {1: "主持人"})


class SpeechChunkFaithfulnessTests(unittest.TestCase):
    def test_多人对话_提示里给出发言人名单_生成后统一标签写法(self):
        prompts = []

        def fake(prompt, *a, **kw):
            prompts.append(prompt)
            return ("**[小俊]**：你怎么看？\n\n**发言人：柯丽一鸣**：我觉得可以。\n\n"
                    "**柯丽一鸣（嘉宾）**：还有一点。\n\n**发言人A**：认不出的不动。")

        paragraphs = [(0.0, "你怎么看"), (5.0, "我觉得可以还有一点")]
        with mock.patch.object(pipeline, "_cached_summarize", side_effect=fake):
            text, _ = pipeline.generate_speech_script(
                {"title": "T"}, paragraphs, ["小俊", "柯丽一鸣"], "multi", "zh", "zh",
                backend="api", api_key="k", model="m")
        self.assertIn("本期发言人只有：小俊、柯丽一鸣", prompts[0])
        self.assertEqual(re.findall(r"^\*\*([^*]+)\*\*", text, re.M), ["小俊", "柯丽一鸣", "柯丽一鸣", "发言人A"])

    def test_未知发言人不进名单(self):
        self.assertEqual(pipeline._speech_speaker_names(["甲", "未知发言人", "乙", "甲"]), ["甲", "乙"])
        self.assertNotIn("发言人只有", pipeline._speech_speaker_instruction("zh", "中文", ["甲"]))

    def test_中文整理被压成摘要就提醒重来_取更长的_去掉块边截断说明(self):
        chunk = "我们" * 1000          # 2000 个汉字
        prompts = []

        def fake(prompt, *a, **kw):
            prompts.append((prompt, kw.get("force")))
            return "简短摘要（注：原文在此处截断）" if len(prompts) == 1 else "完整整理" * 450 + "……（此处记录中断）"

        with mock.patch.object(pipeline, "_cached_summarize", side_effect=fake):
            out = pipeline._script_from_chunks(
                {"title": "T"}, [chunk, chunk][:1], pipeline.SPEECH_SCRIPT_PROMPT_ZH, "", "中文", "",
                max_tokens=100, timeout=10, backend="ollama", api_key="", model="m", api_base="", min_ratio=0.6)
        self.assertEqual(len(prompts), 2)
        self.assertTrue(prompts[1][1] and "不是摘要" in prompts[1][0])
        self.assertTrue(out.startswith("完整整理") and "中断" not in out)

    def test_篇幅正常时不重来(self):
        with mock.patch.object(pipeline, "_cached_summarize", return_value="整理" * 900) as m:
            pipeline._script_from_chunks(
                {"title": "T"}, ["我们" * 1000], pipeline.SPEECH_SCRIPT_PROMPT_ZH, "", "中文", "",
                max_tokens=100, timeout=10, backend="api", api_key="k", model="m", api_base="", min_ratio=0.6)
        self.assertEqual(m.call_count, 1)

    def test_中文整理稿里整句英文译成中文_其余段落不动_删了中文的不用(self):
        text = ("# 小标题 with many English words in this heading here\n\n"
                "**苏煜**：他说 He just does not care about these permissions at all，这很关键。\n\n"
                "纯中文段落，Agent 一词保留。\n\n"
                "**主持人**：Actually if we summarize the content we are discussing now 我们在讨论记忆。")
        prompts = []

        def fake(prompt, *a, **kw):
            prompts.append(prompt)
            return ("[1] **苏煜**: 他说他根本不在乎这些权限，这很关键。\n\n"
                    "[2] **主持人**：其实总结一下。")   # 第 2 段把中文删了
        with mock.patch.object(pipeline, "_cached_summarize", side_effect=fake):
            out = pipeline.translate_english_stretches(text, "ollama", "", "m")
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("纯中文段落", prompts[0])
        self.assertNotIn("小标题", prompts[0])
        paras = out.split("\n\n")
        self.assertEqual(paras[1], "**苏煜**：他说他根本不在乎这些权限，这很关键。")
        self.assertEqual(paras[2], "纯中文段落，Agent 一词保留。")
        self.assertIn("Actually if we summarize", paras[3])

    def test_小结按行处理_口语英文词也换_一级标题和改坏链接的行不动(self):
        text = ("# 142. 雨森的创投观察：Harness\n"
                "### 本期要点\n"
                "- 他觉得这个方向很fancy。\n"
                "#### [0:05](https://youtu.be/x?t=5) 开场与weakly held观点\n"
                "  - 用 OpenAI 的模型。")
        prompts = []

        def fake(prompt, *a, **kw):
            prompts.append(prompt)
            return "[1] - 他觉得这个方向很花哨。\n\n[2] #### [0:05](https://youtu.be/y) 开场与弱持有观点"
        with mock.patch.object(pipeline, "_cached_summarize", side_effect=fake):
            out = pipeline.translate_english_stretches(text, "ollama", "", "m", by_lines=True)
        self.assertNotIn("雨森", prompts[0])
        self.assertEqual(out.split("\n"), [
            "# 142. 雨森的创投观察：Harness", "### 本期要点", "- 他觉得这个方向很花哨。",
            "#### [0:05](https://youtu.be/x?t=5) 开场与weakly held观点", "  - 用 OpenAI 的模型。"])

    def test_中文节目的单集小结提示词要求全中文_外文节目不变(self):
        zh = pipeline.build_series_episode_prompt(role_context="", title="T", duration=600,
                                                 paragraphs=[(0, "我们今天聊一聊机器人" * 20)],
                                                 max_chars=0, summary_length="medium")
        en = pipeline.build_series_episode_prompt(role_context="", title="T", duration=600,
                                                 paragraphs=[(0, "we talk about robots today " * 20)],
                                                 max_chars=0, summary_length="medium")
        self.assertIn("这是中文节目", zh)
        self.assertIn("只写中文译文", zh)
        self.assertNotIn("这是中文节目", en)
        self.assertIn("保留原文，非中文的在后面括号里给出中文翻译", en)

    def test_没有整句英文就不调模型(self):
        with mock.patch.object(pipeline, "_cached_summarize") as m:
            out = pipeline.translate_english_stretches("用 OpenAI 和 Claude Code 写代码。", "ollama", "", "m")
        self.assertEqual(out, "用 OpenAI 和 Claude Code 写代码。")
        m.assert_not_called()
