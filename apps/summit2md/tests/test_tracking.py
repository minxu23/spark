"""「信息跟进」的新流程：轻量检查 → 逐条笔记 → 跨订阅的本批简报。"""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from apps.summit2md import pipeline, server, subscriptions_store, tracking
from core import sources

LLM = {"backend": "api", "api_key": "k", "model": "m", "api_base": ""}


class _StoreCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self._patch = mock.patch.object(
            subscriptions_store, "STORE_PATH", os.path.join(self.root, "subscriptions.json"))
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self._tmp.cleanup()

    def add(self, name="AI Insider", url="https://example.com/feed", source_type="rss"):
        return subscriptions_store.add(url=url, name=name, category="海外AI媒体",
                                       output_dir=self.root, source_type=source_type)


class StoreTests(_StoreCase):
    def test_新订阅有固定文件夹_改名不会跟着变(self):
        sub = self.add()
        self.assertEqual(sub["folder"], os.path.join(self.root, "信息跟进", "AI Insider"))
        subscriptions_store.update(sub["id"], {"name": "改了名字"})
        self.assertEqual(subscriptions_store.get(sub["id"])["folder"], sub["folder"])

    def test_老记录没有folder时自动补上(self):
        with open(subscriptions_store.STORE_PATH, "w", encoding="utf-8") as f:
            json.dump([{"id": "x", "url": "u", "name": "旧订阅", "category": "c",
                        "output_dir": "/vault/Spark", "source_type": "rss"}], f)
        item = subscriptions_store.get("x")
        self.assertEqual(item["folder"], os.path.join("/vault/Spark", "信息跟进", "旧订阅"))
        self.assertEqual(item["ignored_ids"], [])
        with open(subscriptions_store.STORE_PATH, encoding="utf-8") as f:
            self.assertIn("folder", json.load(f)[0])

    def test_忽略条目去重并保留顺序(self):
        sub = self.add()
        subscriptions_store.ignore(sub["id"], ["a", "b"])
        subscriptions_store.ignore(sub["id"], ["a", "c"])
        self.assertEqual(subscriptions_store.get(sub["id"])["ignored_ids"], ["b", "a", "c"])


class FindNewTests(_StoreCase):
    def test_已成功的和已忽略的不算新_失败过的带上原因(self):
        sub = self.add()
        os.makedirs(sub["folder"])
        pipeline._save_manifest(sub["folder"], {"entries": {
            "done": {"ok": True}, "failed": {"ok": False, "error": "付费墙"}}})
        subscriptions_store.ignore(sub["id"], ["ignored"])
        sub = subscriptions_store.get(sub["id"])
        entries = [{"id": i, "title": i, "publish_date": d} for i, d in
                   [("done", "20260101"), ("failed", "20260102"), ("ignored", "20260103"), ("fresh", "20260104")]]
        new = tracking.find_new(sub, entries)
        self.assertEqual([e["id"] for e in new], ["fresh", "failed"])
        self.assertEqual(new[1]["last_error"], "付费墙")

    def test_按来源类型直接走对应抓取(self):
        with mock.patch.object(sources, "fetch_rss_playlist", return_value={"entries": []}) as rss:
            tracking.list_entries({"url": "https://x/feed", "source_type": "rss"})
        rss.assert_called_once()
        with mock.patch.object(sources, "fetch_sitemap_playlist", return_value={"entries": []}) as sm:
            tracking.list_entries({"url": "https://x/news", "source_type": "article"})
        sm.assert_called_once_with("https://x/news", fetch_bodies=False)
        with mock.patch.object(pipeline, "fetch_playlist", return_value={"entries": []}) as fp:
            tracking.list_entries({"url": "https://podcasts.apple.com/x/id123", "source_type": "rss"})
        fp.assert_called_once()


class LightSitemapTests(unittest.TestCase):
    def test_只列链接不抓正文_标题从链接推断(self):
        with mock.patch.object(sources, "_discover_sitemap_url", return_value="https://x/sitemap.xml"), \
             mock.patch.object(sources, "_collect_sitemap_urls", return_value=[
                 ("https://x/news/partnering-with-accenture", "2026-09-18"),
             ]), \
             mock.patch.object(sources, "fetch_generic_article_entry") as fetch_body:
            result = sources.fetch_sitemap_playlist("https://x/news", fetch_bodies=False)
        fetch_body.assert_not_called()
        entry = result["entries"][0]
        self.assertEqual(entry["title"], "Partnering with accenture")
        self.assertEqual(entry["publish_date"], "20260918")
        self.assertEqual(entry["id"], sources._stable_id("https://x/news/partnering-with-accenture"))

    def test_没抓过正文的文章条目在处理时才去抓(self):
        entry = {"id": "a1", "url": "https://x/news/a", "source_type": "article", "title": "A"}
        fetched = {"article_content_html": "<p>" + "正文内容。" * 60 + "</p>", "title": "真实标题"}
        with tempfile.TemporaryDirectory() as cache_dir, \
             mock.patch.object(sources, "fetch_generic_article_entry", return_value=fetched):
            got = sources.fetch_source_text(entry, cache_dir)
        self.assertTrue(got["paragraphs"])
        self.assertEqual(entry["title"], "真实标题")


class ProcessAndBriefTests(_StoreCase):
    def setUp(self):
        super().setUp()
        # 连着失败时 run_batch 会探网络：测试里一律不真解析域名
        self._net = mock.patch.object(tracking, "_network_down", return_value=False)
        self._net.start()
        self.addCleanup(self._net.stop)

    def _entries(self):
        return [
            {"id": "e1", "title": "Robotiq 开源工具", "url": "https://x/1", "source_type": "rss",
             "publish_date": "20260923", "rss_content_html": "<p>" + "机器人夹爪软件。" * 30 + "</p>"},
            {"id": "e2", "title": "没有正文的一条", "url": "https://x/2", "source_type": "rss",
             "rss_content_html": ""},
        ]

    def test_整批处理_单条笔记_manifest_跨订阅简报(self):
        sub = self.add()
        calls = []

        def fake_llm(prompt, *a, **kw):
            calls.append(prompt)
            if "资讯主编" in prompt:
                return "主题：Robotiq 夹爪软件开源\n\n## 要点速览\n\n- 夹爪软件开源 [1]\n\n### 机器人\n\nRobotiq 开源了工具 [1][9]。"
            return "TLDR: 夹爪软件开源\n- 要点一\n- 要点二"

        with mock.patch.object(tracking, "list_entries", return_value={"entries": self._entries()}), \
             mock.patch.object(sources, "_fetch_generic_article_paragraphs", return_value=None), \
             mock.patch.object(sources, "_fetch_generic_article_body", return_value=None), \
             mock.patch.object(pipeline, "_cached_summarize", side_effect=fake_llm):
            result = tracking.run_batch([(sub, ["e1", "e2"])], output_dir=self.root, llm=LLM)

        self.assertEqual(result["processed"], 1)
        self.assertEqual(result["failed"][0]["id"], "e2")
        self.assertEqual(len(calls), 2)  # 一条小结 + 一份简报；没正文的那条不调模型

        note = os.path.join(sub["folder"], "20260923_Robotiq 开源工具.md")
        with open(note, encoding="utf-8") as f:
            text = f.read()
        # 剪藏写法：文件头、「## 摘要」（一句话不加粗）、「## 正文」、文末原文链接
        self.assertTrue(text.startswith('---\ntitle: "Robotiq 开源工具"\nsource: "AI Insider"\nurl: "https://x/1"\n'))
        self.assertIn('\ntldr: "夹爪软件开源"\n', text)
        self.assertIn("## 摘要\n\n夹爪软件开源\n\n- 要点一\n- 要点二\n\n## 正文\n\n机器人夹爪软件", text)
        self.assertTrue(text.endswith("\n\n[阅读原文](https://x/1)\n"))
        self.assertNotIn("## 小结", text)

        manifest = pipeline._load_manifest(sub["folder"])["entries"]
        self.assertTrue(manifest["e1"]["ok"])
        self.assertFalse(manifest["e2"]["ok"])
        self.assertEqual(tracking.find_new(sub, self._entries())[0]["id"], "e2")

        brief = result["brief_markdown"]
        self.assertTrue(result["brief_path"].startswith(os.path.join(self.root, "信息跟进", "简报")))
        self.assertTrue(result["brief_path"].endswith(" 信息简报：Robotiq 夹爪软件开源.md"))  # 文件名带这批的主题
        self.assertNotIn("主题：", brief)  # 主题那行不留在正文里
        self.assertTrue(brief.startswith("# 信息简报：Robotiq 夹爪软件开源\n\n生成时间："))  # 标题不带时间
        self.assertRegex(brief, r"\n生成时间：\d{4}年\d{1,2}月\d{1,2}日 \d\d:\d\d。本批 ")   # 日期的写法同复盘
        self.assertEqual(tracking.brief_stamp(time.struct_time((2026, 1, 3, 7, 5, 0, 5, 3, 0))), "2026年1月3日 07:05")
        rel = "../AI Insider/20260923_Robotiq 开源工具.md"
        self.assertIn(f"[\\[1\\]](<{rel}>)", brief)  # 引用编号变成链接
        self.assertIn("[9]", brief)  # 不存在的编号原样保留
        self.assertIn(f"1. [Robotiq 开源工具](<{rel}>) — AI Insider · 2026-09-23", brief)

    def test_再次处理失败时不把成功过的记录改成失败(self):
        sub = self.add()
        with mock.patch.object(tracking, "list_entries", return_value={"entries": self._entries()}), \
             mock.patch.object(pipeline, "_cached_summarize", return_value="TLDR: x\n- y"):
            tracking.run_batch([(sub, ["e1"])], output_dir=self.root, llm=LLM)
        before = pipeline._load_manifest(sub["folder"])["entries"]["e1"]
        self.assertTrue(before["ok"])
        # 手动再勾一次，这次抓正文失败
        with mock.patch.object(tracking, "_fetch_article", side_effect=RuntimeError("429")), \
             mock.patch.object(pipeline, "_cached_summarize", side_effect=AssertionError("不该调模型")):
            res = tracking.process_item(sub, self._entries()[0], llm=LLM, summary_length="medium",
                                        max_chars=0)
        self.assertFalse(res["ok"])
        after = pipeline._load_manifest(sub["folder"])["entries"]["e1"]
        self.assertTrue(after["ok"])
        self.assertEqual(after["relative_path"], before["relative_path"])
        self.assertIn("429", after["last_error"])

    def test_中途停止不出简报_已处理的保留(self):
        sub = self.add()
        entries = self._entries()[:1] + [dict(self._entries()[0], id="e3", title="第三条")]
        seen = []

        def stop_after_first():
            return len(seen) >= 1

        def fake_llm(prompt, *a, **kw):
            seen.append(prompt)
            return "TLDR: x\n- y"

        with mock.patch.object(tracking, "list_entries", return_value={"entries": entries}), \
             mock.patch.object(pipeline, "_cached_summarize", side_effect=fake_llm):
            result = tracking.run_batch([(sub, ["e1", "e3"])], output_dir=self.root, llm=LLM,
                                        stop_flag=stop_after_first)
        self.assertTrue(result["stopped"])
        self.assertIsNone(result["brief_path"])
        self.assertEqual(result["processed"], 1)
        self.assertTrue(pipeline._load_manifest(sub["folder"])["entries"]["e1"]["ok"])

    def test_重试失败条目时它已被挤出源的列表_按manifest里的链接照样处理(self):
        sub = self.add()
        os.makedirs(sub["folder"], exist_ok=True)
        manifest = pipeline._load_manifest(sub["folder"])   # 上次小结失败（HTTP 402）留下的记录
        manifest["entries"]["e1"] = {"entry": self._entries()[0], "ok": False, "error": "小结生成失败：HTTP 402"}
        pipeline._save_manifest(sub["folder"], manifest)
        with mock.patch.object(tracking, "list_entries", return_value={"entries": []}), \
             mock.patch.object(pipeline, "_cached_summarize", return_value="TLDR: x\n- y"):
            result = tracking.run_batch([(sub, ["e1"])], output_dir=self.root, llm=LLM)
        self.assertEqual(result["processed"], 1)
        self.assertTrue(pipeline._load_manifest(sub["folder"])["entries"]["e1"]["ok"])

    def test_条目已经不在源里了记为失败(self):
        sub = self.add()
        with mock.patch.object(tracking, "list_entries", return_value={"entries": []}):
            result = tracking.run_batch([(sub, ["gone"])], output_dir=self.root, llm=LLM)
        self.assertEqual(result["processed"], 0)
        self.assertIn("不在", result["failed"][0]["error"])


    def test_已不在列表里的条目_标题用记录里存的标题(self):
        sub = self.add()
        os.makedirs(sub["folder"], exist_ok=True)
        manifest = pipeline._load_manifest(sub["folder"])
        manifest["entries"]["old"] = {"entry": {"id": "old", "title": "旧文章"}, "ok": False, "error": "x"}
        pipeline._save_manifest(sub["folder"], manifest)
        with mock.patch.object(tracking, "list_entries", return_value={"entries": []}):
            result = tracking.run_batch([(sub, ["old", "gone"])], output_dir=self.root, llm=LLM)
        self.assertEqual([f["title"] for f in result["failed"]], ["旧文章", "gone"])

    def test_取不到列表_每个源只记一条(self):
        sub = self.add()
        with mock.patch.object(tracking, "list_entries", side_effect=OSError("dns")):
            result = tracking.run_batch([(sub, ["a", "b", "c"])], output_dir=self.root, llm=LLM)
        self.assertEqual(len(result["failed"]), 1)
        f = result["failed"][0]
        self.assertEqual((f["kind"], f["count"], f["id"], f["title"]), ("list", 3, "", ""))
        self.assertIn("获取列表失败", f["error"])
        self.assertFalse(result["network_down"])

    def _many_subs(self, n):
        return [self.add(name=f"源{k}", url=f"https://example.com/feed{k}") for k in range(n)]

    def test_连着三个源取不到列表且网络不通_停下整批(self):
        subs = self._many_subs(4)
        lister = mock.Mock(side_effect=OSError("dns"))
        with mock.patch.object(tracking, "list_entries", lister), \
             mock.patch.object(tracking, "_network_down", return_value=True):
            result = tracking.run_batch([(s, ["a", "b"]) for s in subs], output_dir=self.root, llm=LLM)
        self.assertTrue(result["stopped"])
        self.assertTrue(result["network_down"])
        self.assertEqual(lister.call_count, 3)
        self.assertEqual(len(result["failed"]), 3)

    def test_连着失败但网络是通的_每个源都试到(self):
        subs = self._many_subs(4)
        lister = mock.Mock(side_effect=OSError("dns"))
        with mock.patch.object(tracking, "list_entries", lister), \
             mock.patch.object(tracking, "_network_down", return_value=False):
            result = tracking.run_batch([(s, ["a", "b"]) for s in subs], output_dir=self.root, llm=LLM)
        self.assertFalse(result["stopped"])
        self.assertFalse(result["network_down"])
        self.assertEqual(lister.call_count, 4)
        self.assertEqual(len(result["failed"]), 4)

    def test_处理成功一条就清零连续失败计数(self):
        subs = self._many_subs(5)
        ok_entry = self._entries()[0]
        # 源0、1 取不到列表；源2 成功处理一条；源3、4 取不到列表：最长连续失败是 2，不探网络
        def fake_list(sub):
            if sub["name"] == "源2":
                return {"entries": [ok_entry]}
            raise OSError("dns")
        probe = mock.Mock(return_value=True)
        with mock.patch.object(tracking, "list_entries", side_effect=fake_list), \
             mock.patch.object(tracking, "_network_down", probe), \
             mock.patch.object(sources, "_fetch_generic_article_paragraphs", return_value=None), \
             mock.patch.object(sources, "_fetch_generic_article_body", return_value=None), \
             mock.patch.object(pipeline, "_cached_summarize", return_value="TLDR: x\n- y"):
            result = tracking.run_batch(
                [(subs[0], ["a"]), (subs[1], ["a"]), (subs[2], ["e1"]), (subs[3], ["a"]), (subs[4], ["a"])],
                output_dir=self.root, llm=LLM, make_brief=False)
        probe.assert_not_called()
        self.assertEqual(result["processed"], 1)
        self.assertFalse(result["network_down"])
        self.assertEqual(len(result["failed"]), 4)

    def test_一条的_manifest_坏了只算这条失败_其它照常出简报(self):
        good = self.add()
        bad = self.add(name="坏掉的订阅", url="https://example.com/bad")
        os.makedirs(bad["folder"])
        with open(os.path.join(bad["folder"], ".manifest.json"), "w", encoding="utf-8") as f:
            f.write("{坏的 json")

        def fake_list(sub):
            return {"entries": self._entries()[:1]}

        with mock.patch.object(tracking, "list_entries", side_effect=fake_list), \
             mock.patch.object(pipeline, "_cached_summarize", return_value="TLDR: x\n- y"):
            result = tracking.run_batch([(bad, ["e1"]), (good, ["e1"])], output_dir=self.root, llm=LLM)
        self.assertEqual(result["processed"], 1)
        self.assertEqual(result["failed"][0]["sub_name"], "坏掉的订阅")
        self.assertIn("处理失败", result["failed"][0]["error"])
        self.assertTrue(result["brief_path"])

    def test_简报生成失败仍然落一份带清单的简报(self):
        sub = self.add()

        def fake_llm(prompt, *a, **kw):
            if "资讯主编" in prompt:
                raise pipeline.SummarizeError("额度用完了")
            return "TLDR: x\n- y"

        with mock.patch.object(tracking, "list_entries", return_value={"entries": self._entries()[:1]}), \
             mock.patch.object(pipeline, "_cached_summarize", side_effect=fake_llm):
            result = tracking.run_batch([(sub, ["e1"])], output_dir=self.root, llm=LLM)
        self.assertIn("额度用完了", result["brief_error"])
        self.assertIn("1. [Robotiq 开源工具]", result["brief_markdown"])

    def test_简报主题_从第一行拿出来_去掉文件名里不能用的字符(self):
        self.assertEqual(tracking.split_brief_topic("主题：AI 算力/能源\n\n## 要点速览\n- a"),
                         ("AI 算力 能源", "## 要点速览\n- a"))
        self.assertEqual(tracking.split_brief_topic("**主题：** 芯片出口。\n正文")[0], "芯片出口")
        self.assertEqual(tracking.split_brief_topic("## 要点速览\n- a"), ("", "## 要点速览\n- a"))  # 没写主题
        self.assertLessEqual(len(tracking.split_brief_topic("主题：" + "长" * 50)[0]), tracking.BRIEF_TOPIC_MAX)

    def test_简报文件名带主题_同名加序号(self):
        with tempfile.TemporaryDirectory() as d:
            p1 = tracking._write_brief(d, "20260923", "一", "芯片出口")
            p2 = tracking._write_brief(d, "20260923", "二", "芯片出口")
            self.assertEqual(os.path.basename(p1), "20260923 信息简报：芯片出口.md")
            self.assertEqual(os.path.basename(p2), "20260923 信息简报：芯片出口 (2).md")
            self.assertEqual(os.path.basename(tracking._write_brief(d, "20260923", "三")), "20260923 信息简报.md")

    def test_同一分钟的两份简报不会互相覆盖(self):
        with tempfile.TemporaryDirectory() as d:
            p1 = tracking._write_brief(d, "20260923 10.00", "一")
            p2 = tracking._write_brief(d, "20260923 10.00", "二")
            self.assertNotEqual(p1, p2)
            with open(p1, encoding="utf-8") as f:
                self.assertEqual(f.read(), "一")

    def test_同名笔记加序号不覆盖(self):
        sub = self.add()
        twins = [dict(self._entries()[0], id=i) for i in ("e1", "e9")]
        with mock.patch.object(tracking, "list_entries", return_value={"entries": twins}), \
             mock.patch.object(pipeline, "_cached_summarize", return_value="TLDR: x\n- y"):
            tracking.run_batch([(sub, ["e1", "e9"])], output_dir=self.root, llm=LLM)
        names = sorted(n for n in os.listdir(sub["folder"]) if n.endswith(".md"))
        self.assertEqual(names, ["20260923_Robotiq 开源工具.md", "20260923_Robotiq 开源工具_2.md"])

    def test_获取列表失败时这个订阅只记一条失败_带勾选条数(self):
        sub = self.add()
        with mock.patch.object(tracking, "list_entries", side_effect=RuntimeError("超时")):
            result = tracking.run_batch([(sub, ["e1", "e2"])], output_dir=self.root, llm=LLM)
        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(result["failed"][0]["count"], 2)
        self.assertIn("获取列表失败", result["failed"][0]["error"])

    def test_简报阶段停止_不出简报(self):
        sub = self.add()

        def fake_llm(prompt, *a, **kw):
            if "资讯主编" in prompt:
                raise pipeline.Stopped("已停止")
            return "TLDR: x\n- y"

        with mock.patch.object(tracking, "list_entries", return_value={"entries": self._entries()[:1]}), \
             mock.patch.object(pipeline, "_cached_summarize", side_effect=fake_llm):
            result = tracking.run_batch([(sub, ["e1"])], output_dir=self.root, llm=LLM)
        self.assertTrue(result["stopped"])
        self.assertIsNone(result["brief_path"])


class FetchParagraphsTests(unittest.TestCase):
    def test_substack_和_youtube_走各自的抓取(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(pipeline, "fetch_substack_transcript",
                                   return_value={"paragraphs": [(0.0, "对话")]}):
                self.assertEqual(tracking._fetch_paragraphs({"source_type": "substack", "id": "s"}, d), ["对话"])
            vtt = os.path.join(d, "v.vtt")
            with open(vtt, "w", encoding="utf-8") as f:
                f.write("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n字幕一句\n")
            entry = {"source_type": "youtube", "id": "v"}
            with mock.patch.object(pipeline, "download_subtitle",
                                   return_value={"path": vtt, "upload_date": "20260901"}):
                self.assertTrue(tracking._fetch_paragraphs(entry, d))
            self.assertEqual(entry["publish_date"], "20260901")


class YoutubeSubtitleMetaTests(unittest.TestCase):
    def test_字幕缓存命中时仍带回发布日期(self):
        with tempfile.TemporaryDirectory() as d:
            def fake_download(self_, url, download=True):
                with open(os.path.join(d, "vid.en.vtt"), "w", encoding="utf-8") as f:
                    f.write("WEBVTT\n")
                return {"upload_date": "20260915", "description": "嘉宾：张三"}

            with mock.patch.object(pipeline.yt_dlp.YoutubeDL, "extract_info", fake_download):
                first = pipeline.download_subtitle("vid", d, ["en"])
            again = pipeline.download_subtitle("vid", d, ["en"])
        self.assertEqual(first["upload_date"], "20260915")
        self.assertEqual((again["upload_date"], again["description"]), ("20260915", "嘉宾：张三"))


class StoreCorruptTests(_StoreCase):
    def test_文件坏了不当成空列表_不会被下一次添加覆盖(self):
        with open(subscriptions_store.STORE_PATH, "w", encoding="utf-8") as f:
            f.write('[{"id": "x", "url": "u"')  # 写到一半的文件
        with self.assertRaises(subscriptions_store.StoreCorrupt):
            self.add()
        with open(subscriptions_store.STORE_PATH, encoding="utf-8") as f:
            self.assertTrue(f.read().startswith('[{"id": "x"'))
        r = server.app.test_client().get("/api/subscriptions")
        self.assertEqual(r.status_code, 500)
        self.assertIn("订阅列表文件", r.get_json()["error"])

    def test_列表里混进非对象条目时跳过(self):
        with open(subscriptions_store.STORE_PATH, "w", encoding="utf-8") as f:
            json.dump([1, "x", {"id": "ok", "url": "u", "name": "n", "output_dir": self.root}], f)
        self.assertEqual([s["id"] for s in subscriptions_store.list_all()], ["ok"])


class TrackApiTests(_StoreCase):
    def setUp(self):
        super().setUp()
        self.client = server.app.test_client()

    def test_忽略接口(self):
        sub = self.add()
        r = self.client.post(f"/api/subscriptions/{sub['id']}/ignore", json={"entry_ids": ["a"]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(subscriptions_store.get(sub["id"])["ignored_ids"], ["a"])
        self.assertEqual(self.client.post("/api/subscriptions/nope/ignore",
                                          json={"entry_ids": ["a"]}).status_code, 404)

    def test_没勾选任何内容拒绝(self):
        r = self.client.post("/api/track/run", json={"selections": [], "api_key": "k"})
        self.assertEqual(r.status_code, 400)

    def test_启动任务并轮询到完成(self):
        sub = self.add()
        fake_result = {"processed": 1, "failed": [], "stopped": False,
                       "brief_path": "/x.md", "brief_markdown": "# b", "brief_error": None}

        def fake_run(selections, **kw):
            kw["progress_cb"]({"log": "处理中", "current": 1, "total": 1})
            return fake_result

        with mock.patch.object(tracking, "run_batch", side_effect=fake_run) as run:
            r = self.client.post("/api/track/run", json={
                "selections": [{"sub_id": sub["id"], "entry_ids": ["e1", "e1"]}],
                "api_key": "k", "output_dir": self.root,
            })
            job_id = r.get_json()["job_id"]
            for _ in range(100):
                d = self.client.get(f"/api/track/status/{job_id}").get_json()
                if d["done"]:
                    break
                time.sleep(0.02)
        self.assertTrue(d["done"])
        self.assertEqual(d["result"], fake_result)
        self.assertIn("处理中", d["log"])
        # 状态里带着这一批的条目（去重后的），「找内容」靠它认出正在处理的
        self.assertEqual(d["selections"], [{"sub_id": sub["id"], "entry_ids": ["e1"]}])
        selections = run.call_args[0][0]
        self.assertEqual(selections[0][1], ["e1"])  # 重复 id 去重
        key = os.path.normcase(os.path.realpath(sub["folder"]))
        self.assertNotIn(key, server.ACTIVE_OUTPUT_DIRS)

    def test_文件夹被占用时拒绝(self):
        sub = self.add()
        key = os.path.normcase(os.path.realpath(sub["folder"]))
        server.ACTIVE_OUTPUT_DIRS[key] = "other-job"
        try:
            r = self.client.post("/api/track/run", json={
                "selections": [{"sub_id": sub["id"], "entry_ids": ["e1"]}], "api_key": "k"})
        finally:
            server.ACTIVE_OUTPUT_DIRS.pop(key, None)
        self.assertEqual(r.status_code, 409)

    def test_刷新后能列出还在跑的任务_再点生成会拿到它的id(self):
        import threading
        sub = self.add()
        release = threading.Event()

        def slow_run(selections, **kw):
            release.wait(timeout=5)
            return {"processed": 0, "failed": [], "stopped": False,
                    "brief_path": None, "brief_markdown": None, "brief_error": None}

        body = {"selections": [{"sub_id": sub["id"], "entry_ids": ["e1"]}], "api_key": "k",
                "output_dir": self.root}
        with mock.patch.object(tracking, "run_batch", side_effect=slow_run):
            job_id = self.client.post("/api/track/run", json=body).get_json()["job_id"]
            try:
                jobs = self.client.get("/api/track/jobs").get_json()["jobs"]
                listed = [j["job_id"] for j in jobs]
                self.assertIn(job_id, listed)
                # 刷新后页面要知道这一批在处理哪些条目，才能在「找内容」里把它们标成正在处理
                job = next(j for j in jobs if j["job_id"] == job_id)
                self.assertEqual(job["selections"], [{"sub_id": sub["id"], "entry_ids": ["e1"]}])
                again = self.client.post("/api/track/run", json=body)
                self.assertEqual(again.status_code, 409)
                self.assertEqual(again.get_json()["active_track_job_id"], job_id)
                self.client.post(f"/api/track/stop/{job_id}")
                self.assertTrue(self.client.get(f"/api/track/status/{job_id}").get_json()["stop_requested"])
            finally:
                release.set()
            for _ in range(100):
                if self.client.get(f"/api/track/status/{job_id}").get_json()["done"]:
                    break
                time.sleep(0.02)
        listed = [j["job_id"] for j in self.client.get("/api/track/jobs").get_json()["jobs"]]
        self.assertNotIn(job_id, listed)

    def test_状态查询不存在的任务返回404(self):
        self.assertEqual(self.client.get("/api/track/status/nope").status_code, 404)


if __name__ == "__main__":
    unittest.main()


class NewerThanProcessedTests(unittest.TestCase):
    """Podcast 订阅只列"比已处理的最新一期还新"的单集。"""

    def _row(self, date=None, ok=True, path_date=None):
        row = {"ok": ok, "entry": {"publish_date": date} if date else {}}
        if path_date:
            row["relative_path"] = f"transcripts/{path_date}_标题"
        return row

    def test_有日期时按日期比(self):
        entries = [{"id": "n", "publish_date": "20260917"}, {"id": "p", "publish_date": "20260911"},
                   {"id": "o", "publish_date": "20250101"}]
        self.assertEqual(tracking.newer_than_processed(entries, {"p": self._row("20260911")}), {"n"})

    def test_没日期时按处理过的几期推断列表方向(self):
        newest_first = [{"id": "n"}, {"id": "p1"}, {"id": "gap"}, {"id": "p2"}, {"id": "old"}]
        done = {"p1": self._row(path_date="20260910"), "p2": self._row(path_date="20260801")}
        self.assertEqual(tracking.newer_than_processed(newest_first, done), {"n"})
        self.assertEqual(tracking.newer_than_processed(list(reversed(newest_first)), done), {"n"})

    def test_判断不了时不筛(self):
        self.assertIsNone(tracking.newer_than_processed([{"id": "a"}], {}))
        # 只处理过一期、源里又没日期：不知道哪头是新的
        self.assertIsNone(tracking.newer_than_processed(
            [{"id": "a"}, {"id": "p"}], {"p": self._row(path_date="20260910")}))

    def _reupload_new(self, entries, rows=None, ignored=(), kind="podcast"):
        tmp = tempfile.mkdtemp()
        with open(os.path.join(tmp, ".manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"entries": rows or {}}, f)
        sub = {"id": "s", "folder": tmp, "ignored_ids": list(ignored), "kind": kind}
        return [e["id"] for e in tracking.find_new(sub, entries)]

    def test_节目订阅里的Shorts和不到3分钟的短视频当简讯_不写小结(self):
        entries = [{"id": "long", "title": "访谈", "duration": 3600},
                   {"id": "short", "title": "预告片", "duration": 62},
                   {"id": "shorts", "title": "竖屏", "url": "https://www.youtube.com/shorts/abc"},
                   {"id": "unknown", "title": "时长不知道", "duration": 0},
                   {"id": "rss", "title": "文章", "duration": 30, "source_type": "rss"}]
        tmp = tempfile.mkdtemp()
        with open(os.path.join(tmp, ".manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"entries": {}}, f)
        new = {e["id"]: e for e in tracking.find_new({"id": "s", "folder": tmp, "kind": "podcast"}, entries)}
        self.assertEqual(set(new), {"long", "short", "shorts", "unknown", "rss"})
        self.assertEqual({k for k, e in new.items() if e.get("short")}, {"short", "shorts"})
        self.assertFalse(new["short"]["want_summary"])
        self.assertNotIn("short", new["long"])
        # 信息跟进不管时长
        track = tracking.find_new({"id": "s", "folder": tmp, "kind": "track"}, entries)
        self.assertFalse(any(e.get("short") for e in track))
        # 订阅设了跳过短视频：不列出来
        skip = tracking.find_new({"id": "s", "folder": tmp, "kind": "podcast", "skip_shorts": True}, entries)
        self.assertEqual({e["id"] for e in skip}, {"long", "unknown", "rss"})

    def test_译成英文的标题换回中文原标题(self):
        self.assertEqual(pipeline.original_title("In Conversation...", "对话Maxinsights 专访 #ai"), "对话Maxinsights 专访")
        self.assertEqual(pipeline.original_title("中文标题", "另一个中文标题"), "中文标题")
        self.assertEqual(pipeline.original_title("English title", "Another title"), "English title")
        self.assertEqual(pipeline.original_title("English title", ""), "English title")

    def test_频道重复上传只列一条(self):
        entries = [{"id": "a", "title": "Same  Title", "duration": 3735},
                   {"id": "b", "title": "same title", "duration": 3735},
                   {"id": "c", "title": "Other", "duration": 3690}]
        self.assertEqual(self._reupload_new(entries), ["a", "c"])

    def test_重复上传一条处理过或忽略过_另一条不再列出(self):
        entries = [{"id": "a", "title": "Same", "duration": 3735},
                   {"id": "b", "title": "Same", "duration": 3735}]
        self.assertEqual(self._reupload_new(entries, rows={"b": {"ok": True}}), [])
        self.assertEqual(self._reupload_new(entries, ignored=["b"]), [])

    def test_重复上传失败过的留下来重试(self):
        entries = [{"id": "a", "title": "Same", "duration": 3735},
                   {"id": "b", "title": "Same", "duration": 3735}]
        self.assertEqual(self._reupload_new(entries, rows={"b": {"ok": False, "error": "x"}}), ["b"])

    def test_同名但不算重复上传的都留着(self):
        cases = [
            [{"id": "a", "title": "Same", "duration": 3735}, {"id": "b", "title": "Same", "duration": 3736}],
            [{"id": "a", "title": "Same", "duration": 3735}, {"id": "x", "title": "Mid", "duration": 3609},
             {"id": "b", "title": "Same", "duration": 3735}],
            [{"id": "a", "title": "Same"}, {"id": "b", "title": "Same"}],
            [{"id": "a", "title": "Same", "duration": 3735, "source_type": "rss"},
             {"id": "b", "title": "Same", "duration": 3735, "source_type": "rss"}],
        ]
        for entries in cases:
            self.assertEqual(len(self._reupload_new(entries)), len(entries), entries)

    def test_信息跟进不折叠(self):
        entries = [{"id": "a", "title": "Same", "duration": 3735},
                   {"id": "b", "title": "Same", "duration": 3735}]
        self.assertEqual(self._reupload_new(entries, kind="track"), ["a", "b"])

    def test_上次没做完的照样列(self):
        # 任务从新到旧处理，做完最新一期后被打断：剩下几期排在已处理的最新一期后面，
        # 不能被当成"更早的往期"藏起来（queued_ids 是 process_job 记下的选中未完成项）
        tmp = tempfile.mkdtemp()
        with open(os.path.join(tmp, ".manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"entries": {"p": self._row("20261119"), "q": self._row("20261110")},
                       "queued_ids": ["x", "q"]}, f)
        sub = {"id": "s", "folder": tmp, "ignored_ids": [], "kind": "podcast",
               "url": "https://www.youtube.com/@a/videos"}
        entries = [{"id": "p", "duration": 3600}, {"id": "x", "duration": 3600},
                   {"id": "q", "duration": 3600}, {"id": "o", "duration": 3600}]
        got = tracking.find_new(sub, entries, only_newer=True)
        self.assertEqual([e["id"] for e in got], ["x"])
        self.assertEqual(got[0]["last_error"], tracking.UNFINISHED_NOTE)

    def test_只列更新的_失败过的照样列(self):
        tmp = tempfile.mkdtemp()
        with open(os.path.join(tmp, ".manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"entries": {"p": self._row("20260911"), "f": self._row("20240101", ok=False)}}, f)
        sub = {"id": "s", "folder": tmp, "ignored_ids": [], "kind": "podcast"}
        entries = [{"id": "n", "publish_date": "20260917"}, {"id": "p", "publish_date": "20260911"},
                   {"id": "f", "publish_date": "20240101"}, {"id": "o", "publish_date": "20230101"}]
        self.assertEqual([e["id"] for e in tracking.find_new(sub, entries, only_newer=True)], ["n", "f"])
        self.assertEqual({e["id"] for e in tracking.find_new(sub, entries)}, {"n", "f", "o"})
        with mock.patch.object(tracking, "list_entries", return_value={"entries": entries}), \
             mock.patch.object(tracking.store, "touch_checked"):
            r = tracking.check(sub)
        self.assertEqual((r["new_count"], r["older_count"]), (2, 1))

    def test_文件名没日期的老目录_频道页按新在前处理(self):
        entries = [{"id": "n1"}, {"id": "n2"}, {"id": "p1"}, {"id": "gap"}, {"id": "p2"}]
        done = {"p1": {"ok": True, "relative_path": "transcripts/001_a.md"},
                "p2": {"ok": True, "relative_path": "transcripts/002_b.md"}}
        self.assertIsNone(tracking.newer_than_processed(entries, done))
        self.assertEqual(tracking.newer_than_processed(entries, done, newest_first=True), {"n1", "n2"})
        self.assertTrue(tracking.list_is_newest_first("https://www.youtube.com/@a16z/videos"))
        self.assertFalse(tracking.list_is_newest_first("https://www.youtube.com/playlist?list=PLx"))
        self.assertFalse(tracking.list_is_newest_first("https://www.youtube.com/watch?v=a&list=PLx"))


class CheckPrivateAddressWarningTests(_StoreCase):
    def test_源指向内网地址时照常检查_结果里带提醒(self):
        sub = self.add(url="http://nas.example/feed")
        info = [(sources.socket.AF_INET, sources.socket.SOCK_STREAM, 6, "", ("192.168.1.20", 80))]

        def fake_list(s):
            sources._check_fetchable(s["url"])
            sources._check_fetchable(s["url"] + "?page=2")   # 同一个主机只提醒一次
            return {"entries": []}

        with mock.patch.object(sources.socket, "getaddrinfo", return_value=info), \
             mock.patch.object(tracking, "list_entries", side_effect=fake_list):
            res = tracking.check(sub)
        self.assertIsNone(res["error"])
        self.assertEqual(len(res["warnings"]), 1)
        self.assertIn("192.168.1.20", res["warnings"][0])

    def test_公网源没有提醒(self):
        sub = self.add()
        with mock.patch.object(tracking, "list_entries", return_value={"entries": []}):
            self.assertEqual(tracking.check(sub)["warnings"], [])


class ListNewestFirstHostTests(unittest.TestCase):
    def test_假的YouTube域名不算频道页(self):
        self.assertFalse(tracking.list_is_newest_first("https://youtube.com.evil.net/@a16z/videos"))
        self.assertTrue(tracking.list_is_newest_first("https://m.youtube.com/@a16z"))
