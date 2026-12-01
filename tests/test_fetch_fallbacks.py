"""文章页抓不到正文时的几种补救：被网站拦截重试一次、封面页跟「Read the paper」、跟 meta refresh 跳转。"""

import os
import tempfile
import urllib.error
from unittest import mock

import pytest

from apps.summit2md import pipeline, tracking
from core import sources

BODY = "<html><head><title>正文页</title></head><body><article>" + "<p>这是一段足够长的正文内容，讲模型怎样工作。</p>" * 8 + "</article></body></html>"


def _blocked(url, code=403):
    return urllib.error.HTTPError(url, code, "Forbidden", {}, None)


def _fake_get(pages: dict, seen: list):
    """pages：链接 → 字节，或者一串依次给出的结果（异常就抛）。"""
    def get(url, timeout=20, **kw):
        seen.append(url)
        got = pages[url]
        if isinstance(got, list):
            got = got.pop(0)
        if isinstance(got, Exception):
            raise got
        return got.encode() if isinstance(got, str) else got
    return get


@pytest.fixture(autouse=True)
def _no_wait():
    with mock.patch.object(sources, "BLOCKED_RETRY_DELAY", 0):
        yield


# ---- 被拦截

def test_403_重试一次_第二次拿到正文():
    url = "https://www.fastcompany.com/a"
    seen = []
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: [_blocked(url), BODY]}, seen)):
        paragraphs = sources._fetch_generic_article_paragraphs(url)
    assert paragraphs and "正文内容" in paragraphs[0][1]
    assert seen == [url, url]


def test_两次都被拦截_抛FetchBlocked_只重试一次():
    url = "https://www.fastcompany.com/a"
    seen = []
    with mock.patch.object(sources, "_http_get",
                           side_effect=_fake_get({url: [_blocked(url), _blocked(url, 429), BODY]}, seen)):
        with pytest.raises(sources.FetchBlocked, match=r"网站拦截了自动抓取（HTTP 429）"):
            sources.fetch_generic_article_entry(url)
    assert seen == [url, url]


def test_200的人机验证页也算被拦截():
    url = "https://pub.towardsai.net/a"
    challenge = "<html><head><title>Just a moment...</title></head><body><p>Enable JavaScript and cookies to continue</p></body></html>"
    seen = []
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: [challenge, BODY]}, seen)):
        entry = sources.fetch_generic_article_entry(url)
    assert "正文内容" in entry["article_content_html"]
    assert len(seen) == 2


def test_带跳转的中转页不算验证页_跟着跳转取正文():
    hop = '<html><head><meta http-equiv="refresh" content="0;url=/real"></head><body>Just a moment, redirecting…</body></html>'
    seen = []
    with mock.patch.object(sources, "_http_get", _fake_get({"https://e.com/a": hop, "https://e.com/real": BODY}, seen)):
        entry = sources.fetch_generic_article_entry("https://e.com/a")
    assert seen == ["https://e.com/a", "https://e.com/real"], "不重试、不报被拦截，直接跟跳转"
    assert entry["body_url"] == "https://e.com/real" and "讲模型怎样工作" in entry["article_content_html"]


@pytest.mark.parametrize("refresh", ['<meta http-equiv="refresh" content="390">',
                                     '<meta http-equiv="refresh" content="5;url=/a">'])
def test_验证页的刷新没有地址或只刷新自己_仍算被拦截(refresh):
    page = f"<html><head>{refresh}</head><body>Just a moment...</body></html>"
    seen = []
    with mock.patch.object(sources, "_http_get", _fake_get({"https://e.com/a": [page, page]}, seen)):
        with pytest.raises(sources.FetchBlocked):
            sources.fetch_generic_article_entry("https://e.com/a")
    assert len(seen) == 2


def test_信息文章被拦截时原因带到上层_不当成没有正文(tmp_path):
    """source_type 是 article 的条目：fetch_source_text 把 FetchBlocked 往上抛，不吞成 None。"""
    entry = {"id": "x1", "url": "https://e.com/a", "source_type": "article", "title": "t"}
    with mock.patch.object(sources, "_http_get", side_effect=lambda url, **kw: (_ for _ in ()).throw(_blocked(url))):
        with pytest.raises(sources.FetchBlocked):
            sources.fetch_source_text(entry, str(tmp_path))


def test_有正文的长页面提到captcha不算验证页():
    url = "https://example.com/a"
    page = BODY.replace("</article>", "<p>我们讨论 captcha 的历史。</p></article>")
    seen = []
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: page}, seen)):
        entry = sources.fetch_generic_article_entry(url)
    assert "captcha" in entry["article_content_html"] and seen == [url]


def test_别的HTTP错误不重试():
    url = "https://example.com/a"
    seen = []
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: [_blocked(url, 500)]}, seen)):
        assert sources._fetch_generic_article_paragraphs(url) is None
    assert seen == [url]


def test_文章页不存在_抛PageGone_不重试():
    url = "https://example.com/a"
    seen = []
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: [_blocked(url, 404)]}, seen)):
        with pytest.raises(sources.PageGone, match=r"原文链接打不开（HTTP 404）"):
            sources._fetch_generic_article_paragraphs(url)
    assert seen == [url]


def _track_sub(root):
    return {"name": "Fast Company", "folder": os.path.join(root, "信息跟进", "FC")}


def test_被拦截的原因写进处理记录_记录仍是失败可以重试():
    url = "https://www.fastcompany.com/a"
    with tempfile.TemporaryDirectory() as root:
        sub = _track_sub(root)
        entry = {"id": "e1", "title": "一篇", "url": url, "source_type": "rss", "rss_content_html": "<p>短</p>"}
        with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: [_blocked(url), _blocked(url)]}, [])), \
             mock.patch.object(pipeline, "_cached_summarize", side_effect=AssertionError("不该调模型")):
            got = tracking.process_item(sub, entry, llm={}, summary_length="medium", max_chars=1000)
        assert got["ok"] is False
        assert got["error"] == "网站拦截了自动抓取（HTTP 403），过一会儿可以再试"
        row = pipeline._load_manifest(sub["folder"])["entries"]["e1"]
        assert row["ok"] is False and "网站拦截" in row["error"]
        assert row["blocked_count"] == 1 and not row.get("no_content")
        assert _new(sub, [entry]) == [{"id": "e1"}]


def _new(sub, entries):
    """这几条里还会列进新内容的。"""
    return [{"id": e["id"]} for e in tracking.find_new(dict(sub, kind="track"), entries)]


def _process_blocked(sub, entry):
    url = entry["url"]
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: [_blocked(url), _blocked(url)]}, [])), \
         mock.patch.object(pipeline, "_cached_summarize", side_effect=AssertionError("不该调模型")):
        return tracking.process_item(sub, entry, llm={}, summary_length="medium", max_chars=1000)


def test_第二次还被拦截_不再列进新内容():
    with tempfile.TemporaryDirectory() as root:
        sub = _track_sub(root)
        entry = {"id": "e1", "title": "一篇", "url": "https://www.fastcompany.com/a", "source_type": "rss",
                 "rss_content_html": "<p>短</p>"}
        _process_blocked(sub, dict(entry))
        got = _process_blocked(sub, dict(entry))
        assert got["error"] == "网站连续 2 次拦截了自动抓取，不再列进新内容"
        row = pipeline._load_manifest(sub["folder"])["entries"]["e1"]
        assert row["ok"] is False and row["no_content"] is True and row["blocked_count"] == 2
        assert _new(sub, [entry]) == []


def test_以前记下的拦截失败算一次():
    """加「不再列出」之前记的失败没有次数，按报错的说法认。"""
    with tempfile.TemporaryDirectory() as root:
        sub = _track_sub(root)
        entry = {"id": "e1", "title": "一篇", "url": "https://www.fastcompany.com/a", "source_type": "rss",
                 "rss_content_html": "<p>短</p>"}
        _process_blocked(sub, dict(entry))
        manifest = pipeline._load_manifest(sub["folder"])
        del manifest["entries"]["e1"]["blocked_count"]
        pipeline._save_manifest(sub["folder"], manifest)
        assert _process_blocked(sub, dict(entry))["error"].startswith("网站连续 2 次")


def test_被拦截后抓成了_次数清掉():
    url = "https://www.fastcompany.com/a"
    with tempfile.TemporaryDirectory() as root:
        sub = _track_sub(root)
        entry = {"id": "e1", "title": "一篇", "url": url, "source_type": "rss", "rss_content_html": "<p>短</p>"}
        _process_blocked(sub, dict(entry))
        with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: BODY}, [])), \
             mock.patch.object(pipeline, "_cached_summarize", return_value="TLDR: 小结\n- 要点"):
            got = tracking.process_item(sub, dict(entry), llm={"backend": "x", "api_key": "", "model": "m", "api_base": ""},
                                        summary_length="medium", max_chars=1000)
        assert got["ok"] is True
        row = pipeline._load_manifest(sub["folder"])["entries"]["e1"]
        assert "blocked_count" not in row and "no_content" not in row


@pytest.mark.parametrize("url", [
    "https://pub.towardsai.net/some-post-ede1b29e7f3d?source=rss----98111c9905da---4",
    "https://medium.com/@someone/some-post-ede1b29e7f3d",
    "https://someone.medium.com/some-post-ede1b29e7f3d",
])
def test_Medium只有一句简介_被拦截也要连续两次才不再列出(url):
    """2026-12-01 改的期望值：页面没取到，不算确认是会员墙；同别的网站一样，连续 2 次被拦截才不再列出。"""
    with tempfile.TemporaryDirectory() as root:
        sub = _track_sub(root)
        entry = {"id": "e1", "title": "一篇", "url": url, "source_type": "rss",
                 "rss_content_html": "<p>一句简介。</p>"}
        got = _process_blocked(sub, dict(entry))
        assert got["error"].startswith(tracking.BLOCKED_ERROR_PREFIX)
        row = pipeline._load_manifest(sub["folder"])["entries"]["e1"]
        assert "no_content" not in row and row["blocked_count"] == 1 and _new(sub, [entry]) == [{"id": "e1"}]
        got = _process_blocked(sub, dict(entry))
        assert got["error"] == "网站连续 2 次拦截了自动抓取，不再列进新内容"
        row = pipeline._load_manifest(sub["folder"])["entries"]["e1"]
        assert row["no_content"] is True and _new(sub, [entry]) == []


def test_Medium免费文章_源里带全文_不去抓网页():
    url = "https://pub.towardsai.net/free-post-e4b8cfc6cea8?source=rss----98111c9905da---4"
    with tempfile.TemporaryDirectory() as root:
        sub = _track_sub(root)
        entry = {"id": "e1", "title": "一篇", "url": url, "source_type": "rss",
                 "rss_content_html": "<p>这是一段足够长的正文内容，讲模型怎样工作。</p>" * 8}
        with mock.patch.object(sources, "_http_get", side_effect=AssertionError("不该抓网页")), \
             mock.patch.object(pipeline, "_cached_summarize", return_value="TLDR: 小结\n- 要点"):
            got = tracking.process_item(sub, entry, llm={"backend": "x", "api_key": "", "model": "m", "api_base": ""},
                                        summary_length="medium", max_chars=1000)
        assert got["ok"] is True


def test_普通的没有正文还是原来的说法():
    url = "https://example.com/a"
    with tempfile.TemporaryDirectory() as root:
        sub = _track_sub(root)
        entry = {"id": "e1", "title": "一篇", "url": url, "source_type": "article"}
        thin = "<html><body><article><p>只有一句。</p></article></body></html>"
        with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: thin}, [])):
            got = tracking.process_item(sub, entry, llm={}, summary_length="medium", max_chars=1000)
        assert got["ok"] is False
        assert got["error"] == "没有抓到正文（可能是付费墙、需要登录，或者只有简介）"


# ---- 封面页跟「Read the paper」

COVER = ("<html><head><title>封面</title><meta property='article:published_time' content='2021-12-22'></head>"
         "<body><h1>A Mathematical Framework</h1><p>Interpretability</p><p>Dec 22, 2021</p>"
         "<a href='{href}'>Read the paper</a>{extra}</body></html>")


def test_封面页跟唯一的论文链接取正文_标题链接不变():
    url = "https://www.anthropic.com/research/framework"
    paper = "https://transformer-circuits.pub/2021/framework/index.html"
    seen = []
    pages = {url: COVER.format(href=paper, extra=""), paper: BODY}
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get(pages, seen)):
        entry = sources.fetch_generic_article_entry(url)
    assert entry["url"] == url and entry["title"] == "A Mathematical Framework"
    assert entry["publish_date"] == "20211222"
    assert entry["body_url"] == paper and "正文内容" in entry["article_content_html"]
    assert seen == [url, paper]


def test_论文链接按钮文字大小写和箭头不影响_相对链接补全():
    url = "https://www.anthropic.com/research/framework"
    pages = {url: COVER.format(href="/papers/x.html", extra="").replace("Read the paper", "READ THE FULL PAPER →"),
             "https://www.anthropic.com/papers/x.html": BODY}
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get(pages, [])):
        paragraphs = sources._fetch_generic_article_paragraphs(url)
    assert paragraphs and "正文内容" in paragraphs[0][1]


def test_论文链接是PDF走PDF那条路():
    url = "https://www.anthropic.com/research/framework"
    pdf = "https://example.com/paper.pdf"
    pages = {url: COVER.format(href=pdf, extra=""), pdf: b"%PDF-1.4 fake"}
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get(pages, [])), \
         mock.patch.object(sources, "_extract_pdf_text", return_value="PDF 里的正文。" * 30):
        entry = sources.fetch_generic_article_entry(url)
    assert entry["article_text"].startswith("PDF 里的正文") and entry["body_url"] == pdf
    assert entry["title"] == "A Mathematical Framework"


def test_两个不同的论文链接不猜():
    url = "https://www.anthropic.com/research/framework"
    pages = {url: COVER.format(href="https://a.example/p", extra="<a href='https://b.example/p'>Read paper</a>")}
    seen = []
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get(pages, seen)):
        with pytest.raises(RuntimeError, match="没能在页面里抠出足够的正文内容"):
            sources.fetch_generic_article_entry(url)
    assert seen == [url]


def test_论文链接不是http就不跟():
    url = "https://www.anthropic.com/research/framework"
    pages = {url: COVER.format(href="javascript:void(0)", extra="")}
    seen = []
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get(pages, seen)):
        assert sources._fetch_generic_article_paragraphs(url) is None
    assert seen == [url]


def test_有正文的页面不跟论文链接():
    url = "https://example.com/a"
    page = BODY.replace("</article>", "<a href='https://x.example/p'>Read the paper</a></article>")
    seen = []
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: page}, seen)):
        entry = sources.fetch_generic_article_entry(url)
    assert "body_url" not in entry and seen == [url]


def test_信息跟进的笔记写明正文取自哪一页():
    url = "https://www.anthropic.com/research/framework"
    paper = "https://transformer-circuits.pub/2021/framework/index.html"
    pages = {url: COVER.format(href=paper, extra=""), paper: BODY}
    with tempfile.TemporaryDirectory() as root:
        sub = _track_sub(root)
        entry = {"id": "e1", "title": "framework", "url": url, "source_type": "article"}
        with mock.patch.object(sources, "_http_get", side_effect=_fake_get(pages, [])), \
             mock.patch.object(pipeline, "_cached_summarize", return_value="TLDR: 讲电路\n- 要点"):
            got = tracking.process_item(sub, entry, llm={"backend": "api", "api_key": "k", "model": "m", "api_base": ""},
                                        summary_length="medium", max_chars=100000)
        assert got["ok"] is True
        with open(os.path.join(sub["folder"], got["relative_path"]), encoding="utf-8") as f:
            text = f.read()
        # 剪藏写法：原文链接在文件头和文末，「- 正文取自：」跟在时间行后面
        assert f'url: "{url}"' in text and f"\n- 正文取自：{paper}\n" in text and text.endswith(f"[阅读原文]({url})\n")
        row = pipeline._load_manifest(sub["folder"])["entries"]["e1"]
        assert row["entry"]["body_url"] == paper and row["entry"]["url"] == url


# ---- meta refresh

def _refresh(target):
    return f"<html><head><meta http-equiv='Refresh' content='0;url={target}'></head><body></body></html>"


def test_跟meta_refresh_相对链接按跳转后的链接补全():
    start = "https://deepmind.google/blog/x-2-0/"
    final = "https://antigravity.google/blog/x-2-0"
    target = "https://antigravity.google/blog/x-2"
    seen = []

    def get(url, timeout=20, **kw):
        seen.append(url)
        if url == start:
            sources._last_final_url.set(final)   # 模拟 HTTP 跳转到别的站
            return _refresh("/blog/x-2").encode()
        return {target: BODY}[url].encode()

    with mock.patch.object(sources, "_http_get", side_effect=get):
        paragraphs = sources._fetch_generic_article_paragraphs(start)
    assert paragraphs and "正文内容" in paragraphs[0][1]
    assert seen == [start, target]


def test_meta_refresh_条目保留原链接_记下正文页():
    start = "https://example.com/old"
    target = "https://example.com/new"
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get({start: _refresh(target), target: BODY}, [])):
        entry = sources.fetch_generic_article_entry(start)
    assert entry["url"] == start and entry["id"] == sources._stable_id(start)
    assert entry["body_url"] == target and entry["title"] == "正文页"


def test_meta_refresh_最多跳两次():
    a, b, c, d = (f"https://example.com/{x}" for x in "abcd")
    pages = {a: _refresh(b), b: _refresh(c), c: _refresh(d), d: BODY}
    seen = []
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get(pages, seen)):
        assert sources._fetch_generic_article_paragraphs(a) is None
    assert seen == [a, b, c]


def test_meta_refresh_转圈不重复请求():
    a, b = "https://example.com/a", "https://example.com/b"
    seen = []
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get({a: _refresh(b), b: _refresh(a)}, seen)):
        assert sources._fetch_generic_article_paragraphs(a) is None
    assert seen == [a, b]


def test_meta_refresh_不是http就不跟():
    a = "https://example.com/a"
    seen = []
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get({a: _refresh("file:///etc/passwd")}, seen)):
        with pytest.raises(RuntimeError, match="没能在页面里抠出足够的正文内容"):
            sources.fetch_generic_article_entry(a)
    assert seen == [a]


def test_utm_source带rss不算Medium_不是订阅源的条目也不算():
    teaser = "<p>一句简介。</p>"
    assert not tracking._medium_teaser_only({"source_type": "rss", "rss_content_html": teaser,
                                             "url": "https://example.com/a?utm_source=rss-feed"})
    assert not tracking._medium_teaser_only({"source_type": "rss", "rss_content_html": teaser,
                                             "url": "https://example.com/a?source=newsletter"})
    assert not tracking._medium_teaser_only({"source_type": "article", "rss_content_html": teaser,
                                             "url": "https://medium.com/@someone/a"})


def test_以前存成过笔记的再被拦截_报原样的拦截原因_记录不动():
    # 用 Medium 的链接加只有简介的订阅源：不先看「以前成功过」的话，这里会报成会员文章
    url = "https://pub.towardsai.net/a-ede1b29e7f3d?source=rss----98111c9905da---4"
    with tempfile.TemporaryDirectory() as root:
        sub = _track_sub(root)
        entry = {"id": "e1", "title": "一篇", "url": url, "source_type": "rss", "rss_content_html": "<p>短</p>"}
        with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: BODY}, [])), \
             mock.patch.object(pipeline, "_cached_summarize", return_value="TLDR: 小结\n- 要点"):
            tracking.process_item(sub, dict(entry), llm={"backend": "x", "api_key": "", "model": "m", "api_base": ""},
                                  summary_length="medium", max_chars=1000)
        why = "网站拦截了自动抓取（HTTP 403），过一会儿可以再试"
        for _ in range(3):   # 正文有缓存时不会再去抓；这里直接让抓取报被拦截
            with mock.patch.object(tracking, "_fetch_article", side_effect=sources.FetchBlocked(why)):
                got = tracking.process_item(sub, dict(entry), llm={}, summary_length="medium", max_chars=1000)
            assert got["error"] == "网站拦截了自动抓取（HTTP 403），过一会儿可以再试"
        row = pipeline._load_manifest(sub["folder"])["entries"]["e1"]
        assert row["ok"] is True and "no_content" not in row and "blocked_count" not in row


# ---- 订阅源里列着、文章页不存在

def _process_gone(sub, entry, code=404):
    url = entry["url"]
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: [_blocked(url, code)]}, [])), \
         mock.patch.object(pipeline, "_cached_summarize", side_effect=AssertionError("不该调模型")):
        return tracking.process_item(sub, entry, llm={}, summary_length="medium", max_chars=1000)


@pytest.mark.parametrize("code", [404, 410])
def test_文章页不存在_说清楚是打不开_第二次不再列出(code):
    with tempfile.TemporaryDirectory() as root:
        sub = _track_sub(root)
        entry = {"id": "e1", "title": "一篇", "url": "https://ericmigi.com/blog/a", "source_type": "rss",
                 "rss_content_html": "<p>一句简介。</p>"}
        got = _process_gone(sub, dict(entry), code)
        assert got["error"] == f"原文链接打不开（HTTP {code}），网站上没有这一页"
        assert _new(sub, [entry]) == [{"id": "e1"}]
        got = _process_gone(sub, dict(entry), code)
        assert got["error"] == f"原文链接连续 2 次打不开（HTTP {code}），不再列进新内容"
        assert _new(sub, [entry]) == []


def test_别的HTTP错误还是没有抓到正文_一直可以重试():
    with tempfile.TemporaryDirectory() as root:
        sub = _track_sub(root)
        entry = {"id": "e1", "title": "一篇", "url": "https://ericmigi.com/blog/a", "source_type": "rss",
                 "rss_content_html": "<p>一句简介。</p>"}
        for _ in range(3):
            got = _process_gone(sub, dict(entry), 500)
            assert got["error"] == "没有抓到正文（可能是付费墙、需要登录，或者只有简介）"
        assert _new(sub, [entry]) == [{"id": "e1"}]


# ---- 订阅源给的链接每次都变（带排位参数）：同一篇接上旧记录

def test_链接每次都变的文章_被拦截两次后不再列出_记录不越攒越多():
    def entry(pos):
        url = f"https://www.fastcompany.com/91649144/chips?position={pos}"
        return {"id": f"id-{pos}", "title": "Why are chips special", "url": url, "source_type": "rss",
                "publish_date": "20261128", "rss_content_html": "<p>短</p>"}

    def run(pos):
        e = entry(pos)
        with mock.patch.object(tracking, "list_entries", return_value={"entries": [e]}), \
             mock.patch.object(sources, "_http_get",
                               side_effect=_fake_get({e["url"]: [_blocked(e["url"]), _blocked(e["url"])]}, [])):
            return tracking.run_batch([(sub, [e["id"]])], output_dir=root, llm={}, summary_length="medium",
                                      max_chars=1000, make_brief=False)

    with tempfile.TemporaryDirectory() as root:
        sub = dict(_track_sub(root), kind="track", url="https://www.fastcompany.com/rss")
        assert "网站拦截了自动抓取" in run(1)["failed"][0]["error"]
        assert [e["id"] for e in tracking.find_new(sub, [entry(2)])] == ["id-2"]
        assert tracking.find_new(sub, [entry(2)])[0]["last_error"].startswith("网站拦截了自动抓取")
        assert run(2)["failed"][0]["error"] == "网站连续 2 次拦截了自动抓取，不再列进新内容"
        rows = pipeline._load_manifest(sub["folder"])["entries"]
        assert list(rows) == ["id-2"] and rows["id-2"]["entry"]["url"].endswith("position=2")
        assert tracking.find_new(sub, [entry(3)]) == []


def test_勾选之后这一篇换了id_按新id处理_不报已不在列表里():
    def entry(pos):
        url = f"https://www.fastcompany.com/91649144/chips?position={pos}"
        return {"id": f"id-{pos}", "title": "Why are chips special", "url": url, "source_type": "rss",
                "publish_date": "20261128", "rss_content_html": "<p>短</p>"}

    def run(listed, picked):
        e = entry(listed)
        with mock.patch.object(tracking, "list_entries", return_value={"entries": [e]}), \
             mock.patch.object(sources, "_http_get",
                               side_effect=_fake_get({e["url"]: [_blocked(e["url"]), _blocked(e["url"])]}, [])):
            return tracking.run_batch([(sub, [picked])], output_dir=root, llm={}, summary_length="medium",
                                      max_chars=1000, make_brief=False)

    with tempfile.TemporaryDirectory() as root:
        sub = dict(_track_sub(root), kind="track", url="https://www.fastcompany.com/rss")
        run(2, "id-2")
        got = run(3, "id-2")   # 勾的是 id-2，源里已经变成 id-3
        assert got["failed"][0]["error"] == "网站连续 2 次拦截了自动抓取，不再列进新内容"
        assert list(pipeline._load_manifest(sub["folder"])["entries"]) == ["id-3"]


def test_挪旧记录时写文件出错_不让整批停下():
    e = {"id": "id-2", "title": "Why are chips special", "url": "https://www.fastcompany.com/a?position=2",
         "source_type": "rss", "publish_date": "20261128", "rss_content_html": "<p>短</p>"}
    with tempfile.TemporaryDirectory() as root:
        sub = dict(_track_sub(root), kind="track", url="https://www.fastcompany.com/rss")
        with mock.patch.object(pipeline, "match_moved_entries", side_effect=OSError("磁盘满了")):
            assert tracking._adopt_moved(sub["folder"], [e]) == {}


def test_Medium文章的页面404_按打不开算_不记成会员文章():
    with tempfile.TemporaryDirectory() as root:
        sub = _track_sub(root)
        entry = {"id": "e1", "title": "一篇", "source_type": "rss", "rss_content_html": "<p>一句简介。</p>",
                 "url": "https://pub.towardsai.net/a-ede1b29e7f3d?source=rss----98111c9905da---4"}
        got = _process_gone(sub, dict(entry))
        assert got["error"] == "原文链接打不开（HTTP 404），网站上没有这一页"
        assert _new(sub, [entry]) == [{"id": "e1"}]


# ---- 订阅源只给节选（WordPress 的「appeared first on」）：去文章页取全文

EXCERPT = ("<p>GPT took 22 minutes to solve a historical puzzle that had stumped a historian for years. "
           "Historians are now debating whether AI could reshape their field the way it has math.</p>"
           "<p>The article AI's 22-minute archive find appeared first on The Decoder.</p>")


LONG_PAGE = BODY.replace("<p>这是一段足够长的正文内容，讲模型怎样工作。</p>", "<p>这是一段足够长的正文内容，讲模型怎样工作。" + "再多写几句。" * 12 + "</p>")


def _rss_entry(url, html=EXCERPT):
    return {"id": "e1", "title": "一篇", "url": url, "source_type": "rss", "rss_content_html": html}


def test_节选源_去文章页取全文(tmp_path):
    url = "https://the-decoder.com/a/"
    seen = []
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: LONG_PAGE}, seen)):
        got = sources.fetch_source_text(_rss_entry(url), str(tmp_path))
    assert seen == [url] and len(got["paragraphs"]) == 8 and "讲模型怎样工作" in got["paragraphs"][0][1]


@pytest.mark.parametrize("page", [_blocked("u"), _blocked("u", 404), "<html><body><article><p>短。</p></article></body></html>"])
def test_节选源_文章页取不到就用节选_去掉末尾那句(tmp_path, page):
    url = "https://the-decoder.com/a/"
    pages = {url: [page, page] if isinstance(page, Exception) else page}
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get(pages, [])):
        got = sources.fetch_source_text(_rss_entry(url), str(tmp_path))
    assert [t for _, t in got["paragraphs"]] == [
        "GPT took 22 minutes to solve a historical puzzle that had stumped a historian for years. "
        "Historians are now debating whether AI could reshape their field the way it has math."]


def test_全文源不去抓文章页_长文结尾有省略号也不算节选(tmp_path):
    url = "https://example.com/a/"
    full = "<p>这是一段足够长的正文内容，讲模型怎样工作。</p>" * 8
    long_tail = "<p>" + "很长的一段。" * 600 + "</p><p>未完待续……</p>"
    for i, html in enumerate((full, long_tail)):
        with mock.patch.object(sources, "_http_get", side_effect=AssertionError("不该抓网页")):
            assert sources.fetch_source_text(dict(_rss_entry(url, html), id=f"f{i}"), str(tmp_path))


@pytest.mark.parametrize("tail", ["Some teaser text that is long enough to count as a body paragraph for the feed reader here, and more […]",
                                  "Read more", "Continue reading →"])
def test_别的节选结尾也认(tail):
    lead = "x" * 200
    assert sources._is_feed_excerpt([(0.0, lead), (0.0, tail)])
    assert not sources._is_feed_excerpt([(0.0, lead), (0.0, "An ordinary last paragraph that ends normally.")])


def test_以前缓存的节选不再用_重新取全文(tmp_path):
    url = "https://the-decoder.com/a/"
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: [_blocked(url), _blocked(url)]}, [])):
        first = sources.fetch_source_text(_rss_entry(url), str(tmp_path))
    assert len(first["paragraphs"]) == 1
    # 模拟旧版留下的缓存：带着末尾那句
    import json as _json
    cache = tmp_path / "e1.rss.json"
    _json.dump({"paragraphs": [[0.0, "GPT took 22 minutes."], [0.0, "The article X appeared first on The Decoder."]],
                "speakers": None, "speaker_mode": None, "lang": "en"}, open(cache, "w", encoding="utf-8"))
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get({url: LONG_PAGE}, [])):
        again = sources.fetch_source_text(_rss_entry(url), str(tmp_path))
    assert len(again["paragraphs"]) == 8


# ---- 文章页带来的杂项：开头重复的标题、末尾的订阅框

BOX = ["Already a subscriber? Sign in", "The Decoder newsletter", "The AI week in five minutes",
       "Every week, our editors pick the AI news that matters. No hype, no spam.", "Free and weekly. Unsubscribe any time."]


def _paras(*texts):
    return [(0.0, t) for t in texts]


def test_去掉开头重复的标题和末尾的订阅框():
    body = ["First paragraph of the article, long enough to be real.", "Second paragraph."]
    got = sources._trim_page_chrome(_paras("**AI's 22-minute find: a title!**", *body, *BOX), "AI’s 22-minute find — a title")
    assert [t for _, t in got] == body


def test_订阅框前面的小标题一起去掉_正文最后一句留着():
    body = ["First paragraph of the article.", "He argues that it will take time."]
    heads = ["THE DECODER+", "**AI News Without the Hype – Curated by Humans**"]
    assert sources._trim_page_chrome(_paras(*body, *heads, *BOX), "") == _paras(*body)
    paywall = ["THE DECODER+", "**Continue reading with THE DECODER+**", "Already a subscriber? Sign in Back to the homepage"]
    assert sources._trim_page_chrome(_paras(*body, *paywall), "") == _paras(*body)
    # 正文末尾是没有句号的小标题时也只往前收到订阅框的标题为止：有句号的正文不碰
    assert sources._trim_page_chrome(_paras("A sentence that ends properly.", *BOX), "") == _paras("A sentence that ends properly.")


def test_正文里提到newsletter的长段落不切_没有订阅字样的结尾不动():
    long_tail = "In this newsletter we look at why you should never unsubscribe from reality. " * 3
    body = ["First paragraph.", long_tail]
    assert sources._trim_page_chrome(_paras(*body), "别的标题") == _paras(*body)
    plain = ["First paragraph.", "A short closing line.", "Another short line."]
    assert sources._trim_page_chrome(_paras(*plain), "") == _paras(*plain)
    # 订阅字样后面跟着长段落：不是订阅框
    mixed = ["First.", "Subscribe to our newsletter", "x" * 300]
    assert sources._trim_page_chrome(_paras(*mixed), "") == _paras(*mixed)
    # 全篇只有订阅框那几句：不切成空的
    assert sources._trim_page_chrome(_paras(*BOX), "") == _paras(*BOX)
    # 只有一段、正好和标题一样：留着
    assert sources._trim_page_chrome(_paras("标题"), "标题") == _paras("标题")


def test_旧缓存读出来时也去掉(tmp_path):
    import json as _json
    paras = [[0.0, "**一篇**"], [0.0, "正文第一段，够长的一句话。" * 10]] + [[0.0, b] for b in BOX]
    _json.dump({"paragraphs": paras, "speakers": None, "speaker_mode": None, "lang": "en"},
               open(tmp_path / "e1.rss.json", "w", encoding="utf-8"))
    with mock.patch.object(sources, "_http_get", side_effect=AssertionError("不该抓网页")):
        got = sources.fetch_source_text(_rss_entry("https://the-decoder.com/a/"), str(tmp_path))
    assert len(got["paragraphs"]) == 1 and got["paragraphs"][0][1].startswith("正文第一段")


def test_订阅框前面的章节列表和要点列表不吃():
    chapters = ["(00:00) Intro", "(05:12) Why agents fail", "(18:40) What comes next", "(31:02) Closing"]
    sign = "Sign up for our newsletter: example.com/news"
    assert sources._trim_page_chrome(_paras("Show notes paragraph.", *chapters, sign), "") == _paras("Show notes paragraph.", *chapters)
    takeaways = ["Key takeaways", "Agents fail on long tasks", "Costs keep falling", "Evaluation lags behind"]
    assert sources._trim_page_chrome(_paras("Body.", *takeaways, *BOX), "") == _paras("Body.", *takeaways)
    # 加粗的小标题最多往前收两行
    bolds = ["**One**", "**Two**", "**Three**"]
    assert sources._trim_page_chrome(_paras("Body.", *bolds, *BOX), "") == _paras("Body.", "**One**")


def test_正文短句以newsletter结尾不当订阅框_标题全是标点不比():
    tail = ["A short line.", "This piece first ran in the Batch newsletter", "Thanks for reading"]
    assert sources._trim_page_chrome(_paras("Body paragraph.", *tail), "") == _paras("Body paragraph.", *tail)
    assert sources._trim_page_chrome(_paras("* * *", "Body."), "!!!") == _paras("* * *", "Body.")
