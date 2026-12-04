"""信息文章的「重新抓取」走订阅收文章的那一套（sources.fetch_source_article，不读不写缓存）；
剪藏、论文、对不上订阅的信息文章照旧走 clip_capture.fetch_article。全部用假的抓取函数，不联网。"""

import json
import os

import pytest

from core import clip_capture, clip_compose, clips, sources
from core import subscriptions_store
from tests.test_later import EN, NEW_PARA, _fake_model, _full_doc, _write, capture, wait  # noqa: F401  capture 是夹具

SUB = "antirez.com"
REL = f"Spark/信息/{SUB}/20261109_旧.md"
URL = "https://example.com/a"   # _full_doc 文件头里的原文链接


def _page_html():
    """文章页里挑出来的正文容器：开头是重复的标题（订阅那一套会切掉），一张图，三段英文（前两段跟旧正文一样）。"""
    return (f"<article><h1>我改的名字</h1><p><img src='https://img.example.com/p.png'></p>"
            f"<p>{EN[0]}</p><p>{EN[1]}</p><p>{NEW_PARA}</p></article>")


@pytest.fixture
def feed(capture, monkeypatch):
    """登记一个信息订阅（文件夹在临时库里），放一篇用户写过各种东西的信息文章和它的处理记录。"""
    monkeypatch.setattr(subscriptions_store, "STORE_PATH", str(capture / "subscriptions.json"))
    folder = capture / "Spark" / "信息" / SUB
    (capture / "subscriptions.json").write_text(json.dumps([{
        "id": "s1", "kind": "track", "name": SUB, "category": "博客", "url": "http://antirez.com/rss",
        "source_type": "rss", "folder": str(folder)}]), encoding="utf-8")
    f = _write(capture, REL, _full_doc())
    (folder / ".manifest.json").write_text(json.dumps({"entries": {"guid-73": {
        "entry": {"id": "guid-73", "title": "我改的名字", "url": URL, "source_type": "rss"},
        "ok": True, "relative_path": "20261109_旧.md", "summary": {"tldr": "我改的一句话", "body": ""}}}}),
        encoding="utf-8")
    monkeypatch.setattr(clip_capture, "_ask", lambda: _fake_model())
    monkeypatch.setattr(sources, "fetch_rss_playlist", _feed_down)   # 默认订阅源打不开：只用处理记录里那份
    monkeypatch.setattr(clip_capture, "_FEED_CACHE", {})   # 进程里的订阅源缓存：每个用例从空的开始
    return f


def _feed_down(url):
    raise RuntimeError("无法打开该地址（测试里不联网）")


def _spy_source(monkeypatch, html=None, exc=None):
    """真的 fetch_source_article，只把联网那一步（_fetch_generic_article_body）换成假的；记下每次的参数。"""
    calls, pages = [], []
    real = sources.fetch_source_article

    def body(url, *, raise_network=False):
        pages.append(url)
        if exc:
            raise exc
        h = html or _page_html()
        return {"paragraphs": sources._substantial_paragraphs(h), "html": h, "base": url}

    def spy(entry, cache_dir, **kw):
        calls.append((dict(entry), cache_dir, kw))
        return real(entry, cache_dir, **kw)
    monkeypatch.setattr(sources, "_fetch_generic_article_body", body)
    monkeypatch.setattr(sources, "fetch_source_article", spy)
    return calls, pages


def test_feed_refetch_uses_source_article_and_skips_cache(feed, capture, monkeypatch):
    folder = capture / "Spark" / "信息" / SUB
    cache = folder / ".cache" / "sources"
    cache.mkdir(parents=True)
    # 旧缓存：读了它就拿不到新段落
    (cache / "guid-73.rss.json").write_text(json.dumps({
        "paragraphs": [[0.0, "old"]], "markdown": "旧缓存的正文。", "images": {}, "lang": "en"}), encoding="utf-8")
    got_images = []
    monkeypatch.setattr(clips, "download_images", lambda images, root: (got_images.append(dict(images)) or (len(images), 0)))
    calls, pages = _spy_source(monkeypatch)
    job = wait(clip_capture.start_refetch({"path": REL, "force": True}))
    assert not job["error"], job
    assert len(calls) == 1 and calls[0][2].get("refresh") is True, "走订阅那一套，带跳过缓存"
    entry, cache_dir, _ = calls[0]
    assert entry["id"] == "guid-73" and entry["source_type"] == "rss" and entry["url"] == URL
    assert cache_dir == str(cache)
    assert pages == [URL], "真的去文章页抓了"
    text = feed.read_text()
    body = clip_compose.body_of(text)
    assert "我改的名字" not in body.split("\n\n")[0], "开头重复的标题按订阅那一套切掉"
    assert "](attachments/" in body, "图片在正文里"
    assert f"=={EN[0][:20]}==[^note-1]{EN[0][20:]}\n\n> 旧译0" in body, "没变的段落连划线、译文一起留着"
    assert f"{NEW_PARA}\n\n> 中文" in body, "新段落翻译了"
    assert "## 以前的划线" in text and "==这一段原文会变==" in text, "找不到原处的划线放进「以前的划线」"
    assert "starred: true" in text and "pinned: true" in text and "later:" in text
    assert text.startswith(_full_doc()[:_full_doc().index("## 正文\n\n")]), "文件头、摘要不动"
    # 图片：键是库内写法 <文件夹>/attachments/<名>，跟剪藏的重新抓取一样由 _process 下载、记来源表
    keys = [k for d in got_images for k in d]
    assert keys and all(k.startswith(f"Spark/信息/{SUB}/attachments/") for k in keys)
    assert list(clips.load_image_sources(str(folder)).values()) == ["https://img.example.com/p.png"], \
        "原地址记进订阅文件夹的来源表：图丢了打开时按表补"
    # 重新抓取不写缓存：原来那份留着
    assert json.loads((cache / "guid-73.rss.json").read_text())["markdown"] == "旧缓存的正文。"


def test_feed_refetch_without_manifest_row_uses_url(feed, capture, monkeypatch):
    folder = capture / "Spark" / "信息" / SUB
    (folder / ".manifest.json").write_text(json.dumps({"entries": {}}), encoding="utf-8")
    calls, _ = _spy_source(monkeypatch)
    job = wait(clip_capture.start_refetch({"path": REL, "force": True}))
    assert not job["error"], job
    entry = calls[0][0]
    assert "id" not in entry and entry["url"] == URL and entry["source_type"] == "rss"
    assert not (folder / ".cache").exists(), "不写缓存，也不建缓存目录"


def test_clip_refetch_still_uses_fetch_article(feed, capture, monkeypatch):
    def no_source(*a, **kw):
        raise AssertionError("剪藏不走订阅那一套")
    monkeypatch.setattr(sources, "fetch_source_article", no_source)
    seen = []

    def fetch(url):
        seen.append(url)
        return dict(url=url, title="网页标题", source="example.com", published="", publishedAt="",
                    markdown="\n\n".join([EN[0], EN[1], NEW_PARA]), images={}, titleGuessed=False, imagesOnly=False)
    monkeypatch.setattr(clip_capture, "fetch_article", fetch)
    f = _write(capture, "Spark/剪藏/20261109_旧.md", _full_doc())
    job = wait(clip_capture.start_refetch({"path": "Spark/剪藏/20261109_旧.md", "force": True}))
    assert not job["error"], job
    assert seen == [URL] and NEW_PARA in f.read_text()


def test_feed_refetch_without_subscription_falls_back(feed, capture, monkeypatch):
    (capture / "subscriptions.json").write_text("[]", encoding="utf-8")   # 文件夹对不上任何订阅

    def no_source(*a, **kw):
        raise AssertionError("找不到订阅时不走订阅那一套")
    monkeypatch.setattr(sources, "fetch_source_article", no_source)
    seen = []

    def fetch(url):
        seen.append(url)
        return dict(url=url, title="", source="example.com", published="", publishedAt="",
                    markdown="\n\n".join([EN[0], EN[1], NEW_PARA]), images={}, titleGuessed=False, imagesOnly=False)
    monkeypatch.setattr(clip_capture, "fetch_article", fetch)
    job = wait(clip_capture.start_refetch({"path": REL, "force": True}))
    assert not job["error"], job
    assert seen == [URL] and NEW_PARA in feed.read_text()


def test_feed_refetch_other_source_type_falls_back(feed, capture, monkeypatch):
    data = json.loads((capture / "subscriptions.json").read_text())
    data[0]["source_type"] = "wechat"   # manifest 里没存 feed 正文：照旧走 fetch_article
    (capture / "subscriptions.json").write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(sources, "fetch_source_article", lambda *a, **kw: pytest.fail("不该走订阅那一套"))
    seen = []
    monkeypatch.setattr(clip_capture, "fetch_article", lambda url: seen.append(url) or dict(
        url=url, title="", source="", published="", publishedAt="", markdown=NEW_PARA, images={},
        titleGuessed=False, imagesOnly=False))
    job = wait(clip_capture.start_refetch({"path": REL, "force": True}))
    assert not job["error"], job
    assert seen == [URL]


@pytest.mark.parametrize("exc", [sources.FetchBlocked("网站拦截了自动抓取"), sources.PageGone(404), None])
def test_feed_refetch_errors_leave_file(feed, capture, monkeypatch, exc):
    before = feed.read_bytes()
    if exc is None:   # 页面上抠不出正文：fetch_source_article 返回 None
        monkeypatch.setattr(sources, "_fetch_generic_article_body", lambda url, raise_network=False: None)
    else:
        _spy_source(monkeypatch, exc=exc)
    job = wait(clip_capture.start_refetch({"path": REL, "force": True}))
    assert job["error"].startswith("没抓到正文："), job
    if exc is not None:
        assert str(exc) in job["error"]
    assert feed.read_bytes() == before, "文件一字不动"


def test_fetch_source_article_refresh_skips_cache(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "e1.rss.json").write_text(json.dumps({
        "paragraphs": [[0.0, "old"]], "markdown": "旧缓存的正文。", "images": {}, "lang": "en"}), encoding="utf-8")
    pages = []

    def body(url, *, raise_network=False):
        pages.append(url)
        h = _page_html()
        return {"paragraphs": sources._substantial_paragraphs(h), "html": h, "base": url}
    monkeypatch.setattr(sources, "_fetch_generic_article_body", body)
    entry = {"id": "e1", "source_type": "rss", "url": URL}
    assert sources.fetch_source_article(dict(entry), str(cache))["markdown"] == "旧缓存的正文。"
    assert pages == [], "不带 refresh 照旧读缓存"
    got = sources.fetch_source_article(dict(entry), str(cache), refresh=True)
    assert pages == [URL] and NEW_PARA in got["markdown"]
    assert json.loads((cache / "e1.rss.json").read_text())["markdown"] == "旧缓存的正文。", "refresh 不写缓存"
    assert sources.fetch_source_article(dict(entry), str(tmp_path / "none"), refresh=True)
    assert not (tmp_path / "none").exists(), "refresh 不建缓存目录"


def test_feed_refetch_uses_feed_body_when_page_has_none(feed, capture, monkeypatch):
    """正文只在 feed 里的站（antirez：文章页的 <article> 里只有标题）：重新拉订阅源，按 id 找到这一条，用 feed 里的正文。"""
    feed_html = "".join(f"<p>{t}</p>" for t in (EN[0], EN[1], NEW_PARA))
    asked = []

    def playlist(url):
        asked.append(url)
        return {"entries": [{"id": "other", "url": "https://example.com/b", "rss_content_html": "<p>别的</p>"},
                            {"id": "guid-73", "url": URL, "rss_content_html": feed_html, "rss_lang": "en"}]}
    monkeypatch.setattr(sources, "fetch_rss_playlist", playlist)
    calls, pages = _spy_source(monkeypatch)
    monkeypatch.setattr(sources, "_fetch_generic_article_body",
                        lambda url, raise_network=False: pages.append(url))   # 文章页抠不出正文
    job = wait(clip_capture.start_refetch({"path": REL, "force": True}))
    assert not job["error"], job
    assert asked == ["http://antirez.com/rss"]
    assert calls[0][0]["rss_content_html"] == feed_html and calls[0][2] == {"strict_fetch": True, "refresh": True}
    assert pages == [], "feed 里是全文：不去文章页"
    assert f"{NEW_PARA}\n\n> 中文" in clip_compose.body_of(feed.read_text())


@pytest.mark.parametrize("blocked", [True, False])
def test_feed_refetch_excerpt_only_leaves_file(feed, capture, monkeypatch, blocked):
    """feed 里只有节选：文章页被拦截（blocked），或文章页抠出来的不比节选长：不拿节选盖掉原来的全文，任务报错，文件不动。"""
    excerpt = f"<p>{EN[0]}</p><p>{EN[1]} […]</p>"
    assert sources._is_feed_excerpt(sources._html_to_paragraphs(excerpt), excerpt)
    monkeypatch.setattr(sources, "fetch_rss_playlist", lambda url: {"entries": [
        {"id": "guid-73", "url": URL, "rss_content_html": excerpt}]})
    _spy_source(monkeypatch, html=excerpt, exc=sources.FetchBlocked("网站拦截了自动抓取") if blocked else None)
    before = feed.read_bytes()
    job = wait(clip_capture.start_refetch({"path": REL, "force": True}))
    assert job["error"].startswith("没抓到正文："), job
    assert ("拦截" if blocked else "节选") in job["error"]
    assert feed.read_bytes() == before


# ---------------------------------------------------------------- 新正文明显变短：不覆盖

LONG = [f"Long original paragraph {i} explaining caches, queues, latency budgets and failure modes in detail."
        for i in range(12)]   # 每段 97 字左右，12 段 1166 字


def _long_doc(paras, translated=True):
    body = "\n\n".join(f"{p}\n\n> 这是第{i}段的中文译文，很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长很长。"
                       if translated else p for i, p in enumerate(paras))
    return ('---\ntitle: "旧"\nsource: "S"\nurl: "https://example.com/a"\nclipped: 2026-11-09\nstarred: true\n---\n\n'
            f"# 旧\n\n- 来源：S\n\n## 摘要\n\n旧摘要\n\n## 正文\n\n{body}\n\n[阅读原文](https://example.com/a)\n")


def _fetch_md(monkeypatch, markdown):
    monkeypatch.setattr(clip_capture, "fetch_article", lambda url: dict(
        url=url, title="", source="", published="", publishedAt="", markdown=markdown, images={},
        titleGuessed=False, imagesOnly=False))


def test_much_shorter_body_is_refused(capture, monkeypatch):
    asked = []
    monkeypatch.setattr(clip_capture, "_ask", lambda: (lambda *a, **kw: asked.append(a) or ""))
    f = _write(capture, "Spark/剪藏/20261109_旧.md", _long_doc(LONG))
    before = f.read_bytes()
    fresh = "\n\n".join(LONG[:5] + [NEW_PARA])   # 560 字左右，不到 1166 的 60%；新段落要翻译
    _fetch_md(monkeypatch, fresh)
    processed = []
    real_process = clip_capture._process
    monkeypatch.setattr(clip_capture, "_process", lambda *a, **kw: processed.append(a) or real_process(*a, **kw))
    job = wait(clip_capture.start_refetch({"path": "Spark/剪藏/20261109_旧.md", "force": True}))
    assert job["error"].startswith("新抓的正文比原来短很多（新 ") and job["error"].endswith("字），没覆盖"), job
    new_n, old_n = clip_capture._much_shorter(before.decode(), fresh)
    assert f"（新 {new_n} 字 / 原 {old_n} 字）" in job["error"] and old_n == sum(len(p) for p in LONG)
    assert f.read_bytes() == before and asked == [] and processed == [], \
        "文件不动；在下图、写摘要、翻译之前就挡下（不靠写回前那一次）"


def test_force_shorter_overwrites(capture, monkeypatch):
    f = _write(capture, "Spark/剪藏/20261109_旧.md", _long_doc(LONG))
    _fetch_md(monkeypatch, "\n\n".join(LONG[:5]))
    job = wait(clip_capture.start_refetch({"path": "Spark/剪藏/20261109_旧.md", "force": True, "force_shorter": True}))
    assert not job["error"], job
    assert LONG[11] not in f.read_text() and LONG[4] in f.read_text()


def test_shorter_counts_original_only_and_needs_800_chars():
    old = _long_doc(LONG)   # 译文不算：原文 1166 字，60% 是 699.6 字
    assert clip_capture._much_shorter(old, "\n\n".join(LONG[:8])) is None, "776 字，不短于 60%"
    assert clip_capture._much_shorter(old, "\n\n".join(LONG[:7])) == (679, 1166), "679 字，短于 60%"
    small = _long_doc(LONG[:8])   # 原文 776 字，不超过 800：再短也不挡
    assert clip_capture._much_shorter(small, LONG[0]) is None
    # ericmigi 那篇的数字：新 285 字、旧 453 字——旧的不超过 800，不挡
    assert clip_capture._much_shorter(_long_doc(["x" * 453], translated=False), "y" * 285) is None


def test_shorter_rechecked_against_file_at_save_time(capture, monkeypatch):
    """抓取的时候文件被换成了更长的正文：写回前按最新的文件再比一次，不覆盖。"""
    f = _write(capture, "Spark/剪藏/20261109_旧.md", _long_doc(LONG[:6]))   # 原文不到 800 字：开头不挡
    longer = _long_doc(LONG)

    def fetch(url):
        f.write_text(longer, encoding="utf-8")
        return dict(url=url, title="", source="", published="", publishedAt="", markdown="\n\n".join(LONG[:5]),
                    images={}, titleGuessed=False, imagesOnly=False)
    monkeypatch.setattr(clip_capture, "fetch_article", fetch)
    job = wait(clip_capture.start_refetch({"path": "Spark/剪藏/20261109_旧.md", "force": True}))
    assert "比原来短很多" in (job["error"] or ""), job
    assert f.read_text() == longer


# ---------------------------------------------------------------- Medium 会员文章的预告页

MEDIUM_URL = "https://pub.towardsai.net/some-story-24e79d072607?source=rss----98111c9905da---4"


def test_medium_member_preview_leaves_file(feed, capture, monkeypatch):
    head = _full_doc().replace(URL, MEDIUM_URL)
    feed.write_text(head, encoding="utf-8")
    before = feed.read_bytes()
    preview = ("<article><p>Member-only story</p><p><a href='https://medium.com/tag/ai'>AI</a></p>"
               + "".join(f"<p>{t}</p>" for t in LONG[:6]) + "</article>")
    _spy_source(monkeypatch, html=preview)
    job = wait(clip_capture.start_refetch({"path": REL, "force": True}))
    assert job["error"] == "没抓到正文：只抓到订阅源里的节选，没抓到全文（Medium 会员文章的预告）", job
    assert feed.read_bytes() == before


def test_medium_member_only_rules():
    md = {"markdown": "Member-only story\n\n[AI](https://medium.com/tag/ai)\n\nText.", "paragraphs": [(0.0, "Text.")]}
    assert sources.medium_member_only({"source_type": "rss", "url": MEDIUM_URL}, md)
    assert sources.medium_member_only({"source_type": "rss", "url": "https://medium.com/@a/x"}, md)
    assert not sources.medium_member_only({"source_type": "rss", "url": "https://example.com/x"}, md), "不是 Medium 的不认"
    full = {"markdown": "\n\n".join(LONG), "paragraphs": [(0.0, p) for p in LONG]}
    assert not sources.medium_member_only({"source_type": "rss", "url": MEDIUM_URL}, full), "免费文章（全文）不算"
    # 信息跟进原来的认法：feed 里只有一句简介，抠出的正文仍是这句
    teaser = "<p>Short teaser sentence about agents and memory limits for builders…</p>"
    e = {"source_type": "rss", "url": MEDIUM_URL, "rss_content_html": teaser}
    assert sources.medium_teaser_only(e)
    from apps.summit import tracking
    assert tracking._medium_teaser_only is sources.medium_teaser_only and tracking.MEMBER_ONLY_NOTE == sources.MEMBER_ONLY_NOTE


# ---------------------------------------------------------------- 假划线：旧正文里的代码「== NULL」

C_CODE = ("static int f(struct node *p, struct node *q) { if (p == NULL) return -1; "
          "while (q->next == NULL) q = q->parent; return 0; }")


def test_fake_highlights_from_code_are_refused(capture, monkeypatch):
    """旧正文是压成一段的 C 代码，含两个「== NULL」：划线规则把中间那段当成划线，换正文后找不到原处，
    会多出「以前的划线」。旧文件没有这一节：不写，任务报错，不调模型。"""
    asked = []
    monkeypatch.setattr(clip_capture, "_ask", lambda: (lambda *a, **kw: asked.append(a) or ""))
    old = ('---\ntitle: "旧"\nsource: "S"\nurl: "https://example.com/a"\nclipped: 2026-11-09\n---\n\n# 旧\n\n'
           f"## 摘要\n\n旧摘要\n\n## 正文\n\n{EN[0]}\n\n{C_CODE}\n\n[阅读原文](https://example.com/a)\n")
    f = _write(capture, "Spark/剪藏/20261109_旧.md", old)
    fresh = "\n\n".join([EN[0], "```c\n" + C_CODE.replace("; ", ";\n") + "\n```", NEW_PARA])
    blocks = clip_compose.markdown_blocks(fresh)
    assert "## 以前的划线" in clip_capture._with_new_body(old, blocks, fresh, False, None), "不挡的话会多出这一节"
    _fetch_md(monkeypatch, fresh)
    job = wait(clip_capture.start_refetch({"path": "Spark/剪藏/20261109_旧.md", "force": True}))
    assert job["error"] == "重抓后有划线对不上原处，没有写入", job
    assert f.read_text() == old and asked == []


def test_carried_section_rechecked_at_save_time(capture, monkeypatch):
    """抓取的时候文件被换成了带「== NULL」代码的正文：写回前按最新的文件再查一次，不写。"""
    plain = ('---\ntitle: "旧"\nsource: "S"\nurl: "https://example.com/a"\nclipped: 2026-11-09\n---\n\n# 旧\n\n'
             f"## 摘要\n\n旧摘要\n\n## 正文\n\n{EN[0]}\n\n[阅读原文](https://example.com/a)\n")
    f = _write(capture, "Spark/剪藏/20261109_旧.md", plain)
    coded = plain.replace(f"{EN[0]}\n\n[阅读", f"{EN[0]}\n\n{C_CODE}\n\n[阅读")

    def fetch(url):
        f.write_text(coded, encoding="utf-8")
        return dict(url=url, title="", source="", published="", publishedAt="", markdown=f"{EN[0]}\n\n{NEW_PARA}",
                    images={}, titleGuessed=False, imagesOnly=False)
    monkeypatch.setattr(clip_capture, "fetch_article", fetch)
    job = wait(clip_capture.start_refetch({"path": "Spark/剪藏/20261109_旧.md", "force": True}))
    assert job["error"] == "重抓后有划线对不上原处，没有写入", job
    assert f.read_text() == coded


# ---------------------------------------------------------------- 缓存：重新抓取不写

def test_rejected_member_preview_keeps_good_cache(feed, capture, monkeypatch):
    feed.write_text(_full_doc().replace(URL, MEDIUM_URL), encoding="utf-8")
    cache = capture / "Spark" / "信息" / SUB / ".cache" / "sources"
    cache.mkdir(parents=True)
    good = {"paragraphs": [[0.0, p] for p in LONG], "markdown": "\n\n".join(LONG), "images": {}, "lang": "en"}
    (cache / "guid-73.rss.json").write_text(json.dumps(good), encoding="utf-8")
    before = (cache / "guid-73.rss.json").read_bytes()
    _spy_source(monkeypatch, html="<article><p>Member-only story</p>"
                                  + "".join(f"<p>{t}</p>" for t in LONG[:6]) + "</article>")
    job = wait(clip_capture.start_refetch({"path": REL, "force": True}))
    assert "Medium 会员文章的预告" in job["error"], job
    assert (cache / "guid-73.rss.json").read_bytes() == before, "缓存里还是原来的好全文"
    assert os.listdir(cache) == ["guid-73.rss.json"]


# ---------------------------------------------------------------- 订阅源：在进程里按地址缓存

def _second_article(capture):
    folder = capture / "Spark" / "信息" / SUB
    f2 = _write(capture, f"Spark/信息/{SUB}/20261110_二.md", _full_doc().replace(URL, "https://example.com/b"))
    m = json.loads((folder / ".manifest.json").read_text())
    m["entries"]["guid-74"] = {"entry": {"id": "guid-74", "title": "二", "url": "https://example.com/b",
                                         "source_type": "rss"}, "ok": True, "relative_path": "20261110_二.md"}
    (folder / ".manifest.json").write_text(json.dumps(m), encoding="utf-8")
    return f2


@pytest.mark.parametrize("ttl, downloads", [(600, 1), (0, 2)])
def test_feed_downloaded_once_for_two_articles(feed, capture, monkeypatch, ttl, downloads):
    _second_article(capture)
    monkeypatch.setattr(clip_capture, "FEED_CACHE_SECONDS", ttl)
    asked = []
    monkeypatch.setattr(sources, "fetch_rss_playlist", lambda url: asked.append(url) or {"entries": []})
    _spy_source(monkeypatch)
    for rel in (REL, f"Spark/信息/{SUB}/20261110_二.md"):
        job = wait(clip_capture.start_refetch({"path": rel, "force": True}))
        assert not job["error"], job
    assert asked == ["http://antirez.com/rss"] * downloads, "10 分钟内同一订阅只下载一次源；过期了再下"


def test_feed_failure_not_cached(feed, capture, monkeypatch):
    calls = []

    def flaky(url):
        calls.append(url)
        if len(calls) == 1:
            raise RuntimeError("无法打开该地址")
        return {"entries": []}
    monkeypatch.setattr(sources, "fetch_rss_playlist", flaky)
    _spy_source(monkeypatch)
    for _ in range(2):
        assert not wait(clip_capture.start_refetch({"path": REL, "force": True}))["error"]
    assert len(calls) == 2, "取不到的不缓存，下一篇再试"


# ---------------------------------------------------------------- 去订阅源里找这一条：按 id、按网址

FEED_A = "".join(f"<p>{t}</p>" for t in (EN[0], EN[1], "Feed item A paragraph that only the id-matched item has."))
FEED_B = "".join(f"<p>{t}</p>" for t in (EN[0], EN[1], "Feed item B paragraph that only the url-matched item has."))


def _feed_items(monkeypatch, items):
    monkeypatch.setattr(sources, "fetch_rss_playlist", lambda url: {"entries": [dict(e) for e in items]})
    calls, pages = _spy_source(monkeypatch)
    monkeypatch.setattr(sources, "_fetch_generic_article_body", lambda url, raise_network=False: pages.append(url))
    return calls, pages


def _manifest_url(capture, url):
    p = capture / "Spark" / "信息" / SUB / ".manifest.json"
    m = json.loads(p.read_text())
    m["entries"]["guid-73"]["entry"]["url"] = url
    p.write_text(json.dumps(m), encoding="utf-8")


def test_feed_item_found_by_url_only(feed, capture, monkeypatch):
    calls, pages = _feed_items(monkeypatch, [{"id": "guid-new", "url": URL, "rss_content_html": FEED_B}])
    job = wait(clip_capture.start_refetch({"path": REL, "force": True}))
    assert not job["error"], job
    assert calls[0][0]["rss_content_html"] == FEED_B and pages == []
    assert "item B" in feed.read_text()


def test_feed_item_id_wins_over_url_when_urls_agree(feed, capture, monkeypatch):
    _manifest_url(capture, URL + "?utm_source=rss")   # 去掉查询串跟文件头的一样：这行的 id 可信
    calls, _ = _feed_items(monkeypatch, [{"id": "guid-73", "url": "https://example.com/a-moved", "rss_content_html": FEED_A},
                                         {"id": "other", "url": URL, "rss_content_html": FEED_B}])
    job = wait(clip_capture.start_refetch({"path": REL, "force": True}))
    assert not job["error"], job
    assert calls[0][0]["id"] == "guid-73" and calls[0][0]["rss_content_html"] == FEED_A
    assert "item A" in feed.read_text()


def test_feed_item_by_file_url_when_manifest_url_differs(feed, capture, monkeypatch):
    _manifest_url(capture, "https://example.com/some-other-post")   # 这行记的是别的文章：不用它的 id
    calls, _ = _feed_items(monkeypatch, [{"id": "guid-73", "url": "https://example.com/some-other-post",
                                          "rss_content_html": FEED_A},
                                         {"id": "other", "url": URL, "rss_content_html": FEED_B}])
    job = wait(clip_capture.start_refetch({"path": REL, "force": True}))
    assert not job["error"], job
    assert "id" not in calls[0][0] and calls[0][0]["url"] == URL and calls[0][0]["rss_content_html"] == FEED_B
    assert "item B" in feed.read_text()


def test_feed_item_does_not_override_entry_keys(feed, capture, monkeypatch):
    calls, _ = _feed_items(monkeypatch, [{"id": "guid-73", "url": "https://elsewhere.example/x", "title": "Feed 标题",
                                          "publish_date": "2001-01-01", "rss_content_html": FEED_A, "rss_lang": "en"}])
    job = wait(clip_capture.start_refetch({"path": REL, "force": True}))
    assert not job["error"], job
    entry = calls[0][0]
    assert (entry["id"], entry["url"], entry["title"]) == ("guid-73", URL, "我改的名字")
    assert "publish_date" not in entry and entry["rss_lang"] == "en", "只并 rss_ 开头的几项"


# ---------------------------------------------------------------- NFD 写法的文件夹和文件名

def test_feed_entry_matches_nfd_folder_and_file_name(tmp_path):
    import unicodedata
    nfd = lambda s: unicodedata.normalize("NFD", s)  # noqa: E731
    name, file = "Café 博客", "20261109_Café.md"
    assert nfd(name) != name and nfd(file) != file
    folder = tmp_path / "Spark" / "信息" / name
    folder.mkdir(parents=True)
    (folder / file).write_text("x", encoding="utf-8")
    (folder / ".manifest.json").write_text(json.dumps({"entries": {"g1": {
        "entry": {"id": "g1", "title": "Café", "url": URL}, "ok": True, "relative_path": nfd(file)}}}),
        encoding="utf-8")
    subs = [{"kind": "track", "name": name, "source_type": "rss", "url": "https://example.com/feed",
             "folder": nfd(str(folder))}]
    found = clip_capture.feed_entry(str(tmp_path), f"Spark/信息/{name}/{file}", URL, subs)
    assert found is not None, "订阅列表里的文件夹是 NFD 写法也认得出"
    assert found[1]["id"] == "g1" and found[1]["title"] == "Café", "处理记录里的文件名是 NFD 写法也找得到那一行"


# ---------------------------------------------------------------- 「Related posts」直接写在正文容器里（johndcook.com）

def test_related_heading_inside_entry_content_keeps_body():
    """WordPress 把「Related posts」小标题和列表直接写在 .entry-content 里、后面还有脚注：只摘小标题和那个列表，
    正文、脚注都留着（以前整个 .entry-content 被摘掉，文章页抠不出正文）。"""
    from bs4 import BeautifulSoup
    body = "".join(f"<p>{t}</p>" for t in LONG[:4])
    html = (f"<html><body><article><header><h1>Kepler and the dwarf</h1></header><div class='entry-content'>{body}"
            "<h2>Related posts</h2><ul><li><a href='/x'>Planetary orbits</a></li></ul>"
            "<p>[1] Footnote that belongs to the article.</p></div></article></body></html>")
    got = sources._select_article_container(BeautifulSoup(html, "lxml"))
    text = got.get_text(" ", strip=True)
    assert LONG[0] in text and "[1] Footnote" in text
    assert "Related posts" not in text and "Planetary orbits" not in text
