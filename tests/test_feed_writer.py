"""「信息」新抓的文章写成剪藏写法（apps/summit/tracking.process_item、core/sources.fetch_source_article）。
不联网（sources._http_get、页面抓取都换成替身），不调真实模型（pipeline._cached_summarize 换成替身），
文件都写在临时目录里。"""

import json
import os
import urllib.error
from unittest import mock

import pytest

from apps.summit import pipeline, tracking
from core import annotations, clip_capture, clip_compose, clips, doctime, feed_migrate, sources, track_translate

LLM = {"backend": "api", "api_key": "k", "model": "m", "api_base": ""}

RICH = ("<p>The robot gripper <b>software</b> is now open source, see <a href='/docs'>the docs</a> for details.</p>"
        "<p><img src='https://img.example.com/fig1.png' width='800' height='600'></p>"
        "<ul><li>Works with arms from three vendors and more.</li><li>Ships with a simulator for testing.</li></ul>"
        "<table><tr><th>Vendor</th><th>Arms</th></tr><tr><td>A</td><td>3</td></tr></table>"
        "<pre><code>pip install gripper</code></pre>"
        + "<p>Paragraph explaining how the new robot gripper software works in factories and labs today.</p>" * 3)


@pytest.fixture
def sub(tmp_path, monkeypatch):
    monkeypatch.setattr(sources, "_http_get", mock.Mock(side_effect=AssertionError("不该联网")))
    # 收文章时会下图（tracking.download_article_images → clips.download_images）：默认当成都没下成，不联网。
    # 要看下图调用的测试自己再换一层
    monkeypatch.setattr(clips, "download_images", lambda images, root="", write_guard=None: (0, len(images)))
    monkeypatch.setattr(sources, "BLOCKED_RETRY_DELAY", 0)
    monkeypatch.setattr(tracking, "_network_down", lambda: False)
    spark = tmp_path / "Spark"
    clip_dir = spark / "剪藏"
    clip_dir.mkdir(parents=True)
    # 剪藏里已有一篇带标签的：写摘要时给模型看
    (clip_dir / "20261020_旧剪藏.md").write_text(
        '---\ntitle: "旧剪藏"\nsource: "x"\nurl: "https://x"\nclipped: 2026-10-20\ntags: ["具身智能"]\ntldr: "t"\n---\n\n# 旧剪藏\n',
        encoding="utf-8")
    return {"id": "s1", "name": "AI Insider", "folder": str(spark / "信息跟进" / "AI Insider"), "source_type": "rss"}


def entry(eid="e1", html=RICH, title="Robot gripper", **kw):
    return dict({"id": eid, "title": title, "url": f"https://news.example.com/{eid}", "source_type": "rss",
                 "publish_date": "20261101", "rss_content_html": html}, **kw)


def translate_reply(prompt):
    import re
    nums = re.findall(r"^\[(\d+)\]", prompt.split("===== 原文 =====")[1], re.M)
    return "\n".join(f"[{n}] 译文{n}" for n in nums)


def llm_stub(prompts, summary="TLDR: 夹爪软件开源\nTAGS: 具身智能，机器人夹爪\n- 要点一\n- 要点二"):
    def llm(prompt, *a, **kw):
        prompts.append(prompt)
        if prompt.startswith("把下面编号的英文段落"):
            return translate_reply(prompt)
        if "资讯主编" in prompt:
            return "主题：夹爪软件\n\n## 要点速览\n\n- 夹爪软件开源 [1]"
        return summary
    return llm


def process(sub, e, llm, **kw):
    with mock.patch.object(pipeline, "_cached_summarize", side_effect=llm):
        return tracking.process_item(sub, e, llm=LLM, summary_length="medium", max_chars=0, **kw)


def read(sub, rel):
    with open(os.path.join(sub["folder"], rel), encoding="utf-8") as f:
        return f.read()


def rows(sub):
    return pipeline._load_manifest(sub["folder"])["entries"]


# ---------------------------------------------------------------- 新抓的一篇

def test_new_article_is_clip_format_and_tries_images_without_failing(sub):
    prompts = []
    res = process(sub, entry(), llm_stub(prompts))
    assert res["ok"] and res["relative_path"] == "20261101_Robot gripper.md" and res["translate_note"] == ""
    text = read(sub, res["relative_path"])
    # 剪藏的摘要写法：剪藏的提示词、已有标签给模型看
    summary_prompt = next(p for p in prompts if "TLDR" in p and not p.startswith("把下面"))
    assert summary_prompt.startswith("你是资讯编辑。下面是我收藏的一篇文章的正文")
    assert "已经用过的标签" in summary_prompt and "具身智能" in summary_prompt
    assert "![" not in summary_prompt, "图片不送给模型"
    # 文件头、摘要、正文、文末原文链接
    fm = clips.frontmatter(text)
    assert fm["title"] == "Robot gripper" and fm["source"] == "AI Insider" and fm["url"] == "https://news.example.com/e1"
    assert fm["published"] == "2026-11-01" and fm["tldr"] == "夹爪软件开源" and fm["clipped_at"]
    assert clips._tags(fm["tags"]) == ["具身智能", "机器人夹爪"]
    assert "\n## 摘要\n\n夹爪软件开源\n\n- 要点一\n- 要点二\n\n## 正文\n\n" in text
    assert text.endswith("\n\n[阅读原文](https://news.example.com/e1)\n")
    body = clip_compose.body_of(text)
    # 富文本：加粗、链接（补全成绝对地址）、图片（最终写法）、列表、表格、代码都在
    assert "**software**" in body and "[the docs](https://news.example.com/docs)" in body
    name = clips.local_name("https://img.example.com/fig1.png")
    assert f"![]({name})" in body
    assert "- Works with arms from three vendors and more." in body
    assert "| Vendor | Arms |\n| --- | --- |\n| A | 3 |" in body and "pip install gripper" in body and "```" in body   # 简单表格写成 Markdown 表格（同手机）
    # 外文：逐段配译文，补摘要、补翻译都不用再做
    assert "> 译文" in body and not clip_capture.needs_fill(text)
    # 图片：原地址记进来源表，收的时候就下（这里不联网：替身 _http_get 抛错，下不成也不影响文章，打开时再按表补）
    assert clips.load_image_sources(sub["folder"]) == {name.split("/", 1)[1]: "https://img.example.com/fig1.png"}
    assert not os.path.exists(os.path.join(sub["folder"], name))
    # 处理记录：ok，摘要只存 {tldr, body}
    row = rows(sub)["e1"]
    assert row["ok"] is True and row["relative_path"] == "20261101_Robot gripper.md"
    assert row["summary"] == {"tldr": "夹爪软件开源", "body": "- 要点一\n- 要点二"}
    # 读的一方：迁移函数认它是新写法、原样返回；正文、读书笔记照常
    assert feed_migrate.convert(text, source_name="AI Insider") == (text, [(feed_migrate.NEW_ALREADY, "")])
    assert feed_migrate.is_new_format(text) and track_translate.is_clip_format(text)
    assert annotations.reading_note(text)["items"] == []
    assert track_translate.original_section(text) == body


def test_new_article_downloads_images_into_the_subscription_folder(sub):
    calls = []
    with mock.patch.object(clips, "download_images",
                           side_effect=lambda images, root="", write_guard=None: calls.append((images, root)) or (1, 0)):
        res = process(sub, entry(), llm_stub([]))
    assert res["ok"]
    name = clips.local_name("https://img.example.com/fig1.png")
    assert calls == [({name: "https://img.example.com/fig1.png"}, sub["folder"])]


def test_brief_is_built_from_new_rows(sub):
    prompts = []
    e = entry()
    with mock.patch.object(tracking, "list_entries", return_value={"entries": [e]}), \
         mock.patch.object(pipeline, "_cached_summarize", side_effect=llm_stub(prompts)):
        result = tracking.run_batch([(sub, ["e1"])], output_dir=os.path.dirname(os.path.dirname(sub["folder"])), llm=LLM)
    assert result["processed"] == 1 and result["failed"] == [] and result["brief_path"]
    brief_prompt = next(p for p in prompts if "资讯主编" in p)
    assert "小结：夹爪软件开源\n- 要点一\n- 要点二" in brief_prompt and "译文" not in brief_prompt
    assert "[\\[1\\]](<../AI Insider/20261101_Robot gripper.md>)" in result["brief_markdown"]


def test_existing_tags_computed_once_per_subscription(sub):
    calls = []
    real = tracking.folder_tags
    es = [entry("e1"), entry("e2", title="Second")]
    with mock.patch.object(tracking, "list_entries", return_value={"entries": es}), \
         mock.patch.object(tracking, "folder_tags", side_effect=lambda f: calls.append(f) or real(f)), \
         mock.patch.object(pipeline, "_cached_summarize", side_effect=llm_stub([])):
        result = tracking.run_batch([(sub, ["e1", "e2"])], output_dir=os.path.dirname(os.path.dirname(sub["folder"])),
                                    llm=LLM, make_brief=False)
    assert result["processed"] == 2 and calls == [sub["folder"]]


def test_long_article_gets_guide_summary(sub):
    prompts = []
    long_html = "".join(f"<p>机器人夹爪软件第 {i} 段，讲它在工厂和实验室里怎么用，写得比较长，一段接一段。</p>" for i in range(200))
    guide = ("TLDR: 夹爪软件开源\nTAGS: 具身智能\n### 这篇在讲什么\n背景。\n### 核心观点或方法\n做法。\n"
             "### 关键数据和例子\n数据。\n### 局限与争议\n正文没有提到。")
    res = process(sub, entry(html=long_html, title="长文"), llm_stub(prompts, guide))
    assert res["ok"]
    assert any("### 这篇在讲什么" in p and "长文章" in p for p in prompts), "超过 5000 字用导读的提示词"
    text = read(sub, res["relative_path"])
    assert "## 摘要\n\n夹爪软件开源\n\n### 这篇在讲什么\n背景。" in text
    assert rows(sub)["e1"]["summary"]["body"].startswith("### 这篇在讲什么")


def test_summary_failure_keeps_item_failed_and_writes_nothing(sub):
    def broken(prompt, *a, **kw):
        raise pipeline.SummarizeError("模型超时")
    res = process(sub, entry(), broken)
    assert not res["ok"] and res["error"] == "小结生成失败：模型超时"
    assert not os.path.exists(os.path.join(sub["folder"], "20261101_Robot gripper.md")), "没有摘要不存只有正文的一篇"
    assert rows(sub)["e1"]["ok"] is False and tracking.find_new(dict(sub, kind="track"), [entry()])
    # 模型没按格式写（没有 TLDR、也没有要点）：一样算失败
    res = process(sub, entry(), lambda prompt, *a, **kw: "随便说点什么")
    assert not res["ok"] and res["error"].startswith("小结生成失败：摘要格式不对")
    assert not os.path.exists(os.path.join(sub["folder"], "20261101_Robot gripper.md"))


def test_chinese_article_not_translated_and_markdown_kept(sub):
    prompts = []
    html = "<h2>小节</h2>" + "<p>机器人夹爪软件开源了，这一段讲它在工厂里怎么用，写得比较长。</p>" * 4 + "<ol><li>一</li><li>二</li></ol>"
    res = process(sub, entry(html=html, title="中文"), llm_stub(prompts))
    body = clip_compose.body_of(read(sub, res["relative_path"]))
    assert not any(p.startswith("把下面") for p in prompts)
    assert body.startswith("## 小节\n\n机器人夹爪软件开源了") and "1. 一\n1. 二" in body and "\n> " not in body


# ---------------------------------------------------------------- 抓正文：节选换全文、页面杂项（在 Markdown 上）

EXCERPT = ("<p>GPT took 22 minutes to solve a historical puzzle that had stumped a historian for years. "
           "Historians are now debating whether AI could reshape their field the way it has math.</p>"
           "<p>The article AI's 22-minute archive find appeared first on The Decoder.</p>")
PAGE = ("<html><head><title>t</title></head><body><article><h2>AI's 22-minute archive find</h2>"
        + "<p>This is a long enough paragraph of the full article text, explaining the find in detail.</p>" * 6
        + "<p><img src='/img/full.webp'></p>"
        + "<p>Already a subscriber? Sign in</p><p>The Decoder newsletter</p><p>Free and weekly. Unsubscribe any time.</p>"
        "</article></body></html>")


def _fake_get(pages):
    def get(url, timeout=20, **kw):
        got = pages[url]
        if isinstance(got, Exception):
            raise got
        return got.encode()
    return get


def test_excerpt_feed_takes_full_page_and_trims_chrome_on_markdown(tmp_path):
    url = "https://the-decoder.com/a/"
    e = {"id": "x1", "title": "AI's 22-minute archive find", "url": url, "source_type": "rss", "rss_content_html": EXCERPT}
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: PAGE})):
        got = sources.fetch_source_article(e, str(tmp_path))
    md = got["markdown"]
    assert md.startswith("This is a long enough paragraph"), "开头重复的标题去掉"
    assert "subscriber" not in md and "Unsubscribe" not in md and "newsletter" not in md, "末尾的订阅框去掉"
    name = clips.local_name("https://the-decoder.com/img/full.webp")
    assert md.endswith(f"![]({name})") and got["images"] == {name: "https://the-decoder.com/img/full.webp"}
    assert len(got["paragraphs"]) == 6, "段落那份同样切过（fetch_source_text 读同一个缓存）"
    # 缓存：第二次不联网；fetch_source_text 读同一份
    with mock.patch.object(sources, "_http_get", side_effect=AssertionError("不该联网")):
        assert sources.fetch_source_article(dict(e), str(tmp_path))["markdown"] == md
        assert len(sources.fetch_source_text(dict(e), str(tmp_path))["paragraphs"]) == 6


@pytest.mark.parametrize("page", [urllib.error.HTTPError("u", 404, "x", {}, None),
                                  "<html><body><article><p>短。</p></article></body></html>"])
def test_excerpt_feed_falls_back_to_excerpt_without_appeared_line(tmp_path, page):
    url = "https://the-decoder.com/a/"
    e = {"id": "x1", "title": "t", "url": url, "source_type": "rss", "rss_content_html": EXCERPT}
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: page})):
        got = sources.fetch_source_article(e, str(tmp_path))
    assert got["markdown"] == ("GPT took 22 minutes to solve a historical puzzle that had stumped a historian for years. "
                               "Historians are now debating whether AI could reshape their field the way it has math.")


def test_old_cache_without_markdown_is_refetched(tmp_path):
    url = "https://example.com/a"
    e = {"id": "c1", "title": "t", "url": url, "source_type": "article"}
    json.dump({"paragraphs": [[0.0, "旧缓存里的一段。" * 30]], "speakers": None, "speaker_mode": None, "lang": "zh"},
              open(tmp_path / "c1.article.json", "w", encoding="utf-8"))
    page = "<html><body><article>" + "<p>新抓到的正文，足够长的一段话。</p>" * 8 + "</article></body></html>"
    seen = []
    with mock.patch.object(sources, "_http_get", side_effect=lambda u, **kw: seen.append(u) or page.encode()):
        got = sources.fetch_source_article(dict(e), str(tmp_path))
    assert seen == [url] and got["markdown"].startswith("新抓到的正文")


def test_trim_markdown_chrome_cuts_whole_blocks():
    md = "## The Title\n\nBody one is long enough.\n\n![](attachments/0123456789abcdef.png)\n\nBody two.\n\n" \
         "Already a subscriber? Sign in\n\n![](attachments/fedcba9876543210.png)\n\nFree and weekly. Unsubscribe any time."
    assert sources._trim_markdown_chrome(md, "The Title") == \
        "Body one is long enough.\n\n![](attachments/0123456789abcdef.png)\n\nBody two."
    keep = "Body.\n\nA long paragraph that mentions our newsletter " + "and keeps going " * 20
    assert sources._trim_markdown_chrome(keep, "x") == keep.rstrip(), "段末多出来的空格去掉，正文不动"


# ---------------------------------------------------------------- 放弃规则照旧（走新路径）

def test_give_up_rules_unchanged_on_new_path(sub):
    url = "https://news.example.com/g1"
    e = entry("g1", html="<p>短</p>")
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: urllib.error.HTTPError(url, 404, "x", {}, None)})), \
         mock.patch.object(pipeline, "_cached_summarize", side_effect=AssertionError("不该调模型")):
        first = tracking.process_item(sub, dict(e), llm=LLM, summary_length="medium", max_chars=0)
        second = tracking.process_item(sub, dict(e), llm=LLM, summary_length="medium", max_chars=0)
    assert first["error"].startswith("原文链接打不开（HTTP 404）")
    assert second["error"] == "原文链接连续 2 次打不开（HTTP 404），不再列进新内容"
    assert rows(sub)["g1"]["no_content"] is True and rows(sub)["g1"]["blocked_count"] == 2
    medium = entry("m1", html="<p>一句简介。</p>", url="https://medium.com/@a/post-ede1b29e7f3d")
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get(
            {medium["url"]: urllib.error.HTTPError(medium["url"], 403, "x", {}, None)})):
        got = tracking.process_item(sub, dict(medium), llm=LLM, summary_length="medium", max_chars=0)
        # 2026-12-01 改的期望值：只有一句简介的 Medium 被拦截也走计数，第 2 次才不再列出
        assert got["error"].startswith(tracking.BLOCKED_ERROR_PREFIX) and "no_content" not in rows(sub)["m1"]
        got = tracking.process_item(sub, dict(medium), llm=LLM, summary_length="medium", max_chars=0)
    assert got["error"] == "网站连续 2 次拦截了自动抓取，不再列进新内容" and rows(sub)["m1"]["no_content"] is True


# ---------------------------------------------------------------- 重做已有的一条

def test_redo_clip_format_keeps_notes_flags_time_and_name(sub):
    res = process(sub, entry(), llm_stub([]))
    rel = res["relative_path"]
    path = os.path.join(sub["folder"], rel)
    text = read(sub, rel)
    clipped_at = clips.frontmatter(text)["clipped_at"]
    cap_line = next(ln for ln in text.split("\n") if ln.startswith("- 收录时间："))
    # 读的人加了：摘要里的划线带批注、正文和译文上的划线、读后感、星标、置顶
    text = text.replace("- 要点一", "- ==要点一==[^note-1]", 1)
    # 表格现在是一整块 Markdown 表格（不再一行一段），后面段落的编号往前挪了一位：第一段「Paragraph explaining」的译文是 6
    text = text.replace("> 译文6", "> ==译文6==", 1)
    text = text.replace("factories and labs today.", "==factories and labs== today.", 1)
    text = text.replace("\n---\n", "\nstarred: true\npinned: 2026-11-02T08:00:00+00:00\n---\n", 1)
    text += "\n## 读后感\n\n很有用。\n\n[^note-1]: 我的批注\n"
    open(path, "w", encoding="utf-8").write(text)
    # 第二次：标题变了（不改名）、正文末尾多一段，摘要重写
    shutil_rm(sub)
    e2 = entry(title="Robot gripper (updated)",
               html=RICH + "<p>A new paragraph was added by the site after publication, with new numbers.</p>")
    res2 = process(sub, e2, llm_stub([], "TLDR: 夹爪软件开源了\nTAGS: 具身智能\n- 要点一\n- 新要点"))
    assert res2["ok"] and res2["relative_path"] == rel and os.listdir(sub["folder"]).count(rel) == 1
    new = read(sub, rel)
    assert "- ==要点一==[^note-1]" in new and "> ==译文6==" in new and "==factories and labs==" in new
    assert "## 读后感\n\n很有用。" in new and "[^note-1]: 我的批注" in new and "以前的划线" not in new
    fm = clips.frontmatter(new)
    assert fm["starred"] == "true" and fm["pinned"] == "2026-11-02T08:00:00+00:00"
    assert fm["clipped_at"] == clipped_at and cap_line in new, "收录时间不变"
    assert fm["title"] == "Robot gripper (updated)" and fm["tldr"] == "夹爪软件开源了"
    assert "A new paragraph was added" in new
    assert new.index("starred: true") > new.index("tldr:"), "星标、置顶放回文件头最后"
    assert rows(sub)["e1"]["summary"] == {"tldr": "夹爪软件开源了", "body": "- 要点一\n- 新要点"}


def shutil_rm(sub):
    import shutil
    shutil.rmtree(os.path.join(sub["folder"], ".cache", "sources"), ignore_errors=True)


OLD = """# 机器人夹爪

- 来源：AI Insider
- 发布时间：2026年11月01日
- 收录时间：2026年11月02日，09:30（UTC+8）
- 原文链接：https://news.example.com/o1

## 小结

**==夹爪软件==开源**

- 要点：==工厂里用==[^note-1]

## 原文

机器人夹爪软件开源了，这一段讲它在工厂里怎么用，写得比较长。

==这一段讲实验室里的用法==，写得也比较长，后面还有。

## 读后感

旧文章的读后感。

[^note-1]: 旧批注
"""


def test_redo_old_format_file_converts_and_keeps_notes(sub):
    os.makedirs(sub["folder"])
    rel = "20261101_机器人夹爪.md"
    with open(os.path.join(sub["folder"], rel), "w", encoding="utf-8") as f:
        f.write(annotations.with_star(OLD, True))
    pipeline._save_manifest(sub["folder"], {"entries": {"o1": {
        "rank": 1, "entry": {"id": "o1", "title": "机器人夹爪", "url": "https://news.example.com/o1", "duration": 0,
                             "is_raw_session": False, "source_type": "rss", "publish_date": "20261101"},
        "ok": True, "error": None, "relative_path": rel, "speech_relative_path": None,
        "summary": {"tldr": "夹爪软件开源", "body": "- 要点"}, "truncated": False, "updated_at": "2026-11-02T09:30:00"}}})
    html = ("<p>机器人夹爪软件开源了，这一段讲它在工厂里怎么用，写得比较长。</p>"
            "<p>这一段讲实验室里的用法，写得也比较长，后面还有。</p>"
            "<p>网站后来加了一段新的说明，也写得比较长，讲夹爪软件以后的计划、要支持的机械臂和传感器，"
            "还有开源社区怎么参与、怎么提交修改，以及他们打算多久发一个新版本。</p>")
    e = entry("o1", html=html, title="机器人夹爪")
    res = process(sub, e, llm_stub([], "TLDR: 夹爪软件开源\nTAGS: 具身智能\n- 要点：工厂里用\n- 新要点"))
    assert res["ok"] and res["relative_path"] == rel and sorted(os.listdir(sub["folder"])) == [".cache", ".manifest.json", rel]
    new = read(sub, rel)
    assert feed_migrate.is_new_format(new) and "## 小结" not in new and "## 原文" not in new
    assert "- 要点：==工厂里用==[^note-1]" in new, "摘要里的划线和批注号接到新摘要上"
    assert "==这一段讲实验室里的用法==" in clip_compose.body_of(new), "正文里的划线原处留着"
    assert "## 摘要\n\n==夹爪软件==开源\n" in new and "以前的划线" not in new, "一句话上的划线落到新摘要的同样字上"
    assert "## 读后感\n\n旧文章的读后感。" in new and "[^note-1]: 旧批注" in new
    assert annotations.is_starred(new)
    assert "- 收录时间：2026年11月02日，09:30（UTC+8）" in new and \
        doctime.parse(clips.frontmatter(new)["clipped_at"]) == doctime.parse("2026-11-02T09:30:00+08:00"), "收录的那一刻不变"
    old_marks = {it["mark"] for it in annotations.reading_note(OLD)["items"]}
    assert old_marks <= {it["mark"] for it in annotations.reading_note(new)["items"]}, "读书笔记里的条目一条不少"


# ---------------------------------------------------------------- 信息订阅里的视频

def test_video_entry_keeps_old_prompt_and_summary_in_clip_format(sub):
    prompts = []
    video = {"id": "v1", "title": "A talk", "url": "https://www.youtube.com/watch?v=v1", "publish_date": "20261101"}
    reply = "TLDR: 讲了夹爪\n- 第一点\n- 第二点"
    with mock.patch.object(tracking, "_fetch_paragraphs", return_value=["Hello everyone.", "Today we talk grippers."]):
        res = process(sub, video, llm_stub(prompts, reply))
    assert res["ok"]
    assert prompts and prompts[0].startswith("你是资讯编辑。下面是一篇资讯/博客文章或一期节目的正文"), "提示词照旧"
    assert "TAGS" not in prompts[0]
    text = read(sub, res["relative_path"])
    assert res["relative_path"] == "20261101_A talk.md"
    fm = clips.frontmatter(text)
    assert "tags" not in fm and fm["tldr"] == "讲了夹爪", "不出标签：文件头没有 tags 行（标签照旧由 .tags.json 补）"
    assert "## 摘要\n\n讲了夹爪\n\n- 第一点\n- 第二点\n\n## 正文\n\nHello everyone.\n\nToday we talk grippers.\n" in text
    assert rows(sub)["v1"]["summary"] == pipeline.parse_topic_summary(reply)


# ---------------------------------------------------------------- 正文一字不动：代码块里的空行和缩进、空行后面的嵌套列表

CODE_EN = ("Intro paragraph about the gripper library and how teams use it in labs every day.\n\n"
           "```\ndef f():\n    a = 1\n\n    return a\n\n```\n\n"
           "- Top level item about installation steps for the library.\n\n"
           "    - Nested item about the simulator options and settings.\n\n"
           "Closing paragraph that explains the release plan in some detail for readers.")
CODE_ZH = ("开头一段讲夹爪软件库，以及实验室里的团队每天怎么用它，写得比较长一些。\n\n"
           "```\ndef f():\n    a = 1\n\n    return a\n\n```\n\n"
           "- 顶层的一项讲安装步骤，也写得比较长一些。\n\n"
           "    - 嵌套的一项讲模拟器的选项和设置。\n\n"
           "最后一段讲发布计划，写得比较详细，给读的人看清楚以后的安排。")


def _process_md(sub, md, prompts, eid="k1", title="Code"):
    """正文换成给定的 Markdown（当作转换器的输出），走 process_item 写成一篇。"""
    with mock.patch.object(tracking, "_fetch_article", return_value={"markdown": md, "images": {}}):
        return process(sub, entry(eid, title=title), llm_stub(prompts))


@pytest.mark.parametrize("md,translated", [(CODE_EN, True), (CODE_ZH, False)])
def test_body_bytes_identical_to_converter_output_new_and_redo(sub, md, translated):
    prompts = []
    res = _process_md(sub, md, prompts)
    assert res["ok"]
    body = clip_compose.body_of(read(sub, res["relative_path"]))
    sent = [p for p in prompts if p.startswith("把下面编号的英文段落")]
    assert bool(sent) is translated
    if translated:
        assert "def f()" not in sent[0] and "return a" not in sent[0], "代码块不送去翻译、不从中间分开"
        assert "[3] Nested item about the simulator" in sent[0], "嵌套列表的缩进不送去，标记照认"
        assert "    - Nested item about the simulator options and settings.\n\n> - 译文3" in body
    assert clip_compose.without_translation(body) == md, "去掉译文以后跟转换出来的一字不差"
    assert clip_compose.untranslated(body) == 0 and not clip_capture.needs_fill(read(sub, res["relative_path"]))
    # 重做同一篇：正文还是一字不差，译过的段落接上旧译文，不再送去翻译
    prompts.clear()
    res2 = _process_md(sub, md, prompts)
    body2 = clip_compose.body_of(read(sub, res2["relative_path"]))
    assert res2["relative_path"] == res["relative_path"] and body2 == body
    assert not any(p.startswith("把下面编号的英文段落") for p in prompts)


def test_markdown_blocks_keep_fences_and_indentation():
    blocks = clip_compose.markdown_blocks(CODE_EN)
    assert blocks[1] == "```\ndef f():\n    a = 1\n\n    return a\n\n```"
    assert blocks[3] == "    - Nested item about the simulator options and settings."
    assert "\n\n".join(blocks) == CODE_EN
    assert track_translate.carry_paragraphs("", blocks) == CODE_EN


def test_trim_markdown_chrome_never_cuts_inside_or_across_a_fence():
    md = ("Body paragraph that is long enough to be real text.\n\n"
          "```\nprint('Unsubscribe any time')\n\nAlready a subscriber? Sign in\n```\n\n"
          "Free and weekly. Unsubscribe any time.")
    assert sources._trim_markdown_chrome(md, "x") == md.rsplit("\n\n", 1)[0], "代码块里的字不当订阅框；它后面真的订阅框照切"
    across = ("Body paragraph that is long enough to be real text.\n\nAlready a subscriber? Sign in\n\n"
              "```\ncode\n\nmore code\n```\n\nUnsubscribe any time.")
    assert sources._trim_markdown_chrome(across, "x") == across, "要切的一截里有代码块：不切"


# ---------------------------------------------------------------- 旧写法转不了：不重做、文件不动

@pytest.mark.parametrize("variant", ["crlf", "own_section"])
def test_old_format_that_cannot_convert_is_left_untouched(sub, variant):
    os.makedirs(sub["folder"])
    rel = "20261101_机器人夹爪.md"
    text = OLD.replace("\n", "\r\n") if variant == "crlf" else OLD.replace(
        "## 读后感", "## 我自己加的小节\n\n别丢了。\n\n## 读后感")
    with open(os.path.join(sub["folder"], rel), "w", encoding="utf-8", newline="") as f:
        f.write(text)
    pipeline._save_manifest(sub["folder"], {"entries": {"o1": {
        "rank": 1, "entry": {"id": "o1", "title": "机器人夹爪", "url": "https://news.example.com/o1", "duration": 0,
                             "is_raw_session": False, "source_type": "rss", "publish_date": "20261101"},
        "ok": True, "error": None, "relative_path": rel, "speech_relative_path": None,
        "summary": {"tldr": "夹爪软件开源", "body": "- 要点"}, "truncated": False, "updated_at": "2026-11-02T09:30:00"}}})
    res = process(sub, entry("o1", title="机器人夹爪"), lambda *a, **kw: pytest.fail("不该调模型"))
    assert not res["ok"] and res["error"] == tracking.OLD_UNCONVERTIBLE == "这篇是旧写法、转不了，没有重做"
    with open(os.path.join(sub["folder"], rel), encoding="utf-8", newline="") as f:
        assert f.read() == text, "文件一字不动"
    row = rows(sub)["o1"]
    assert row["ok"] is True and row["relative_path"] == rel and row["last_error"] == tracking.OLD_UNCONVERTIBLE


# ---------------------------------------------------------------- 转出来的字少很多：退回段落文字

LOSSY = ("<p>The short visible lead paragraph of this article.</p>"
         "<form><p>" + "A long section that the converter skips because it sits inside a form element. " * 6 + "</p></form>")


def test_fetch_source_article_falls_back_when_conversion_loses_text(tmp_path):
    e = {"id": "l1", "title": "t", "url": "https://x/l1", "source_type": "rss", "rss_content_html": LOSSY}
    got = sources.fetch_source_article(e, str(tmp_path))
    assert got["markdown"] == sources.plain_markdown(sources._html_to_paragraphs(LOSSY)) and got["images"] == {}
    assert "A long section that the converter skips" in got["markdown"]
    ok = {"id": "l2", "title": "t", "url": "https://x/l2", "source_type": "rss", "rss_content_html": RICH}
    assert "**software**" in sources.fetch_source_article(ok, str(tmp_path))["markdown"], "没丢字的照用转换的"


def test_fetch_article_falls_back_when_conversion_loses_text(monkeypatch):
    monkeypatch.setattr(sources, "fetch_generic_article_entry", lambda url: {
        "title": "标题", "url": url, "article_content_html": "<div>" + LOSSY + "</div>"})
    a = clip_capture.fetch_article("https://www.example.com/x")
    assert "A long section that the converter skips" in a["markdown"] and a["images"] == {}


def test_fetch_source_article_counts_lists_and_code_in_rss_without_web_fallback(tmp_path):
    html = (
        "<p>Short lead:</p>"
        "<ul>"
        "<li>Collapsing the suggested charts section now leaves the chart visible.</li>"
        "<li>On table pages the panel sits below the summary line.</li>"
        "<li>The data table under each chart has been replaced by Copy TSV and Copy CSV buttons.</li>"
        "</ul>"
        "<pre><code>virsh attach-device haos --file zigbee.xml --persistent</code></pre>"
    )
    e = {"id": "list-1", "title": "Short lead", "url": "https://example.com/list-1",
         "source_type": "rss", "rss_content_html": html}
    with mock.patch.object(sources, "_http_get", side_effect=AssertionError("RSS 已有完整正文，不该抓网页")):
        got = sources.fetch_source_article(e, str(tmp_path))
    assert got is not None
    assert "Collapsing the suggested charts section" in got["markdown"]
    assert "virsh attach-device haos --file zigbee.xml --persistent" in got["markdown"]


def test_body_markdown_strips_script_with_js_angle_brackets(tmp_path):
    """TechRepublic：页面顶部内联 <script> 里的 `<`/标签片段不能把 HTMLToMarkdown 跳标签深度卡死。"""
    html = (
        "<script type='module'>const f = (a, b) => a < b && b > 0 ? '<script>' : '';</script>"
        + "".join(f"<p>Paragraph {i} of the real article body with enough words to pass checks.</p>" for i in range(6))
    )
    e = {"id": "tr1", "title": "Tech", "url": "https://example.com/tr1",
         "source_type": "rss", "rss_content_html": html}
    got = sources.fetch_source_article(e, str(tmp_path))
    assert got is not None and "Paragraph 5 of the real article body" in got["markdown"]
    assert "const f" not in got["markdown"]


def test_medium_long_teaser_with_403_counts_as_blocked(sub):
    """2026-12-01 改的期望值：带一段预告的 Medium 文章，文章页 403 不算会员墙，走被拦截的计数，连续 2 次才不再列出。"""
    url = "https://pub.towardsai.net/stop-tuning-rag-abc123?source=rss----98111c9905da---4"
    teaser = (
        "<p>Stop tuning chunk size. Chunk on headings, paragraphs and table rows, and the number to tune goes away completely in production systems.</p>"
        f"<p><a href='{url}'>Continue reading on Towards AI »</a></p>"
    )
    e = entry("med1", html=teaser, url=url)
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: urllib.error.HTTPError(url, 403, "x", {}, None)})), \
         mock.patch.object(pipeline, "_cached_summarize", side_effect=AssertionError("会员预告不该调模型")):
        first = tracking.process_item(sub, dict(e), llm=LLM, summary_length="medium", max_chars=0)
        assert not first["ok"] and first["error"].startswith(tracking.BLOCKED_ERROR_PREFIX)
        assert rows(sub)["med1"]["blocked_count"] == 1 and "no_content" not in rows(sub)["med1"]
        second = tracking.process_item(sub, dict(e), llm=LLM, summary_length="medium", max_chars=0)
    assert second["error"] == "网站连续 2 次拦截了自动抓取，不再列进新内容"
    assert rows(sub)["med1"]["no_content"] is True and rows(sub)["med1"]["blocked_count"] == 2


MEDIUM_URL = 'https://medium.com/@author/story?source=rss-test'
# 文章页取到了，正文还是预告那一段：会员墙
MEMBER_WALL_PAGE = ('<html><body><article><p>' + 'This is a subscriber preview with enough detail to exceed the minimum. ' * 4
                    + '</p><p>Member-only story.</p></article></body></html>')


@pytest.mark.parametrize('page', ['403', 'member_wall'])
@pytest.mark.parametrize('bare', [True, False])
def test_medium_teaser_fallback_never_calls_model(sub, bare, page):
    url = MEDIUM_URL
    preview = '<p>' + 'This is a subscriber preview with enough detail to exceed the minimum. ' * 4 + '</p>'
    link = '<a href="' + url + '">Continue reading</a>'
    html = preview + (link if bare else '<p>' + link + '</p>')
    got_page = urllib.error.HTTPError(url, 403, 'x', {}, None) if page == '403' else MEMBER_WALL_PAGE
    with mock.patch.object(sources, '_http_get', side_effect=_fake_get({url: got_page})), \
         mock.patch.object(pipeline, '_cached_summarize', side_effect=AssertionError('会员预告不该调模型')):
        got = tracking.process_item(sub, entry('bare-medium', html=html, url=url), llm=LLM, summary_length='medium', max_chars=0)
    assert not got['ok']
    if page == '403':   # 2026-12-01 改的期望值：403 走被拦截的计数，第一次不放弃
        assert got['error'].startswith(tracking.BLOCKED_ERROR_PREFIX)
        assert 'no_content' not in rows(sub)['bare-medium']
    else:
        assert got['error'] == tracking.MEMBER_ONLY_NOTE
        assert rows(sub)['bare-medium']['no_content'] is True


@pytest.mark.parametrize('failure', [
    urllib.error.HTTPError(MEDIUM_URL, 404, 'x', {}, None),
    urllib.error.HTTPError(MEDIUM_URL, 500, 'x', {}, None),
    urllib.error.URLError('timed out'),
], ids=['404', '500', 'network'])
@pytest.mark.parametrize('html', [
    '<p>' + 'This is a subscriber preview with enough detail to exceed the minimum. ' * 4 + '</p><a>Continue reading</a>',
    '<p>One line teaser.</p>',
], ids=['preview', 'one_line'])
def test_medium_teaser_fetch_failure_is_not_member_only(sub, failure, html):
    """文章页 404、5xx、网络出错/超时：不算会员墙，跟被拦截一起计数（blocked_count），第 2 次才不再列出。"""
    e = entry('fail-medium', html=html, url=MEDIUM_URL)
    with mock.patch.object(sources, '_http_get', side_effect=_fake_get({MEDIUM_URL: failure})), \
         mock.patch.object(pipeline, '_cached_summarize', side_effect=AssertionError('不该调模型')):
        got = tracking.process_item(sub, dict(e), llm=LLM, summary_length='medium', max_chars=0)
        assert not got['ok'] and got['error'] != tracking.MEMBER_ONLY_NOTE
        row = rows(sub)['fail-medium']
        assert 'no_content' not in row and row['blocked_count'] == 1
        if getattr(failure, 'code', None) == 404:
            assert got['error'].startswith('原文链接打不开（HTTP 404）')
        else:
            assert got['error'].startswith('原文链接取不到（')
        second = tracking.process_item(sub, dict(e), llm=LLM, summary_length='medium', max_chars=0)
    assert second['error'].endswith('，不再列进新内容') and second['error'].startswith('原文链接连续 2 次')
    assert rows(sub)['fail-medium']['no_content'] is True and rows(sub)['fail-medium']['blocked_count'] == 2


def test_non_medium_network_error_unchanged(sub):
    """不是 Medium 的条目网络出错：照旧（只有一句的：没有抓到正文，不计数）。"""
    url = 'https://news.example.com/neterr'
    with mock.patch.object(sources, '_http_get', side_effect=_fake_get({url: urllib.error.URLError('timed out')})):
        got = tracking.process_item(sub, entry('neterr', html='<p>短</p>', url=url), llm=LLM, summary_length='medium', max_chars=0)
    assert got['error'].startswith('没有抓到正文') and 'blocked_count' not in rows(sub)['neterr']


def test_medium_preview_over_quota_is_deferred_not_saved(sub):
    """这批补抓名额用完：Medium 预告不存笔记、不计失败次数、不发请求，下一批再列出来。"""
    html = '<p>' + 'This is a subscriber preview with enough detail to exceed the minimum. ' * 4 + '</p><a>Continue reading</a>'
    e = entry('defer-medium', html=html, url=MEDIUM_URL)
    with mock.patch.object(sources, '_http_get', side_effect=AssertionError('名额用完，不该请求')), \
         mock.patch.object(pipeline, '_cached_summarize', side_effect=AssertionError('不该调模型')), \
         sources.fulltext_batch(limit=0):
        got = tracking.process_item(sub, dict(e), llm=LLM, summary_length='medium', max_chars=0)
    assert not got['ok'] and got['error'] == tracking.FULLTEXT_DEFERRED_NOTE
    row = rows(sub)['defer-medium']
    assert 'no_content' not in row and 'blocked_count' not in row and row['relative_path'] is None
    assert [x['id'] for x in tracking.find_new(dict(sub, kind='track'), [e])] == ['defer-medium']
    # 下一批有名额：照常去文章页
    page = '<html><body><article>' + '<p>Full member-free article paragraph with real content for readers.</p>' * 30 + '</article></body></html>'
    with mock.patch.object(sources, '_http_get', side_effect=_fake_get({MEDIUM_URL: page})):
        got = process(sub, dict(e), llm_stub([]))
    assert got['ok']


def test_medium_deferral_keeps_blocked_count(sub):
    html = '<p>' + 'This is a subscriber preview with enough detail to exceed the minimum. ' * 4 + '</p><a>Continue reading</a>'
    e = entry('keep-medium', html=html, url=MEDIUM_URL)
    with mock.patch.object(sources, '_http_get', side_effect=_fake_get({MEDIUM_URL: urllib.error.HTTPError(MEDIUM_URL, 403, 'x', {}, None)})):
        tracking.process_item(sub, dict(e), llm=LLM, summary_length='medium', max_chars=0)
    with sources.fulltext_batch(limit=0):
        tracking.process_item(sub, dict(e), llm=LLM, summary_length='medium', max_chars=0)
    assert rows(sub)['keep-medium']['blocked_count'] == 1 and 'no_content' not in rows(sub)['keep-medium']


def test_non_medium_over_quota_uses_feed_text(sub):
    """不是 Medium 的节选条目名额用完：照现在的做法，用 feed 里的节选存笔记，不发请求。"""
    url = 'https://news.example.com/overq'
    html = '<p>' + 'A useful news excerpt with plenty of detail about the event. ' * 4 + '</p><p>Continue reading</p>'
    with mock.patch.object(sources, '_http_get', side_effect=AssertionError('名额用完，不该请求')), \
         sources.fulltext_batch(limit=0):
        got = process(sub, entry('overq', html=html, url=url), llm_stub([]))
    assert got['ok']


def test_non_medium_excerpt_still_falls_back_on_403(sub):
    """不是 Medium 的节选源：文章页 403 照旧用节选写成笔记（改前的行为）。"""
    url = 'https://news.example.com/x403'
    html = '<p>' + 'A useful news excerpt with plenty of detail about the event. ' * 4 + '</p><p>Continue reading</p>'
    with mock.patch.object(sources, '_http_get', side_effect=_fake_get({url: urllib.error.HTTPError(url, 403, 'x', {}, None)})):
        got = process(sub, entry('x403', html=html, url=url), llm_stub([]))
    assert got['ok']


@pytest.mark.parametrize('fetch_name', ['fetch_source_text', 'fetch_source_article'])
@pytest.mark.parametrize('bare_link', [True, False])
def test_cached_rss_excerpt_retries_full_page_and_reuses_full_cache(tmp_path, fetch_name, bare_link):
    html = '<p>' + 'A brief introduction with complete sentences and no ellipsis. ' * 4 + '</p>'
    if bare_link:
        html += '<a href="https://example.com/post">Continue reading</a>'
    e = entry('retry-full', html=html, rss_summary_only=not bare_link)
    full = '<article>' + ''.join(f'<p>Full page paragraph {i} with substantially more detail. ' + 'More useful detail. ' * 20 + '</p>' for i in range(5)) + '</article>'
    fetch = getattr(sources, fetch_name)
    with mock.patch.object(sources, '_http_get', side_effect=[b'<html><body></body></html>', full.encode()]) as get:
        first = fetch(e, str(tmp_path))
        assert 'Full page paragraph' not in str(first['paragraphs'])
        second = fetch(e, str(tmp_path))
        assert 'Full page paragraph 4' in str(second['paragraphs'])
        assert get.call_count == 2
        assert fetch(e, str(tmp_path))['paragraphs'] == second['paragraphs']
        assert get.call_count == 2


@pytest.mark.parametrize('page', ['403', 'member_wall'])
def test_medium_bare_teaser_cannot_overwrite_existing_article(sub, page):
    url = MEDIUM_URL
    original = process(sub, entry('preserve-medium', url=url), llm_stub([]))
    assert original['ok']
    path = os.path.join(sub['folder'], original['relative_path'])
    before = open(path, 'rb').read()
    row_before = rows(sub)['preserve-medium']
    os.remove(os.path.join(sub['folder'], '.cache', 'sources', 'preserve-medium.rss.json'))
    html = '<p>' + 'This preview is only a small part of the full article. ' * 4 + '</p><a>Continue reading</a>'
    got_page = urllib.error.HTTPError(url, 403, 'x', {}, None) if page == '403' else (
        '<html><body><article><p>' + 'This preview is only a small part of the full article. ' * 4 + '</p></article></body></html>')
    with mock.patch.object(sources, '_http_get', side_effect=_fake_get({url: got_page})), \
         mock.patch.object(pipeline, '_cached_summarize', side_effect=AssertionError('会员预告不该调模型')):
        got = tracking.process_item(sub, entry('preserve-medium', html=html, url=url), llm=LLM, summary_length='medium', max_chars=0)
    # 2026-12-01 改的期望值：403 记的是被拦截，不是会员文章；取到页面、仍是预告的才是会员文章
    want = got['error'] if page == '403' else tracking.MEMBER_ONLY_NOTE
    assert not got['ok'] and got['error'] == want
    if page == '403':
        assert want.startswith(tracking.BLOCKED_ERROR_PREFIX)
    assert open(path, 'rb').read() == before
    after_row = rows(sub)['preserve-medium']
    assert after_row['last_error'] == want
    assert {k: v for k, v in after_row.items() if k not in ('last_error', 'updated_at')} == {
        k: v for k, v in row_before.items() if k not in ('last_error', 'updated_at')}
