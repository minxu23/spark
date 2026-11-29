"""网站的列表页（core/sources.LIST_PAGE_RULES，如 Anthropic 研究的团队页）：不当文章；列表页链到的文章
列进订阅、带上分类；分类记进处理记录，标签页接在标签后面（core/tags.with_categories）。"""

import json
import os
import urllib.error
from unittest import mock

import pytest

from apps.summit2md import pipeline, tracking
from core import sources, tags

BASE = "https://www.anthropic.com"


def _sitemap(n_articles: int, extra: str = "") -> bytes:
    """n_articles 篇文章（a0 最新）+ 两个团队页（lastmod 最新，以前会挤占名额）"""
    rows = [f"<url><loc>{BASE}/research/team/alignment</loc><lastmod>2026-11-28T00:00:00Z</lastmod></url>",
            f"<url><loc>{BASE}/research/team/frontier-red-team</loc><lastmod>2026-11-28T00:00:00Z</lastmod></url>"]
    rows += [f"<url><loc>{BASE}/research/a{i}</loc><lastmod>2026-10-{28 - i:02d}T00:00:00Z</lastmod></url>"
             for i in range(n_articles)]
    return ('<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + "".join(rows) + extra + "</urlset>").encode()


def _page(*hrefs: str) -> bytes:
    return ("<html><body><nav>" + "".join(f'<a href="{h}">x</a>' for h in hrefs) + "</nav></body></html>").encode()


def _fake_get(pages: dict, seen: list):
    def get(url, timeout=20, **kw):
        seen.append(url)
        if url.endswith("/robots.txt"):
            return f"Sitemap: {BASE}/sitemap.xml\n".encode()
        if url in pages:
            got = pages[url]
            if isinstance(got, Exception):
                raise got
            return got
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
    return get


def test_list_page_label():
    assert sources.list_page_label(f"{BASE}/research/team/frontier-red-team") == "Frontier Red Team"
    assert sources.list_page_label("https://anthropic.com/research/team/economics/") == "Economics"
    assert sources.list_page_label(f"{BASE}/research/team/a/b") == ""
    assert sources.list_page_label(f"{BASE}/research/bloom") == ""
    assert sources.list_page_label("https://example.com/research/team/alignment") == ""


def test_list_pages_are_not_entries_and_linked_articles_beyond_cap_are_listed():
    pages = {
        f"{BASE}/sitemap.xml": _sitemap(25),
        # 团队页：相对链接、带 query 的、大小写不同的、sitemap 里没有的、别的团队页、前缀外的、别的网站的
        f"{BASE}/research/team/alignment": _page(
            "/research/a24", "/research/a1?x=1#y", "/research/A22", "/research/not-in-sitemap",
            "/research/team/frontier-red-team", "/news/x", "https://example.com/research/a3", "/research/"),
        f"{BASE}/research/team/frontier-red-team": _page(f"{BASE}/research/a24", "/research/team/alignment"),
    }
    seen: list = []
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get(pages, seen)):
        got = sources.fetch_sitemap_playlist(f"{BASE}/research", fetch_bodies=False)
    urls = [e["url"] for e in got["entries"]]
    assert not any("/research/team/" in u for u in urls)
    assert len(urls) == len(set(urls))
    # 最新 20 篇 + 名额外的 a22、a24（sitemap 原样写法）+ sitemap 里没有的那篇
    assert urls[:20] == [f"{BASE}/research/a{i}" for i in range(20)]
    assert urls[20:] == [f"{BASE}/research/a22", f"{BASE}/research/a24", f"{BASE}/research/not-in-sitemap"]
    by = {e["url"]: e for e in got["entries"]}
    assert by[f"{BASE}/research/a24"]["categories"] == ["Alignment", "Frontier Red Team"]
    assert by[f"{BASE}/research/a24"]["id"] == sources._stable_id(f"{BASE}/research/a24")
    assert by[f"{BASE}/research/a24"]["publish_date"] == "20261004"
    assert by[f"{BASE}/research/a1"]["categories"] == ["Alignment"]
    assert "categories" not in by[f"{BASE}/research/a0"]
    assert "publish_date" not in by[f"{BASE}/research/not-in-sitemap"]
    assert [e["index"] for e in got["entries"]] == list(range(1, len(urls) + 1))


def test_failed_list_page_does_not_fail_listing():
    pages = {
        f"{BASE}/sitemap.xml": _sitemap(3),
        f"{BASE}/research/team/alignment": urllib.error.URLError("timed out"),
        f"{BASE}/research/team/frontier-red-team": _page("/research/a2"),
    }
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get(pages, [])):
        got = sources.fetch_sitemap_playlist(f"{BASE}/research", fetch_bodies=False)
    assert [e["url"] for e in got["entries"]] == [f"{BASE}/research/a{i}" for i in range(3)]
    assert got["entries"][2]["categories"] == ["Frontier Red Team"]


def test_fetch_bodies_does_not_expand():
    body = "<html><body><article><h1>T</h1><p>" + "正文内容。" * 40 + "</p></article></body></html>"
    pages = {f"{BASE}/sitemap.xml": _sitemap(2)}
    pages.update({f"{BASE}/research/a{i}": body.encode() for i in range(2)})
    seen: list = []
    with mock.patch.object(sources, "_http_get", side_effect=_fake_get(pages, seen)):
        got = sources.fetch_sitemap_playlist(f"{BASE}/research", fetch_bodies=True)
    assert [e["url"] for e in got["entries"]] == [f"{BASE}/research/a0", f"{BASE}/research/a1"]
    assert not any("/team/" in u for u in seen)


def _article(team_href: str = "/research/team/alignment") -> bytes:
    # 团队链接在正文容器外面
    return (f'<html><body><header><a href="{team_href}">Alignment</a></header>'
            f"<article><h1>Bloom</h1><p>{'正文内容。' * 40}</p></article></body></html>").encode()


def test_article_page_gives_categories():
    with mock.patch.object(sources, "_http_get", return_value=_article()):
        assert sources.fetch_generic_article_entry(f"{BASE}/research/bloom")["categories"] == ["Alignment"]
        # 没登记列表页的网站：不找
        assert "categories" not in sources.fetch_generic_article_entry("https://example.com/research/bloom")


def test_source_text_merges_categories_and_caches_them(tmp_path):
    entry = {"id": "b", "url": f"{BASE}/research/bloom", "source_type": "article", "categories": ["Economics"]}
    page = _article().replace(b"</header>", b'<a href="/research/team/economics">E</a></header>')
    with mock.patch.object(sources, "_http_get", return_value=page):
        assert sources.fetch_source_text(entry, str(tmp_path))
    assert entry["categories"] == ["Economics", "Alignment"]
    again = {"id": "b", "url": entry["url"], "source_type": "article", "categories": ["Interpretability"]}
    with mock.patch.object(sources, "_http_get", side_effect=AssertionError("走缓存，不该再请求")):
        assert sources.fetch_source_text(again, str(tmp_path))
    assert again["categories"] == ["Interpretability", "Economics", "Alignment"]


def _vault_sub(tmp_path):
    folder = tmp_path / "vault" / "Spark" / "信息跟进" / "Anthropic Research"
    folder.mkdir(parents=True)
    return {"id": "s", "name": "Anthropic Research", "folder": str(folder), "kind": "track",
            "url": f"{BASE}/research", "source_type": "article", "ignored_ids": []}


def test_categories_reach_manifest_and_tags_but_stay_untagged(tmp_path):
    sub = _vault_sub(tmp_path)
    entry = {"id": "b", "title": "Bloom", "url": f"{BASE}/research/bloom", "source_type": "article",
             "publish_date": "20261101", "categories": ["Frontier Red Team"]}
    llm = {"backend": "api", "api_key": "k", "model": "m", "api_base": ""}
    with mock.patch.object(sources, "_http_get", return_value=_article()), \
         mock.patch.object(pipeline, "_cached_summarize", return_value="TLDR: 一句话\n- 要点"):
        res = tracking.process_item(sub, entry, llm=llm, summary_length="medium", max_chars=0)
    assert res["ok"]
    row = pipeline._load_manifest(sub["folder"])["entries"]["b"]
    assert row["entry"]["categories"] == ["Frontier Red Team", "Alignment"]

    root = str(tmp_path / "vault")
    index = tags._empty()
    index["docs"] = {}
    index["aliases"] = {"Alignment": "对齐"}
    items = [it for it in tags._collect(root, index) if it["type"] == "track"]
    assert len(items) == 1
    assert items[0]["tags"] == ["Frontier Red Team", "对齐"]
    assert items[0]["_tagged"] is False                      # 只有分类：还算没补过标签，模型照样去补
    assert tags._untagged(items) == items
    # 模型补过以后：补的在前，分类在后，重复的只留一个
    index["docs"] = {f"信息跟进/Anthropic Research/{row['relative_path']}": ["对齐", "评测"]}
    got = [it for it in tags._collect(root, index) if it["type"] == "track"][0]
    assert got["tags"] == ["对齐", "评测", "Frontier Red Team"] and got["_tagged"] is True
    assert tags.all_items(root, index)[0]["tags"] == got["tags"]


def _processed_manifest(folder, rows):
    with open(os.path.join(folder, ".manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"entries": rows}, f)


def _row(eid, ok=True, **entry):
    return {"rank": 1, "ok": ok, "relative_path": f"{eid}.md",
            "entry": {"id": eid, "title": eid, "url": f"{BASE}/research/{eid}", "source_type": "article", **entry}}


def test_check_backfills_categories_into_processed_rows(tmp_path):
    sub = _vault_sub(tmp_path)
    _processed_manifest(sub["folder"], {
        "a": _row("a"), "b": _row("b", categories=["Economics"]), "c": _row("c", ok=False), "d": _row("d")})
    listed = [{"id": k, "url": f"{BASE}/research/{k}", "categories": ["Alignment"]} for k in "abc"] + [{"id": "d"}]
    with mock.patch.object(tracking, "list_entries", return_value={"entries": listed}), \
         mock.patch.object(tracking.store, "touch_checked"):
        busy = tracking.check(sub, fresh=True, folder_busy=lambda folder: "job")
        rows = pipeline._load_manifest(sub["folder"])["entries"]
        assert busy["error"] is None and "categories" not in rows["a"]["entry"]   # 正有任务在跑：不写
        res = tracking.check(sub, fresh=True, folder_busy=lambda folder: None)
    assert res["error"] is None
    rows = pipeline._load_manifest(sub["folder"])["entries"]
    assert rows["a"]["entry"]["categories"] == ["Alignment"]
    assert rows["b"]["entry"]["categories"] == ["Economics"]     # 已经有的不动
    assert "categories" not in rows["c"]["entry"]                  # 没处理成功的不补
    assert "categories" not in rows["d"]["entry"]                  # 列表里没带分类的不补


@pytest.mark.parametrize("raw", [None, "Alignment", [1, None], ["", " "]])
def test_bad_categories_are_ignored(raw):
    assert tags.with_categories(["x"], {"categories": raw}, {}) == ["x"]


def test_broken_link_on_a_page_is_skipped():
    """页面上一个写坏的链接（urlparse 会抛 ValueError）：跳过它，别的链接照认，不让检查或处理失败。"""
    from bs4 import BeautifulSoup
    html = ('<a href="http://[bad/x">坏</a><a href="/research/team/alignment">A</a>'
            '<a href="/research/one">一</a>')
    soup = BeautifulSoup(html, "lxml")
    assert sources.page_categories(f"{BASE}/research/one", soup) == ["Alignment"]
    with mock.patch.object(sources, "_http_get", return_value=html.encode()):
        got = sources._list_page_articles([f"{BASE}/research/team/alignment"], [(f"{BASE}/research/one", None)], "/research/")
    assert got == {f"{BASE}/research/one": ["Alignment"]}


def test_site_categories_stay_out_of_the_model_vocabulary():
    items = [{"tags": ["Agent", "Alignment"], "_cats": ["Alignment"]}, {"tags": ["Alignment"], "_cats": ["Alignment"]},
             {"tags": ["Alignment", "芯片"]}]
    index = {"kinds": {}}
    assert tags._vocab(items, index) == ["Agent", "Alignment", "芯片"]   # 只有第三条的 Alignment 是自己的标签
    assert [c["count"] for c in tags.cloud(1, items=[items[0], items[1]], index=index) if c["tag"] == "Alignment"] == [2]
