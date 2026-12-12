"""很短的文章、订阅源预告不写摘要（2026-12-05 用户定）：clip_compose.SUMMARY_MIN_CHARS、summary_skip，
手机 Clips.summaryMinChars、summarySkip 同一规则；简短、标准两档提示词也带上详细档的「写法」规则。"""
import json
import os
import re
import shutil
import subprocess

import pytest

from core import clip_capture, clip_compose as cc, clips, remote_tasks, sources
from tests.test_clip_capture import capture, payload, wait  # noqa: F401  （capture 是夹具）
from tests.test_clip_compose import IOS, _swift


@pytest.fixture
def summary_rule(monkeypatch):
    """conftest 默认把字数下限关掉（以前的测试拿几十个字的假正文走写摘要那条路）：这里打开。"""
    monkeypatch.setattr(cc, "SUMMARY_MIN_CHARS", SUMMARY_MIN_CHARS)


SUMMARY_MIN_CHARS = 300
LEAD = ("Stop tuning chunk size. Chunk on headings, paragraphs and table rows, and the number to tune goes away. "
        "Most retrieval pipelines spend weeks on this knob, yet structure-aware splitting removes it entirely. ") * 2
TEASER = LEAD + "\n\nContinue reading on Towards AI »"
LONG_URL = "https://pub.towardsai.net/stop-tuning-your-rag-chunk-size-f43e0b25af6d?source=rss----98111c9905da---4"


def _file(body, summary=False):
    head = '---\ntitle: "A"\nsource: "S"\nurl: "https://example.com/a"\n---\n\n# A\n\n'
    return head + ("## 摘要\n\n旧\n\n" if summary else "") + "## 正文\n\n" + body + "\n\n[阅读原文](https://example.com/a)\n"


# ---------------------------------------------------------------- 字数下限

def test_constant_and_boundary(summary_rule):
    with open(cc.__file__, encoding="utf-8") as f:   # 夹具设的值跟代码里写的一致（conftest 默认关掉，这里不能直接读模块属性）
        assert f"\nSUMMARY_MIN_CHARS = {SUMMARY_MIN_CHARS}\n" in f.read()
    assert cc.summary_skip("字" * 299) == cc.SHORT_SKIP
    assert cc.summary_skip("字" * 300) == ""
    # 译文不算字（同定档字数 level_chars）
    en = "a" * 299
    assert cc.summary_skip(en + "\n\n> 这是上面一段的中文译文，" + "很长" * 50) == cc.SHORT_SKIP
    # 字少图多：正文里有图片的不按字数算，照旧写摘要（小红书、公众号图文帖）
    assert cc.summary_skip("几个字\n\n![](attachments/0123456789abcdef.jpg)") == ""
    assert cc.summary_skip("![](attachments/0123456789abcdef.jpg)") == ""
    assert cc.summary_skip("a" * 300 + "\n\n> 译文") == ""
    # 论文不管（用 PAPER_PROMPT，不在三档里）
    assert cc.summary_skip("字" * 10, paper=True) == ""


def test_needs_summary_short_false_translation_unchanged(summary_rule):
    short_en = "This short English update explains one change in plain words and nothing else at all here. " * 3
    assert 200 <= len(short_en.strip()) < 300
    text = _file(short_en.strip())
    assert cc.lacks_summary(text) and not cc.needs_summary(text)
    # 翻译的判断不受影响：照旧要译，needs_fill 照旧为真（Mac 上照样能补翻译）
    assert cc.wants_translation(text) and clip_capture.needs_fill(text)
    long_text = _file("字" * 300)
    assert cc.needs_summary(long_text) and not cc.wants_translation(long_text)
    # 已经有摘要的不算缺
    assert not cc.needs_summary(_file("字" * 300, summary=True))
    # 中文短文：不缺摘要也不缺翻译，Mac 上不再提示补
    assert not clip_capture.needs_fill(_file("字" * 299))


def test_fill_parts_short_never_summary(summary_rule):
    """正文不到 300 字（或只是订阅源预告）：fill_parts 只会是 "" 或 "translate"，Mac 菜单不再出现「补摘要」「补摘要和翻译」。"""
    short_en = ("This short English update explains one change in plain words and nothing else at all here. " * 3).strip()
    assert clip_capture.fill_parts(_file(short_en)) == "translate"
    assert clip_capture.fill_parts(_file("字" * 299)) == ""
    assert clip_capture.fill_parts(_file(TEASER), feed=True) == "translate"
    assert clip_capture.fill_parts(_file(TEASER)) == "both", "剪藏里不认预告"
    assert clip_capture.fill_parts(_file("字" * 300)) == "summary"
    for body in ("字" * n for n in (0, 1, 150, 299)):
        assert clip_capture.fill_parts(_file(body)) in ("", "translate")
    for n in (1, 150, 299):
        assert clip_capture.fill_parts(_file(("a " * n)[:n].ljust(n, "a"))) in ("", "translate")


def test_reader_item_fill_for_short_feed_article(tmp_path, monkeypatch, summary_rule):
    """Mac 拿到的条目（apps/read/server._clip_text_flags）：短的信息文章缺补只报 translate。"""
    from apps.read import server
    rel = "Spark/信息/Towards AI - Medium/20261128_Stop.md"
    full = tmp_path / rel
    full.parent.mkdir(parents=True)
    full.write_text(_file(TEASER), encoding="utf-8")
    monkeypatch.setattr(server, "_CLIP_TEXT_CACHE", {})
    assert server._clip_text_flags(str(full), rel, False)[1] == "translate"


# ---------------------------------------------------------------- 订阅源预告

TEASER_CASES = [
    # (说明, 正文, feed, 期望)
    ("Towards AI 的预告：末行 Continue reading on … »", TEASER, True, cc.TEASER_SKIP),
    ("同一篇在剪藏里：不认预告", TEASER, False, ""),
    ("末行是带长网址的链接", LEAD + f"\n\n[Continue reading on Towards AI »]({LONG_URL})", True, cc.TEASER_SKIP),
    ("逐段带了译文：去掉译文再看末行", LEAD + "\n\n> 不用再调分块大小。\n\nContinue reading on Towards AI »\n\n> 在 Towards AI 上继续阅读 »",
     True, cc.TEASER_SKIP),
    ("末行 Read more 加粗", LEAD + "\n\n**Read more**", True, cc.TEASER_SKIP),
    ("WordPress 的 appeared first on", LEAD + "\n\nThe post Stop Tuning appeared first on Example Blog.", True, cc.TEASER_SKIP),
    ("正文完整、末行正常", LEAD + "\n\nThat is the whole argument.", True, ""),
    ("超过 3000 字的不当节选", LEAD * 12 + "\n\nRead more", True, ""),
    ("短的预告先算太短", "Stop tuning chunk size.\n\nContinue reading on Towards AI »", True, cc.SHORT_SKIP),
    ("中文正文末尾省略号，在剪藏里不认", "字" * 400 + "……", False, ""),
    ("中文信息文章以省略号结尾：省略号那一支只对外文算", "字" * 400 + "……", True, ""),
    ("中文信息文章以 [...] 结尾也不认", "字" * 400 + " [...]", True, ""),
    ("英文信息文章以省略号结尾照认", LEAD + "\n\nA couple hours later, Anthropic debuted, at around 11…", True, cc.TEASER_SKIP),
    ("中文信息文章末行 Read more… 照认", "字" * 400 + "\n\nRead more…", True, cc.TEASER_SKIP),
    ("有图片的预告照认预告", LEAD + "\n\n![](attachments/0123456789abcdef.jpg)\n\nContinue reading on Towards AI »", True,
     cc.TEASER_SKIP),
]


@pytest.mark.parametrize("name,body,feed,want", TEASER_CASES, ids=[c[0] for c in TEASER_CASES])
def test_teaser(summary_rule, name, body, feed, want):
    assert cc.summary_skip(body, feed=feed) == want, name


def test_teaser_reuses_sources_rule():
    """预告的认法用 sources._is_feed_excerpt（同一条末行正则、同一个 3000 字上限），不另造一套。"""
    paras = cc.teaser_paragraphs(cc._summary_text({"markdown": TEASER}))
    assert paras[-1] == "Continue reading on Towards AI »"
    assert sources._is_feed_excerpt([(0.0, t) for t in paras])


def test_real_teaser_file_has_no_summary_need(summary_rule):
    """真实库里那篇（20261128_Stop Tuning Your RAG Chunk Size）的正文：不补摘要。"""
    body = ("Stop tuning chunk size. Chunk on headings, paragraphs and table rows, and the number to tune goes away.\n\n"
            "Continue reading on Towards AI »")
    assert not cc.needs_summary(_file(body), feed=True) and not cc.needs_summary(_file(body))


# ---------------------------------------------------------------- 抓取、补摘要、重写摘要

def test_capture_short_article_skips_summary(capture, monkeypatch, summary_rule):
    prompts = []
    monkeypatch.setattr(clip_capture, "_ask", lambda: lambda p, **kw: prompts.append(p) or "TLDR: x\n- y")
    job = wait(clip_capture.start(payload(markdown="字" * 299)))
    assert not job["error"] and cc.SHORT_SKIP in job["warning"] and prompts == []
    assert "## 摘要" not in (capture / job["path"]).read_text()
    job = wait(clip_capture.start(payload(title="长", markdown="字" * 300)))
    assert len(prompts) == 1 and "## 摘要" in (capture / job["path"]).read_text()


def test_capture_images_only_still_summarizes(capture, monkeypatch, summary_rule):
    """纯图片的文章看图写摘要，不按字数算。"""
    prompts = []
    monkeypatch.setattr(clip_capture, "_ask", lambda: lambda p, **kw: prompts.append(p) or "TLDR: x\n- y")
    monkeypatch.setattr(clip_capture, "_shots", lambda a, root: [])
    job = wait(clip_capture.start(payload(markdown="几个字", imagesOnly=True)))
    assert not job["error"] and len(prompts) == 1


def _saved(root, name, body):
    p = root / "Spark" / "剪藏" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(_file(body), encoding="utf-8")
    return f"Spark/剪藏/{name}"


def test_resummarize_short_refused(capture, monkeypatch, summary_rule):
    rel = _saved(capture, "20261205_短.md", "字" * 299)
    monkeypatch.setattr(clip_capture, "_ask", lambda: pytest.fail("不该调模型"))
    with pytest.raises(remote_tasks.TaskError, match=cc.SHORT_SKIP):
        clip_capture.start_fill({"paths": [rel], "mode": "resummarize"})


def test_fill_short_english_translates_only(capture, monkeypatch, summary_rule):
    body = "This short English update explains one change in plain words and nothing else at all here. " * 3
    rel = _saved(capture, "20261205_短英文.md", body.strip())
    prompts = []

    def ask(p, **kw):
        prompts.append(p)
        return "\n".join(f"[{n}] 这条英文短讯说明了一处改动。" for n in range(3))
    job = clip_capture._new_job("准备中", done_count=0, total=1)
    note = clip_capture._fill_one(job, rel, "resummarize", str(capture), ask, "")
    assert note.startswith(cc.SHORT_SKIP)
    assert len(prompts) == 1 and prompts[0].startswith("把下面编号的英文段落"), "只翻译，不写摘要"
    text = (capture / rel).read_text()
    assert "## 摘要" not in text and "> 这条英文短讯" in text


# ---------------------------------------------------------------- 提示词的「写法」规则

RULE = ("写法：每一条直接说内容本身。不要写「作者认为」「文章指出」「文中提到」「这篇文章」「本文」这类引导语和转述套话，"
        "也不要写「未核实」之类的编者按；需要区分观点和事实时，再写明是谁的观点。数据、案例、人名、公司名、产品名保留英文原名。")
DEEP_RULE = ("写法：直接说内容本身。不要写「作者认为」「作者提出」「作者说」「作者承认」「文章指出」「文中提到」「这篇文章」「本文」这类引导语和转述套话，"
             "也不要写「未核实」之类的编者按；也不要写「文章的主线是」「文章承认」「文中说」。需要区分观点和事实时，写明是谁的观点（用人名或公司名，不用「作者」）。"
             "例：不写「作者认为速度要以天计」，写「速度要以天计，而不是以周计」。数据、案例、人名、公司名、产品名保留英文原名。"
             "同一个意思全篇只写一次，不要在不同小节里换个说法再写。")
FMT = "请用中文输出，严格按以下格式（不要输出多余的开场白或解释）：\n"


def _swift_literal(src, name):
    a = src.index(f"static let {name} = \"\"\"\n") + len(f"static let {name} = \"\"\"\n")
    b = src.index('    """', a)
    body = src[a:b][:-1]   # 收尾的 """ 前面那个换行不算进字符串
    return "\n".join(ln[4:] if ln.startswith("    ") else ln for ln in body.split("\n"))


def test_writing_rule_in_all_three_tiers_both_ends():
    # 详细档（方案 B，2026-12-06）的写法更长，自己一条；简短、标准档仍是 RULE
    assert re.search(r"^写法：.*$", cc.DEEP_PROMPT, re.M).group(0) == DEEP_RULE and cc.DEEP_PROMPT.count(DEEP_RULE) == 1
    for p in (cc.SUMMARY_PROMPT, cc.GUIDE_PROMPT):
        assert p.count(RULE) == 1 and "播客" not in p
    assert "播客" not in cc.DEEP_PROMPT and RULE not in cc.DEEP_PROMPT
    assert FMT + RULE + "\n\nTLDR:" in cc.SUMMARY_PROMPT and FMT + RULE + "\n\nTLDR:" in cc.GUIDE_PROMPT
    assert RULE not in cc.PAPER_PROMPT, "论文的提示词不在这次范围里"
    src = _swift("Clips.swift")
    for name, py in (("summaryPrompt", cc.SUMMARY_PROMPT), ("guidePrompt", cc.GUIDE_PROMPT), ("deepPrompt", cc.DEEP_PROMPT)):
        assert _swift_literal(src, name).replace('\\"', '"') == py, name


# ---------------------------------------------------------------- 手机两端一致

def test_phone_constants_same():
    src = _swift("Clips.swift")
    assert f"static let summaryMinChars = {SUMMARY_MIN_CHARS}\n" in src
    assert f'static let shortSkip = "{cc.SHORT_SKIP}"' in src and f'static let teaserSkip = "{cc.TEASER_SKIP}"' in src
    assert f'static let feedExcerptTail = #"(?is){sources._FEED_EXCERPT_TAIL_RE.pattern}"#' in src
    assert sources._FEED_EXCERPT_TAIL_RE.flags & re.IGNORECASE and sources._FEED_EXCERPT_TAIL_RE.flags & re.DOTALL
    assert f"static let feedExcerptMax = {sources._FEED_EXCERPT_MAX}\n" in src
    # 用到的地方：抓取（enrich）、阅读页的「重写摘要」按钮和动作
    assert "Clips.summarySkip(a.markdown, paper: folder == PathRules.paperFolder, feed: !PathRules.clipFolders.contains(folder))" in src
    shell = _swift("ReaderShell.swift")
    assert "if features.resummarize && canResummarize {" in shell
    resum = shell[shell.index("private func resummarize()"):shell.index("static func isLeadBlock(")]
    assert "if let skip = Clips.summarySkip(body, paper: PathRules.isPaper(path), feed: PathRules.isFeedArticle(path))" in resum


PROBE_CASES = [("字" * 299, False, False), ("字" * 300, False, False), ("a" * 299, False, True), ("a" * 300, False, True),
               ("字" * 10, True, False), ("a" * 299 + "\n\n![](attachments/0123456789abcdef.jpg)\n\n\n\n> 很长的译文" * 1, False, False),
               ("😀" * 299, False, False), ("𠀀" * 300, False, False)] + [(c[1], False, c[2]) for c in TEASER_CASES]


def test_phone_summary_skip_same(tmp_path, summary_rule):
    """Clips.summarySkip 连同 levelChars、hasForeignParagraph 原样抽出来用 swiftc 编，跟电脑 summary_skip 逐个核对。"""
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    src = _swift("Clips.swift")

    def fn(name, nxt):
        a = src.index(name)
        return src[a:src.index(nxt, a)]
    main = ("import Foundation\nenum Clips {\n"
            + fn("    static let translationQuote", "    /// 不写摘要的两种")
            + fn("    /// 不写摘要的两种（电脑", "    /// 论文不看长短都用这一份") + "}\n"
            "let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [[Any]]\n"
            "let out = input.map { c in Clips.summarySkip(c[0] as! String, paper: c[1] as! Bool, feed: c[2] as! Bool) ?? \"\" }\n"
            "print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)\n")
    (tmp_path / "main.swift").write_text(main, encoding="utf-8")
    exe = tmp_path / "probe"
    r = subprocess.run(["swiftc", "-o", str(exe), str(tmp_path / "main.swift")], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    run = subprocess.run([str(exe)], input=json.dumps([list(c) for c in PROBE_CASES]), capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    want = [cc.summary_skip(m, paper=p, feed=f) for m, p, f in PROBE_CASES]
    assert json.loads(run.stdout) == want
    assert want[:4] == [cc.SHORT_SKIP, "", cc.SHORT_SKIP, ""]


# ---------------------------------------------------------------- 重新抓取：旧正文短、新正文长，照样写摘要

def _refetch_article(markdown, title="A"):
    return {"url": "https://example.com/a", "title": title, "source": "S", "published": "", "publishedAt": "",
            "markdown": markdown, "images": {}, "titleGuessed": False, "imagesOnly": False}


def _model(prompts):
    return lambda: lambda p, **kw: prompts.append(p) or "TLDR: 新的一句\nTAGS: 甲\n- 要点"


def test_refetch_short_to_long_writes_summary(capture, monkeypatch, summary_rule):
    rel = _saved(capture, "20261205_短.md", "字" * 100)
    prompts = []
    monkeypatch.setattr(clip_capture, "_ask", _model(prompts))
    job = clip_capture._new_job("准备中")
    clip_capture._refetch_run(job, rel, _refetch_article("字" * 2000), str(capture), force=True, force_shorter=True)
    st = clip_capture.status(job)
    assert not st.get("error"), st
    text = (capture / rel).read_text()
    assert "\n## 摘要\n" in text and "新的一句" in text and len(prompts) == 1


FEED_REL = "Spark/信息跟进/AI Insider/20261129_B.md"


def _feed_file(root, body):
    d = root / "Spark" / "信息跟进" / "AI Insider"
    d.mkdir(parents=True, exist_ok=True)
    head = '---\ntitle: "B"\nsource: "AI Insider"\nurl: "https://example.com/a"\nclipped: 2026-11-29\n---\n\n# B\n\n- 来源：AI Insider\n\n'
    (d / "20261129_B.md").write_text(head + "## 正文\n\n" + body + "\n\n[阅读原文](https://example.com/a)\n", encoding="utf-8")
    (d / ".manifest.json").write_text(json.dumps({"entries": {
        "e2": {"entry": {"id": "e2", "title": "B"}, "ok": True, "relative_path": "20261129_B.md",
               "summary": {"tldr": "旧的", "body": ""}}}}), encoding="utf-8")
    return d


def test_refetch_feed_short_to_long_updates_ledger(capture, monkeypatch, summary_rule):
    d = _feed_file(capture, "字" * 100)
    prompts = []
    monkeypatch.setattr(clip_capture, "_ask", _model(prompts))
    job = clip_capture._new_job("准备中")
    clip_capture._refetch_run(job, FEED_REL, _refetch_article("字" * 2000, "B"), str(capture), force=True, force_shorter=True)
    assert not clip_capture.status(job).get("error")
    assert "## 摘要\n\n新的一句" in (d / "20261129_B.md").read_text()
    assert json.loads((d / ".manifest.json").read_text())["entries"]["e2"]["summary"]["tldr"] == "新的一句", "处理记录跟上"


def test_refetch_feed_teaser_skips_summary(capture, monkeypatch, summary_rule):
    """重新抓取的信息文章（_process 的 feed）：新正文只是预告就不写摘要。"""
    d = _feed_file(capture, "字" * 100)
    prompts = []
    monkeypatch.setattr(clip_capture, "_ask", _model(prompts))
    job = clip_capture._new_job("准备中")
    clip_capture._refetch_run(job, FEED_REL, _refetch_article(TEASER, "B"), str(capture), force=True, force_shorter=True)
    st = clip_capture.status(job)
    assert not st.get("error") and cc.TEASER_SKIP in st["warning"], st
    assert not any(p.startswith("你是资讯编辑") for p in prompts)
    assert "## 摘要" not in (d / "20261129_B.md").read_text()


def test_resummarize_feed_teaser_refused(capture, monkeypatch, summary_rule):
    """「重写摘要」拦信息文章的预告（_summary_skip 按路径认 feed）；同样的正文在剪藏里照写。"""
    _feed_file(capture, TEASER)
    monkeypatch.setattr(clip_capture, "_ask", lambda: pytest.fail("不该调模型"))
    with pytest.raises(remote_tasks.TaskError, match=cc.TEASER_SKIP):
        clip_capture.start_fill({"paths": [FEED_REL], "mode": "resummarize"})
    text = (capture / FEED_REL).read_text()
    assert clip_capture._summary_skip(FEED_REL, text) == cc.TEASER_SKIP
    assert clip_capture._summary_skip("Spark/剪藏/20261129_B.md", text) == ""


def test_paper_not_skipped(capture, monkeypatch, summary_rule):
    """论文不管字数：抓取（_process 的 paper）、重写摘要（_summary_skip 按路径认论文）都照写。"""
    prompts = []
    monkeypatch.setattr(clip_capture, "_ask", _model(prompts))
    job = clip_capture._new_job("准备中")
    art = dict(_refetch_article("很短的论文正文。"))
    notes = []
    s = clip_capture._process(job, art, str(capture), notes, clips.PAPERS_DIR)
    assert s is not None and len(prompts) == 1 and cc.SHORT_SKIP not in notes
    assert clip_capture._summary_skip("Spark/论文/20261205_x.md", _file("很短的论文正文。")) == ""
    assert clip_capture._summary_skip("Spark/剪藏/20261205_x.md", _file("很短的论文正文。")) == cc.SHORT_SKIP


# ---------------------------------------------------------------- 跳过摘要时的标题

TITLE_CASES = [
    ("Stop tuning chunk size. Chunk on headings instead.", "Stop tuning chunk size"),
    ("![](attachments/0123456789abcdef.jpg)\n\n**通往 RSI 的 5 级地图**：递归自我改进。还有后文", "通往 RSI 的 5 级地图：递归自我改进"),
    ("# 标题行\n\n正文", "标题行"),
    ("- 列表第一项！后面", "列表第一项"),
    ("[链接文字](https://example.com/very/long) 后面的话?", "链接文字 后面的话"),
    ("字" * 60, "字" * 40),
    ("Version 3.5 ships today", "Version 3.5 ships today"),
    ("", ""),
    ("![](attachments/0123456789abcdef.jpg)", ""),
    ("。\n\n第二段才有字。", "第二段才有字"),
    ("Emoji 😀 and 𠀀 here.", "Emoji 😀 and 𠀀 here"),
]


def test_title_from_body():
    for md, want in TITLE_CASES:
        assert cc.title_from_body(md) == want, md


def test_capture_skip_uses_first_sentence_as_title(capture, monkeypatch, summary_rule):
    prompts = []
    monkeypatch.setattr(clip_capture, "_ask", _model(prompts))
    job = wait(clip_capture.start(payload(title="example.com", markdown="很短的推文。后面一句。", titleGuessed=True)))
    assert not job["error"] and job["title"] == "很短的推文" and job["path"].endswith("_很短的推文.md") and prompts == []
    # 占位标题（stub_title）也换
    job = wait(clip_capture.start(payload(title=cc.stub_title("https://example.com/a"), markdown="另一条短讯！")))
    assert job["title"] == "另一条短讯"
    # 自己起的标题不动
    job = wait(clip_capture.start(payload(title="我起的", markdown="短。")))
    assert job["title"] == "我起的"


# ---------------------------------------------------------------- 信息订阅抓取（apps/summit/tracking）

def test_tracking_uses_summary_skip(tmp_path, monkeypatch, summary_rule):
    """tracking 写摘要前也认 summary_skip：中文 297 字（折算后超过 800、不算 tracking 的短文）不再调模型写摘要。"""
    from tests import test_feed_writer as fw
    sub = fw.sub.__wrapped__(tmp_path, monkeypatch)
    from apps.summit import tracking
    monkeypatch.setattr(tracking, "SHORT_ARTICLE_CHARS", tracking.SHORT_ARTICLE_CHARS_DEFAULT)
    zh = "今" * 297
    assert not tracking.is_short_article(zh) and cc.summary_skip(zh, feed=True) == cc.SHORT_SKIP
    prompts = []
    res = fw.process(sub, fw.entry(html=f"<p>{zh}</p>"), fw.llm_stub(prompts))
    assert res["ok"], res
    assert not any(p.startswith("你是资讯编辑") for p in prompts), "不调模型写摘要"
    assert "## 摘要" not in fw.read(sub, res["relative_path"])
    # 300 字照写
    res = fw.process(sub, fw.entry(eid="e2", title="长", html=f"<p>{'今' * 300}</p>"), fw.llm_stub(prompts))
    assert res["ok"] and any(p.startswith("你是资讯编辑") for p in prompts)


def test_feed_needs_summary_respects_tracking_short_rule(short_articles, summary_rule):
    """信息文章：tracking 有意不写摘要的短文（is_short_article）不提示补摘要；同样的正文在剪藏里照提示。"""
    zh = "今" * 200 + "abcde " * 40   # 440 字（够 300），折算 200×2.7 + 200 = 740，不到 800
    text = _file(zh)
    assert cc.is_short_article(zh) and not cc.summary_skip(zh, feed=True)
    assert not cc.needs_summary(text, feed=True) and clip_capture.fill_parts(text, feed=True) == ""
    assert cc.needs_summary(text) and clip_capture.fill_parts(text) == "summary"
    # 译文不算进字数：英文原文短、带了长译文的照样算短
    en = ("Short English note about one thing. " * 10).strip()
    assert cc.is_short_article(en)
    assert not cc.needs_summary(_file(en + "\n\n> " + "很长的中文译文。" * 60), feed=True)


def test_tracking_short_rule_moved_to_core():
    from apps.summit import tracking
    assert tracking._plain_text is cc.short_plain_text and tracking._CJK_CHAR_RE is cc.SHORT_CJK_RE
    assert tracking.SHORT_ARTICLE_CHARS_DEFAULT == 800 and tracking.SHORT_CJK_WEIGHT == cc.SHORT_CJK_WEIGHT


# ---------------------------------------------------------------- Mac 条目：能不能重写摘要

def test_reader_items_carry_resummarize(tmp_path, monkeypatch, summary_rule):
    from apps.read import server
    monkeypatch.setattr(server, "_CLIP_TEXT_CACHE", {})
    cases = {"Spark/剪藏/20261205_短.md": (_file("字" * 299), False),
             "Spark/剪藏/20261205_长.md": (_file("字" * 300), True),
             "Spark/剪藏/20261205_图.md": (_file("几个字\n\n![](attachments/0123456789abcdef.jpg)"), True),
             "Spark/论文/20261205_论文.md": (_file("短"), True),
             "Spark/信息跟进/AI Insider/20261205_预告.md": (_file(TEASER), False)}
    for rel, (text, want) in cases.items():
        full = tmp_path / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text, encoding="utf-8")
        assert server._clip_text_flags(str(full), rel, rel.startswith("Spark/论文/"))[5] is want, rel


def test_reader_api_resummarize_field(capture, summary_rule):
    from tests.test_reader import _client
    _saved(capture, "20261205_短.md", "字" * 299)
    long_rel = _saved(capture, "20261205_长.md", "字" * 300)
    (capture / long_rel).write_text(_file("字" * 300).replace('title: "A"', 'title: "长"').replace("# A", "# 长"), encoding="utf-8")
    items = _client().get("/read/api/items?place=clips").json["items"]
    got = {i["title"]: i["resummarize"] for i in items}
    assert got == {"A": False, "长": True}, got


def test_reader_items_carry_lacks_summary(tmp_path, monkeypatch, summary_rule):
    """Mac 菜单名「写摘要」/「重写摘要」按它定：没有整行「## 摘要」才是 True（同 clip_compose.lacks_summary、手机 lacksSummary）。"""
    from apps.read import server
    monkeypatch.setattr(server, "_CLIP_TEXT_CACHE", {})
    cases = {"Spark/剪藏/20261205_无.md": (_file("字" * 300), True),
             "Spark/剪藏/20261205_有.md": (_file("字" * 300, summary=True), False),
             "Spark/剪藏/20261205_行尾.md": (_file("字" * 300).replace("## 正文", "## 摘要 \r\n\n旧\n\n## 正文"), False)}
    for rel, (text, want) in cases.items():
        full = tmp_path / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text, encoding="utf-8")
        flags = server._clip_text_flags(str(full), rel, False)
        assert len(flags) == 8 and flags[7] is want, rel
    assert server._clip_text_flags(str(tmp_path / "没有.md"), "Spark/剪藏/没有.md", False)[7] is False   # 读不到：按有摘要算


def test_reader_api_lacks_summary_field(capture, summary_rule):
    from tests.test_reader import _client
    _saved(capture, "20261205_无.md", "字" * 300)
    has = _saved(capture, "20261205_有.md", "字" * 300)
    (capture / has).write_text(_file("字" * 300, summary=True).replace('title: "A"', 'title: "有"').replace("# A", "# 有"), encoding="utf-8")
    items = _client().get("/read/api/items?place=clips").json["items"]
    got = {i["title"]: i.get("lacksSummary") for i in items}
    assert got == {"A": True, "有": None}, got   # 有摘要的不带这个键


# ---------------------------------------------------------------- 手机：用到的地方

def test_phone_call_sites():
    src = _swift("Clips.swift")
    # 抓取：纯图片的文章不按字数算（S17）；跳过时标题用正文第一句
    assert "let skip = a.imagesOnly == true ? nil\n                : Clips.summarySkip(a.markdown," in src
    assert "if skip != nil, a.titleGuessed == true || a.title == LaterRule.stubTitle(a.url) {" in src
    assert "let t = Clips.titleFromBody(a.markdown)" in src
    shell = _swift("ReaderShell.swift")
    # 阅读页「重写摘要」按钮（S18）
    can = shell[shell.index("private var canResummarize: Bool {"):shell.index("/// 要翻译的那段正文")]
    assert "return Clips.summarySkip(body, paper: PathRules.isPaper(path), feed: PathRules.isFeedArticle(path)) == nil" in can
    assert "let body = Self.translatable(text, paper: PathRules.isPaper(path)) ?? text" in can


def test_phone_patterns_same():
    src = _swift("Clips.swift")
    assert f'static let imagePattern = #"{cc.IMAGE_RE}"#' in src
    assert f'static let ellipsisTail = #"{cc.ELLIPSIS_TAIL}"#' in src
    assert f"static let titleFromBodyMax = {cc.TITLE_FROM_BODY_MAX}\n" in src


def test_phone_title_from_body_same(tmp_path):
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    src = _swift("Clips.swift")
    a = src.index("    /// Markdown 图片（电脑 clip_compose.IMAGE_RE）")
    b = src.index("    /// 中文正文末尾的省略号", a)
    c = src.index("    static let titleFromBodyMax")
    d = src.index("    /// 论文不看长短都用这一份", c)
    main = ("import Foundation\nenum Clips {\n" + src[a:b] + src[c:d] + "}\n"
            "let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String]\n"
            "print(String(data: try! JSONSerialization.data(withJSONObject: input.map(Clips.titleFromBody)), encoding: .utf8)!)\n")
    (tmp_path / "main.swift").write_text(main, encoding="utf-8")
    exe = tmp_path / "probe"
    r = subprocess.run(["swiftc", "-o", str(exe), str(tmp_path / "main.swift")], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    run = subprocess.run([str(exe)], input=json.dumps([m for m, _ in TITLE_CASES]), capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == [w for _, w in TITLE_CASES]


def test_guide_prompt_no_author_placeholder():
    src = _swift("Clips.swift")
    for text in (cc.GUIDE_PROMPT, src):
        assert "作者的主要观点或做法" not in text
    assert "<一两段话：主要观点或做法，可以用「- 」列几条>" in cc.GUIDE_PROMPT
    assert "### 作者的观点与论据" not in cc.DEEP_PROMPT, "详细档（方案 B）不再有这一节"


def test_tracking_threshold_is_its_own(monkeypatch):
    """tracking.is_short_article 用 tracking 自己的 SHORT_ARTICLE_CHARS（以前的测试只关 tracking 那份）。"""
    from apps.summit import tracking
    monkeypatch.setattr(cc, "SHORT_ARTICLE_CHARS", 800)
    monkeypatch.setattr(tracking, "SHORT_ARTICLE_CHARS", 0)
    assert cc.is_short_article("Short note.") and not tracking.is_short_article("Short note.")
    monkeypatch.setattr(tracking, "SHORT_ARTICLE_CHARS", 800)
    monkeypatch.setattr(cc, "SHORT_ARTICLE_CHARS", 0)
    assert tracking.is_short_article("Short note.") and not cc.is_short_article("Short note.")
