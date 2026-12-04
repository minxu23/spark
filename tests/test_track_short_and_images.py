"""信息订阅：收文章时就下图片、很短的文章不调模型写摘要（2026-12-04 用户定）。"""
from unittest import mock

import pytest

from apps.summit import tracking
from core import clip_compose, clips, doctime

pytestmark = pytest.mark.usefixtures("short_articles")


def test_很短的英文文章算短_长文不算_没有字不算():
    assert tracking.is_short_article("Yesterday I posted an image.\n\n![](attachments/0123456789abcdef.png)")
    assert not tracking.is_short_article("word " * 300)
    assert not tracking.is_short_article("![](attachments/0123456789abcdef.png)")


def test_中文按折算后的字数算_代码和链接地址不算字():
    assert tracking.is_short_article("短讯：" + "今天发布了新版本。" * 20)          # 约 180 字
    assert not tracking.is_short_article("长文：" + "今天发布了新版本，细节如下。" * 40)   # 约 520 字
    md = "Short note.\n\n```\n" + "x = 1\n" * 500 + "```\n\n[link](https://e.com/" + "a" * 900 + ")"
    assert tracking.is_short_article(md)


def test_一句话取第一段的中文译文_没有译文取原文_跳过图片():
    body = ("![](attachments/0123456789abcdef.png)\n\nYesterday I posted an image on X.\n\n"
            "> 昨天我在X上发了一张图。\n\nSecond paragraph.")
    assert tracking.short_article_tldr(body) == "昨天我在X上发了一张图。"
    assert tracking.short_article_tldr("今天发布了新版本。\n\n第二段。") == "今天发布了新版本。"
    long = "This is a sentence. " + "word " * 80
    assert tracking.short_article_tldr(long) == "This is a sentence."


def test_摘要取自正文时不写摘要一节_文件头照写一句话():
    article = {"title": "T", "source": "s", "url": "https://e.com/a", "published": "", "publishedAt": "",
               "markdown": "Body.", "bodyUrl": ""}
    when = doctime.parse("2026-12-04T10:00:00+00:00")
    out = clip_compose.render(article, "", {"tldr": "一句话。", "body": "", "from_body": True}, when)
    assert 'tldr: "一句话。"' in out and "## 摘要" not in out and "tags:" not in out
    normal = clip_compose.render(article, "", {"tldr": "一句话。", "body": ""}, when)
    assert "## 摘要" in normal


def test_收文章时一张一张下_名字不合规矩的不下(tmp_path):
    calls = []
    with mock.patch.object(clips, "download_images", side_effect=lambda images, root: calls.append(images) or (1, 0)):
        got = tracking.download_article_images(str(tmp_path), {
            "attachments/0123456789abcdef.png": "https://e.com/a.png",
            "fedcba9876543210.jpg": "https://e.com/b.jpg",
            "../evil.png": "https://e.com/c.png",
            "attachments/0123456789abcdee.png": "javascript:alert(1)"})
    assert got == (2, 0)
    assert calls == [{"attachments/0123456789abcdef.png": "https://e.com/a.png"},
                     {"attachments/fedcba9876543210.jpg": "https://e.com/b.jpg"}]


def test_下载出错不影响文章(tmp_path):
    with mock.patch.object(clips, "download_images", side_effect=OSError("disk full")):
        assert tracking.download_article_images(str(tmp_path), {"0123456789abcdef.png": "https://e.com/a.png"}) == (0, 1)


def _names(n, host="img.e.com"):
    return {f"{i:016x}.png": f"https://{host}/{i}.png" for i in range(n)}


def test_按停止以后后面的图不下(tmp_path):
    calls = []
    with mock.patch.object(clips, "download_images", side_effect=lambda images, root: calls.append(images) or (1, 0)):
        got = tracking.download_article_images(str(tmp_path), _names(5), stop_flag=lambda: len(calls) >= 2)
    assert len(calls) == 2 and got == (2, 3)


def test_一篇的总时限到了后面的图不下(tmp_path):
    clock = iter([0.0, 0.0, 30.0, 70.0, 80.0, 90.0])
    with mock.patch.object(tracking.time, "monotonic", side_effect=lambda: next(clock)), \
         mock.patch.object(clips, "download_images", return_value=(1, 0)) as dl:
        got = tracking.download_article_images(str(tmp_path), _names(4), budget=60)
    assert dl.call_count == 2 and got == (2, 2)


def test_同一主机连着两张下不成就跳过它后面的图_别的主机照下(tmp_path):
    images = {**_names(4, "dead.e.com"), **{"ffffffffffffffff.png": "https://ok.e.com/x.png"}}
    calls = []

    def dl(images, root):
        calls.append(next(iter(images.values())))
        return (0, 1) if "dead" in calls[-1] else (1, 0)
    with mock.patch.object(clips, "download_images", side_effect=dl):
        got = tracking.download_article_images(str(tmp_path), images)
    assert calls == ["https://dead.e.com/0.png", "https://dead.e.com/1.png", "https://ok.e.com/x.png"]
    assert got == (1, 4)


def test_一句话截第一句_中文句号后面没有空格也截_英文缩写不截():
    zh = "今天发布了新版本，修复了登录问题。" + "后面还有很多很多的说明文字。" * 10
    assert tracking.short_article_tldr(zh) == "今天发布了新版本，修复了登录问题。"
    en = "Version 3.5 ships with e.g. faster startup and Dr. Smith approves it. " + "More words follow here. " * 10
    assert tracking.short_article_tldr(en) == "Version 3.5 ships with e.g. faster startup and Dr. Smith approves it."


def test_一句话第一段是列表取第一项_去掉加粗_跳过日期行_没有字用标题():
    assert tracking.short_article_tldr("- first item here\n- second item") == "first item here"
    assert tracking.short_article_tldr("**Update:** the service is back.") == "Update: the service is back."
    assert tracking.short_article_tldr("Posted on 2024-01-01\n\n> 发布于2024年1月1日\n\nThe real start.\n\n> 真正的开头。") == "真正的开头。"
    assert tracking.short_article_tldr("![](attachments/0123456789abcdef.png)\n\n```\ncode\n```", "A Title") == "A Title"
