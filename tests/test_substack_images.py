"""Substack 文章公开部分的图（captioned-image-container > figure > picture > source、img）重新抓取后要留下：
markdown 里写成 ![](attachments/…)，images 里有原地址，调用方 _in_folder 换成库内写法。全部用假的网页，不联网。"""

from unittest import mock

import pytest

from core import clip_capture, sources

PAGE_URL = "https://garymarcus.substack.com/p/breaking"
CDN = ("https://substackcdn.com/image/fetch/$s_!aL0S!,{w}f_auto,q_auto:good/"
       "https%3A%2F%2Fsubstack-post-media.s3.amazonaws.com%2Fpublic%2Fimages%2F8928e867_574x1128.jpeg")


def _cdn(w):
    return CDN.format(w=f"w_{w},c_limit,")


def _srcset():
    return ", ".join(f"{_cdn(w)} {w}w" for w in (424, 848, 1456))


def _figure(img_src):
    """Substack 的图块：照网页上存下来的那份缩短。img_src 是 <img> 的 src。"""
    return (f'<div class="captioned-image-container"><figure><a class="image-link image2 is-viewable-img can-restack" '
            f'target="_blank" href="{_cdn(1456)}"><div class="image2-inset"><picture>'
            f'<source type="image/webp" srcset="{_srcset()}" sizes="100vw"/>'
            f'<img src="{img_src}" width="574" height="1128" class="sizing-normal" alt="" srcset="{_srcset()}" sizes="100vw"/>'
            f'</picture></div></a></figure></div>')


def _page(img_src):
    text = "".join(f"<p>Paragraph {i} of the public part of the post, long enough to count as a real paragraph of text.</p>"
                   for i in range(6))
    return (f"<html><body><article><h1>Breaking</h1><p>Tuesday has brought this:</p>{_figure(img_src)}"
            f"<p>The asterisk?</p>{text}<h2>Subscribe for free to continue reading</h2></article></body></html>")


def _refetch(page):
    sub = {"name": "garymarcus.substack.com", "source_type": "rss"}   # 没有 url：不去拉订阅源
    entry = {"id": "g1", "title": "Breaking", "url": PAGE_URL, "source_type": "rss",
             "rss_content_html": "<p>Short teaser.</p>", "rss_summary_only": True}
    with mock.patch.object(sources, "_http_get", side_effect=lambda u, **kw: page.encode()):
        return clip_capture.fetch_feed_article(sub, entry, "unused-cache-dir")


@pytest.mark.parametrize("img_src", [_cdn(1456), "data:image/gif;base64,R0lGODlhAQABAAAAACw="],
                         ids=["真地址的 src", "data: 占位 src、真图在 srcset"])
def test_substack_public_image_kept_on_refetch(img_src):
    got = _refetch(_page(img_src))
    md = got["markdown"]
    assert md.index("Tuesday has brought this:") < md.index("![](attachments/") < md.index("The asterisk?"), md
    assert list(got["images"].values()) == [_cdn(1456)], "取最大的那一张"
    folder = "Spark/信息/garymarcus.substack.com"
    kept = clip_capture._in_folder(dict(got), folder)["images"]
    assert len(kept) == 1 and next(iter(kept)).startswith(f"{folder}/attachments/")
