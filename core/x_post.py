"""X（推特）链接：用 FxTwitter 的公开接口取全文、作者、日期和图片，跟手机的 Shared/XPost.swift 同一套规则。

网页版 X 要登录、靠脚本渲染，通用抓取拿不到正文（X 长文尤其如此）。接口只发推文编号，不带任何账号信息。
抓不到时抛 RuntimeError，调用方（clip_capture.fetch_article）再退回通用抓取。
"""
import json
import re
from urllib.parse import urlsplit

from core import clips, doctime

FXTWITTER = "https://api.fxtwitter.com/i/status/{id}"
_HOSTS = {"x.com", "twitter.com", "m.x.com", "mobile.twitter.com", "www.x.com", "www.twitter.com"}


def is_x(url: str) -> bool:
    try:
        return (urlsplit(url or "").hostname or "").lower() in _HOSTS
    except ValueError:
        return False


def status_id(url: str) -> str:
    m = re.search(r"/status(?:es)?/(\d+)", urlsplit(url or "").path)
    return m.group(1) if m else ""


def fetch_article(url: str) -> dict:
    from core import sources
    tid = status_id(url)
    if not tid:
        raise RuntimeError("不是一条推文的链接")
    try:
        data = json.loads(sources.http_get(FXTWITTER.format(id=tid), timeout=20, max_bytes=4_000_000))
    except (OSError, ValueError, RuntimeError) as e:
        raise RuntimeError(f"取不到这条推文（{e}）")
    tweet = data.get("tweet") if isinstance(data, dict) else None
    if not isinstance(tweet, dict):
        raise RuntimeError("取不到这条推文")
    return article(tweet, url)


def _line(seconds, gif, tweet, direct):
    head = "动图" if gif else "视频"
    if seconds and not gif:
        head += f"（{seconds // 60}:{seconds % 60:02d}）"
    line = f"{head}：[在 X 上看]({tweet})"
    if direct:
        line += f"　[直链（会过期）]({direct})"
    return line


def article(t: dict, url: str) -> dict:
    """接口返回的一条推文 → parse 那样的 article（单独拿出来方便测）。"""
    author = str((t.get("author") or {}).get("name") or "")
    when = None
    stamp = t.get("created_timestamp")
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        when = doctime.from_epoch(float(stamp))
    out = {"url": url, "source": author, "published": doctime.day(when).isoformat() if when else "",
           "publishedAt": doctime.iso(when) if when else "", "imagesOnly": False}
    images = {}

    def image(remote):
        if not isinstance(remote, str) or not remote.startswith("http"):
            return None
        name = clips.local_name(remote)
        images[name] = remote
        return f"![]({name})"

    art = t.get("article")
    if isinstance(art, dict):
        md = _article_markdown(art, image)
        if md:
            cover = image(((art.get("cover_media") or {}).get("media_info") or {}).get("original_img_url"))
            out.update(title=str(art.get("title") or "")[:500], markdown="\n\n".join(x for x in (cover, md) if x),
                       images=images, titleGuessed=False)
            return out
    text = str(t.get("text") or "").strip()
    parts = [ln.strip() for ln in text.split("\n") if ln.strip()]
    quote = t.get("quote")
    if isinstance(quote, dict) and str(quote.get("text") or "").strip():
        parts.append("> " + str(quote["text"]).replace("\n", "\n> "))
    media = t.get("media") if isinstance(t.get("media"), dict) else {}
    for m in media.get("all") or []:
        if isinstance(m, dict):
            md = image(m.get("url") if m.get("type") == "photo" else m.get("thumbnail_url"))
            if md:
                parts.append(md)
    videos = [v for v in media.get("videos") or [] if isinstance(v, dict)]
    if videos:
        from core import clip_video
        v = videos[0]
        direct = clip_video.best_mp4(v)
        dur = v.get("duration")
        seconds = int(round(dur)) if isinstance(dur, (int, float)) and not isinstance(dur, bool) else None
        gif = v.get("type") == "gif"
        parts.append(_line(seconds, gif, url, direct))
        if direct:
            out["videoUrl"] = direct
        else:
            out["videoLink"] = True   # 没有 mp4 直链：文件头写 video_link: true（同手机 XPost）
        if seconds:
            out["videoSeconds"] = seconds
        if gif:
            out["videoGif"] = True
    if not parts:
        raise RuntimeError("这条推文没有内容")
    out.update(title=_guess_title(text), markdown="\n\n".join(parts), images=images, titleGuessed=True)
    return out


def _guess_title(text: str) -> str:
    line = next((ln.strip() for ln in text.split("\n") if ln.strip()), "")
    m = re.search(r"[。！？!?；]", line)
    cut = line[:m.end()] if m else line
    s = cut if len(cut) >= 6 else line
    return s[:40] + "…" if len(s) > 40 else s


def _article_markdown(a: dict, image):
    """X 长文的段落（Draft.js 的 blocks）→ Markdown"""
    content = a.get("content")
    blocks = content.get("blocks") if isinstance(content, dict) else None
    if not isinstance(blocks, list):
        return ""
    media_url = {}
    for m in a.get("media_entities") or []:
        info = (m or {}).get("media_info") or {}
        if m.get("media_id") is not None and info.get("original_img_url"):
            media_url[str(m["media_id"])] = info["original_img_url"]
    entity_media = {}
    for e in content.get("entityMap") or []:
        items = (((e or {}).get("value") or {}).get("data") or {}).get("mediaItems") or []
        if e.get("key") is not None and items and isinstance(items[0], dict) and items[0].get("mediaId") is not None:
            entity_media[str(e["key"])] = str(items[0]["mediaId"])
    out, number = [], 0
    for b in blocks:
        if not isinstance(b, dict):
            continue
        text = str(b.get("text") or "").strip()
        kind = b.get("type") or ""
        if kind != "ordered-list-item":
            number = 0
        if kind == "atomic":
            ranges = b.get("entityRanges") or []
            key = str(ranges[0].get("key")) if ranges and isinstance(ranges[0], dict) and ranges[0].get("key") is not None else None
            md = image(media_url.get(entity_media.get(key))) if key is not None else None
            if md:
                out.append(md)
        elif kind == "header-one":
            out.append(f"# {text}")
        elif kind == "header-two":
            out.append(f"## {text}")
        elif kind == "header-three":
            out.append(f"### {text}")
        elif kind == "blockquote":
            out.append(f"> {text}")
        elif kind == "unordered-list-item":
            out.append(f"- {text}")
        elif kind == "ordered-list-item":
            number += 1
            out.append(f"{number}. {text}")
        elif text:
            out.append(text)
    return "\n\n".join(out)
