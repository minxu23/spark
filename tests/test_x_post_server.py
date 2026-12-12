"""X（推特）链接在电脑这边的抓取（core/x_post.py）：跟手机 Shared/XPost.swift 同一套规则。
Mac 的分享扩展和「处理链接」任务只把链接交给服务，服务自己要认得 X，不然通用抓取只会拿到一个要登录的空壳。"""
import json

import pytest

from core import clip_capture, x_post

V = "https://video.twimg.com/amplify_video/1/vid/avc1/"
POST = {"text": "看这个视频\n很长", "created_timestamp": 1790000000, "author": {"name": "某人"},
        "quote": {"text": "被引用的\n话"},
        "media": {"all": [{"type": "photo", "url": "https://pbs.twimg.com/media/p.jpg"},
                          {"type": "video", "thumbnail_url": "https://pbs.twimg.com/ext_tw_video_thumb/1/a.jpg"}],
                  "videos": [{"type": "video", "duration": 77.6, "url": V + "b.mp4",
                              "formats": [{"url": V + "a.mp4", "bitrate": 256000, "container": "mp4"},
                                          {"url": V + "b.mp4", "bitrate": 832000, "container": "mp4"}]}]}}
LONG = {"created_timestamp": 1790000000, "author": {"name": "DAN KOE"}, "text": "",
        "article": {"title": "长文标题", "cover_media": {"media_info": {"original_img_url": "https://pbs.twimg.com/media/cover.jpg"}},
                    "media_entities": [{"media_id": "9", "media_info": {"original_img_url": "https://pbs.twimg.com/media/in.jpg"}}],
                    "content": {"blocks": [{"type": "header-two", "text": "小标题"}, {"type": "unstyled", "text": "第一段"},
                                           {"type": "ordered-list-item", "text": "甲"}, {"type": "ordered-list-item", "text": "乙"},
                                           {"type": "unordered-list-item", "text": "点"}, {"type": "blockquote", "text": "引"},
                                           {"type": "atomic", "text": " ", "entityRanges": [{"key": 0}]}],
                                "entityMap": [{"key": "0", "value": {"data": {"mediaItems": [{"mediaId": "9"}]}}}]}}}


def test_认出X链接和推文编号():
    assert x_post.is_x("https://x.com/a/status/123") and x_post.is_x("https://mobile.twitter.com/a/status/1")
    assert not x_post.is_x("https://example.com/status/1") and not x_post.is_x("https://notx.com/a/status/1")
    assert x_post.status_id("https://x.com/i/status/1789?s=20") == "1789"
    assert x_post.status_id("https://x.com/a") == ""


def test_普通推文_文字引用图片视频():
    a = x_post.article(POST, "https://x.com/a/status/5")
    assert a["source"] == "某人" and a["titleGuessed"] is True and a["title"].startswith("看这个视频")
    md = a["markdown"]
    assert "看这个视频\n\n很长" in md and "> 被引用的\n> 话" in md and md.count("![](attachments/") == 2
    assert "视频（1:18）：[在 X 上看](https://x.com/a/status/5)　[直链（会过期）](" + V + "b.mp4)" in md
    assert a["videoUrl"] == V + "b.mp4" and a["videoSeconds"] == 78 and "videoGif" not in a
    assert a["published"] == "2026-09-21" and set(a["images"]) == {k for k in a["images"] if k.startswith("attachments/")}


def test_视频没有mp4直链_写videoLink标记_时长动图照写():
    post = {**POST, "media": {**POST["media"], "videos": [{"type": "gif", "duration": 3, "url": "https://video.twimg.com/x.m3u8",
                                                           "formats": [{"url": "https://video.twimg.com/x.m3u8", "container": "m3u8"}]}]}}
    a = x_post.article(post, "https://x.com/a/status/5")
    assert "videoUrl" not in a and a["videoLink"] is True and a["videoSeconds"] == 3 and a["videoGif"] is True
    assert "动图：[在 X 上看](https://x.com/a/status/5)" in a["markdown"] and "直链" not in a["markdown"]
    b, _ = clip_capture.parse({"article": {"url": a["url"], "title": "t", "source": "s", "published": "", "markdown": "正文", "images": {},
                                           "videoLink": True, "videoSeconds": 3}})
    assert b["videoLink"] is True and b["videoSeconds"] == 3 and "videoUrl" not in b
    c, _ = clip_capture.parse({"article": {"url": a["url"], "title": "t", "source": "s", "published": "", "markdown": "正文", "images": {},
                                           "videoLink": "yes", "videoSeconds": 3}})
    assert "videoLink" not in c and "videoSeconds" not in c
    from core import clip_compose
    head = clip_compose.render(b, "", None, clip_compose.doctime.now()).split("---")[1]
    assert "video_link: true" in head and "video_url" not in head and "video_seconds: 3" in head


def test_长文_段落类型和配图():
    a = x_post.article(LONG, "https://x.com/a/status/6")
    assert a["title"] == "长文标题" and a["titleGuessed"] is False and a["source"] == "DAN KOE"
    md = a["markdown"]
    assert md.startswith("![](attachments/")                      # 封面在最前
    for part in ("## 小标题", "第一段", "1. 甲", "2. 乙", "- 点", "> 引"):
        assert part in md
    assert len(a["images"]) == 2 and md.count("![](attachments/") == 2


def test_没有内容抛错():
    with pytest.raises(RuntimeError):
        x_post.article({"text": "  ", "author": {"name": "x"}}, "https://x.com/a/status/7")


def test_抓取走接口_成功就不碰网页(monkeypatch):
    seen = []
    from core import sources
    monkeypatch.setattr(sources, "http_get", lambda url, **k: (seen.append(url), json.dumps({"tweet": POST}))[1])
    monkeypatch.setattr(sources, "fetch_generic_article_entry", lambda url: pytest.fail("不该走通用抓取"))
    a = clip_capture.fetch_article("https://x.com/i/status/42")
    assert seen == ["https://api.fxtwitter.com/i/status/42"] and a["source"] == "某人"


def test_接口失败_退回通用抓取(monkeypatch):
    from core import sources
    monkeypatch.setattr(sources, "http_get", lambda url, **k: (_ for _ in ()).throw(OSError("timed out")))
    called = []
    monkeypatch.setattr(sources, "fetch_generic_article_entry", lambda url: (called.append(url), {"title": "T", "article_text": "正文"})[1])
    a = clip_capture.fetch_article("https://x.com/i/status/43")
    assert called == ["https://x.com/i/status/43"] and a["markdown"] == "正文"


def test_接口结构不对_也退回通用抓取(monkeypatch):
    from core import sources
    bad = {"tweet": {"text": "", "author": {"name": "x"}, "article": {"title": "t", "media_entities": ["不是字典"],
           "content": {"blocks": [{"type": "unstyled", "text": "正文"}], "entityMap": []}}}}
    monkeypatch.setattr(sources, "http_get", lambda url, **k: json.dumps(bad))
    called = []
    monkeypatch.setattr(sources, "fetch_generic_article_entry", lambda url: (called.append(url), {"title": "T", "article_text": "正文"})[1])
    a = clip_capture.fetch_article("https://x.com/i/status/44")
    assert called == ["https://x.com/i/status/44"] and a["markdown"] == "正文"
