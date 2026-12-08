"""Read RSS/Atom XML and extract content without fetching embedded links."""

from __future__ import annotations

import hashlib
from urllib.parse import urljoin, urlsplit

import feedparser

from cloud.worker import urlguard
from core import doctime, sources

MAX_FEED_BYTES = 4 * 1024 * 1024
MAX_ENTRIES = 80
MAX_BODY = 18_000
AUDIO_EXTENSIONS = frozenset({".flac", ".mp3", ".mp4", ".mpeg", ".mpga", ".m4a", ".ogg", ".wav", ".webm"})
AUDIO_MIME = {"audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/wav": ".wav",
              "audio/x-wav": ".wav", "audio/ogg": ".ogg", "audio/flac": ".flac", "audio/webm": ".webm"}


def web_link(value, base):
    if not isinstance(value, str) or not value:
        return ""
    try:
        url = urljoin(base, value)
        parsed = urlsplit(url)
        if (parsed.scheme in ("https", "http") and parsed.hostname and not parsed.username and not parsed.password
                and url.isprintable() and not any(ch in url for ch in "<>\r\n \t") and len(url) <= 2048):
            return url
    except ValueError:
        pass
    return ""


def _audio(entry, base):
    for enclosure in entry.get("enclosures", []):
        link = web_link(enclosure.get("href"), base)
        if not link:
            continue
        path = urlsplit(link).path
        suffix = path.rsplit(".", 1)[-1].lower()
        ext = "." + suffix
        if ext not in AUDIO_EXTENSIONS:
            ext = AUDIO_MIME.get(enclosure.get("type", "").lower(), "")
        if ext:
            return link, ext
    return "", ""


def load(url: str) -> list[dict]:
    raw, base = urlguard.fetch_private(url, MAX_FEED_BYTES)
    feed = feedparser.parse(raw)
    if not feed.version:
        raise ValueError("链接没有提供 RSS 或 Atom")
    entries = []
    ids = set()
    for row in feed.entries[:MAX_ENTRIES]:
        link = web_link(row.get("link"), base)
        raw_id = row.get("id") or link
        if not isinstance(raw_id, str) or not raw_id:
            continue
        item_id = hashlib.sha256(raw_id.encode("utf-8", "replace")).hexdigest()
        if item_id in ids:
            continue
        ids.add(item_id)
        title = " ".join(str(row.get("title") or "未命名条目").split())[:140]
        pieces = sources._html_to_paragraphs(sources._rss_content_html(row))
        body = "\n\n".join(text for _, text in pieces)[:MAX_BODY]
        when = sources._rss_published(row)
        enclosure, ext = _audio(row, base)
        entries.append({"id": item_id, "title": title, "link": link, "body": body,
                        "day": doctime.day(when).strftime("%Y%m%d") if when else "",
                        "audio": enclosure, "ext": ext})
    return entries
