"""Gather bounded meeting material from public HTTPS sources."""

from pathlib import Path
import re
from math import isfinite
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from core import sources
from cloud.workbench import feed as private_feed
from cloud.worker import urlguard

MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
MAX_MATERIALS = 6
MAX_MATERIAL_CHARS = 18_000


class NoMaterial(ValueError):
    pass


def _page_material(seam, url, directory):
    if Path(urlsplit(url).path.lower()).suffix in private_feed.AUDIO_EXTENSIONS | {".pdf"}:
        raise NoMaterial()
    data, address = urlguard.fetch_private(url, MAX_DOCUMENT_BYTES)
    path = urlsplit(address).path.lower()
    title = (urlsplit(address).hostname or "会议资料")
    if path.endswith((".vtt", ".srt")) or data.lstrip().startswith(b"WEBVTT"):
        # The desktop parser accepts time-stamped cues; convert SRT's decimal comma to VTT's decimal point.
        if path.endswith(".srt"):
            text = data.decode("utf-8-sig")
            data = ("WEBVTT\n\n" + re.sub(r"(\d\d:\d\d:\d\d),(\d{3})", r"\1.\2", text)).encode()
        local = Path(directory) / "captions.vtt"
        local.write_bytes(data)
        body = seam.caption_text(str(local))
    elif path.endswith((".txt", ".md")):
        body = data.decode("utf-8-sig")
        if any(ord(c) < 32 and c not in "\r\n\t" for c in body):
            raise NoMaterial()
    else:
        page = sources._html_soup(data)
        article = sources._select_article_container(page)
        if article is None:
            raise NoMaterial()
        if page.title:
            title = page.title.get_text(" ", strip=True) or title
        paragraphs = sources._html_to_paragraphs(str(article))
        body = "\n\n".join(text for _, text in sources._trim_page_chrome(paragraphs, title))
    if not body.strip():
        raise NoMaterial()
    return " ".join(title.split())[:140], address, body[:MAX_MATERIAL_CHARS].strip()


def citation_for(address):
    parts = urlsplit(address)
    if (parts.hostname == "www.youtube.com" and parts.path == "/watch"
            and re.fullmatch(r"v=[a-zA-Z0-9_-]{11}", parts.query)):
        return address
    return parts._replace(query="", fragment="").geturl()


def materials(seam, urls, stop, *, subtitle="auto"):
    """Read ordered text and report which links failed without disclosing their query strings."""
    found, missing = [], []
    with TemporaryDirectory(prefix="spark-meeting-links-") as directory:
        for index, url in enumerate(urls, start=1):
            if stop():
                raise InterruptedError()
            remaining = MAX_MATERIALS - len(found)
            if not remaining:
                break
            try:
                args = {"subtitle": subtitle} if subtitle != "auto" else {}
                batch = seam.private_youtube_material(url, directory, remaining, stop, **args)
                if batch is None:
                    batch = [_page_material(seam, url, directory)]
            except (OSError, RuntimeError, ValueError):
                if stop():
                    raise InterruptedError() from None
                batch = []
            if not batch:
                missing.append(index)
            found.extend((" ".join(title.split())[:140], citation_for(address), text[:MAX_MATERIAL_CHARS])
                         for title, address, text in batch[:remaining])
    if not found:
        raise NoMaterial("链接未提供可读取的正文或字幕")
    return found, missing


def _preview_entries(seam, url, directory, limit):
    data = seam.private_recorded_topics(url, lambda address: urlguard.fetch_private(address, MAX_DOCUMENT_BYTES))
    if data is not None:
        entries = [dict(entry, track=track["title"]) for track in data.get("recorded_tracks", [])
                   for entry in track["entries"]]
        return data.get("summit_title"), entries[:limit]
    playlist = seam.private_youtube_entries(url, limit)
    if playlist is not None:
        return playlist.get("summit_title"), playlist.get("entries", [])[:limit]
    title, address, _ = _page_material(seam, url, directory)
    return title, [{"title": title, "url": url}]


def preview(seam, urls, agenda_url, limit, stop):
    entries, titles, missing = {}, [], []
    with TemporaryDirectory(prefix="spark-meeting-preview-") as directory:
        for index, url in enumerate(urls, start=1):
            if stop():
                raise InterruptedError()
            if len(entries) > limit:
                break
            try:
                title, batch = _preview_entries(seam, url, directory, limit + 1)
            except (OSError, RuntimeError, ValueError):
                missing.append(index)
                continue
            if title:
                titles.append(title)
            if not batch:
                missing.append(index)
            for item in batch:
                address = item.get("url")
                if not isinstance(address, str) or not address.startswith("https://"):
                    continue
                entries.setdefault(address, item)
    agenda_matched = 0
    ordered = list(entries.values())
    if agenda_url and ordered:
        def fetch(url):
            return urlguard.fetch_private(url, MAX_DOCUMENT_BYTES)[0]

        matched = seam.private_agenda_order(agenda_url, ordered, fetch)
        for item in ordered:
            info = matched.get(item.get("id"))
            if info:
                item.update(info)
                agenda_matched += 1
        ordered.sort(key=lambda item: item.get("order", float("inf")))
    def duration(item):
        seconds = item.get("duration")
        return seconds if isinstance(seconds, (int, float)) and isfinite(seconds) and seconds >= 0 else None

    return {
        "title": " ".join(titles[0].split())[:100] if len(urls) == 1 and titles else "",
        "missing": missing, "truncated": len(ordered) > limit, "agenda_matched": agenda_matched,
        "entries": [{
            "url": item["url"], "title": " ".join(str(item.get("agenda_title") or item.get("title") or "议题").split())[:140],
            "duration": duration(item), "track": item.get("track") or "",
            "speaker": item.get("agenda_speaker") or item.get("speaker") or "", "day": item.get("day") or "",
            "time": item.get("time") or "", "full_session": bool(item.get("is_raw_session") or (duration(item) or 0) > 10800),
        } for item in ordered[:limit]],
    }


def collect(seam, urls, should_stop):
    """Preserve the original single-brief API and its source transcript."""
    imported, missing = materials(seam, urls, should_stop)
    saved = "\n\n".join(f"## {title}\n\n[来源](<{address}>)\n\n{body}"
                        for title, address, body in imported)
    if missing:
        saved += "\n\n以下链接暂未能导入文字：" + "、".join(str(n) for n in missing)
    allowance = MAX_MATERIAL_CHARS // len(imported) - 2
    model_input = "\n\n".join(f"## {title}\n\n{body}"[:allowance] for title, _, body in imported)
    return saved, model_input
