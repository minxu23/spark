"""Gather bounded meeting material from public HTTPS sources."""

from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from core import sources
from cloud.worker import private_feed, urlguard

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


def collect(seam, urls, should_stop):
    """Return original text in Markdown and the representation fed to the model."""
    sections, missing = [], []
    with TemporaryDirectory(prefix="spark-meeting-links-") as directory:
        for index, url in enumerate(urls):
            if should_stop():
                raise InterruptedError()
            remaining = MAX_MATERIALS - len(sections)
            if not remaining:
                break
            try:
                materials = seam.private_youtube_material(url, directory, remaining, should_stop)
                if materials is None:
                    materials = [_page_material(seam, url, directory)]
            except (OSError, RuntimeError, ValueError):
                if should_stop():
                    raise InterruptedError() from None
                materials = []
            if not materials:
                missing.append(index + 1)
            for title, address, body in materials[:remaining]:
                title = " ".join(title.split())[:140]
                # Delimit arbitrary link text in Markdown, leaving query credentials out of the stored citation.
                parts = urlsplit(address)
                citation = address if (parts.hostname == "www.youtube.com" and parts.path == "/watch"
                                       and re.fullmatch(r"v=[a-zA-Z0-9_-]{11}", parts.query)) else (
                    parts._replace(query="", fragment="").geturl()
                )
                heading = f"## {title}"
                sections.append((f"{heading}\n\n[来源](<{citation}>)\n\n{body[:MAX_MATERIAL_CHARS]}",
                                 f"{heading}\n\n{body[:MAX_MATERIAL_CHARS]}"))
    if not sections:
        raise NoMaterial("链接未提供可读取的正文或字幕")
    if missing:
        message = "以下链接暂未能导入文字：" + "、".join(str(n) for n in missing)
    else:
        message = ""
    saved = "\n\n".join(item[0] for item in sections)
    if message:
        saved += "\n\n" + message
    # If several sources are supplied, allocate space to each instead of dropping later sources.
    allowance = MAX_MATERIAL_CHARS // len(sections) - 2
    model_input = "\n\n".join(item[1][:allowance] for item in sections)
    return saved, model_input
