"""
会议整理核心处理逻辑：
1. 解析 YouTube 播放列表，拿到所有议题的视频链接
2. 用 yt-dlp 拉取自动字幕，清洗成整洁的文字记录（对谈记录）
3. 用 LLM（本地 claude CLI 或 Anthropic API）给每个议题写小结，并汇总成大会总结

不依赖网络之外的外部服务；字幕/转写全部本地处理。
"""

from __future__ import annotations

import glob
import html
import contextlib
import copy
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

from . import cold_open
from . import local_asr
from . import session_types

# 仓库根目录进 import 路径，好让 `python3 -m apps.summit` 和 pytest 都能 import core
_SPARK_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _SPARK_ROOT not in sys.path:
    sys.path.insert(0, _SPARK_ROOT)

from core.certs import ensure_ca_env  # noqa: E402

# 这台机器的系统 Python 缺 CA 证书，yt-dlp 的 https 请求会直接 CERTIFICATE_VERIFY_FAILED。
# 必须在 import yt_dlp 之前设好。这是进程级的设置，合并进程后洞察分析也会受到
# 影响——影响是良性的（同一份 certifi CA 包），但放在 core/certs.py 里显式调用，
# 而不是留成一个藏在 import 里的副作用。
ensure_ca_env()

import yt_dlp  # noqa: E402
from bs4 import BeautifulSoup  # noqa: E402

from core import atomic  # noqa: E402
from core import doctime  # noqa: E402
from core import manifest as core_manifest  # noqa: E402
from core import summit_dates  # noqa: E402
from core import settings as core_settings  # noqa: E402
from core import sources  # noqa: E402
from core import vault as core_vault  # noqa: E402
from core import annotations as core_notes  # noqa: E402
from core import clip_compose  # noqa: E402


# --------------------------------------------------------------------------
# Spark 共享层：LLM 后端与 API Key 查找都由 core/ 提供，会议整理和洞察分析
# 用同一份实现。下面几行把仓库根目录放进 import 路径，好让 `python3 server.py` 和
# pytest 都能直接 import core，不需要额外的安装步骤。
# --------------------------------------------------------------------------

from core import digest as _digest  # noqa: E402
from core import keys as _keys  # noqa: E402
from core.keys import read_key_file  # noqa: E402,F401  （server.py 走 pipeline.read_key_file）

# 界面上提示"把 key 放在这里"时用：已经有 key 文件就指向它所在的目录，
# 否则指向新位置 ~/.spark/keys
KEYS_DIR = _keys.display_dir()


# --------------------------------------------------------------------------
# 播放列表解析
# --------------------------------------------------------------------------

RAW_SESSION_TITLE_RE = re.compile(
    r".*(Stage|Track|Room).{0,20}(Morning|Afternoon|Full)?\s*Session\s*$", re.IGNORECASE
)
RAW_SESSION_DURATION_THRESHOLD = 3 * 3600  # 超过3小时的多半是整场直播录像，不是单个议题


def is_raw_session(title: str, duration: float) -> bool:
    if duration and duration > RAW_SESSION_DURATION_THRESHOLD:
        return True
    if title and RAW_SESSION_TITLE_RE.match(title.strip()):
        return True
    return False


MULTI_SPEAKER_TITLE_RE = re.compile(
    r"^(Panel|Fireside Chat|Workshop|Startup Spotlight|Q&A|Roundtable)\s*[:\-]", re.IGNORECASE
)
_SINGLE_SPEAKER_NAME_RE = re.compile(r"^([A-Z][^\-–:]{1,60}?)\s*[-–:]\s+\S")


def guess_single_speaker(title: str) -> Optional[str]:
    """
    很多议题标题本身就是"人名 - 标题"格式（比如个人演讲），这种可以直接从标题里
    拿到确切的发言人，不需要再调用 LLM 去猜。
    Panel / Fireside Chat / Workshop / Startup Spotlight 这类明显是多人对话的标题，
    返回 None，交给上层用 LLM 做上下文推测。
    """
    title = (title or "").strip()
    if not title or session_types.from_title(title) != "talk":
        return None
    m = _SINGLE_SPEAKER_NAME_RE.match(title)
    if not m:
        return None
    name = m.group(1).strip()
    if 1 <= len(name.split()) <= 5:
        return name
    return None


_SERIES_TITLE_HINT_RE = re.compile(
    r"(podcast|interview|talk\s*show|访谈|播客|对谈|专访)", re.IGNORECASE
)
_SUMMIT_TITLE_HINT_RE = re.compile(
    r"(summit|conference|forum|expo|峰会|大会|论坛|展会|研讨会)", re.IGNORECASE
)


def _sample_upload_date_spread_days(entries: list[dict], cookies: Optional["CookieSource"] = None) -> Optional[int]:
    """轻量抽样：只取列表首尾各一个视频，各打一次请求拿上传日期，估算这批视频的
    时间跨度——持续更新的播客/访谈栏目跨度通常是几个月甚至几年，集中录制的大会/
    峰会通常就一两天。只在标题关键词判断不出结果、且也不是频道 videos 标签页时
    才会用到，不会拖慢常规的"获取议题列表"流程。拿不到就返回 None，不影响主流程。
    """
    sample_ids = []
    for e in (entries[0], entries[-1]):
        vid = e.get("id")
        if vid and vid not in sample_ids:
            sample_ids.append(vid)
    if len(sample_ids) < 2:
        return None
    dates = []
    for vid in sample_ids:
        video_url = _safe_video_url(vid)
        if not video_url:
            continue
        try:
            ydl_opts = {"skip_download": True, "quiet": True, "no_warnings": True, "ignoreerrors": True}
            with _ydl(ydl_opts, cookies) as ydl:
                video_info = ydl.extract_info(video_url, download=False) or {}
            upload_date = video_info.get("upload_date")
            if upload_date:
                dates.append(datetime.strptime(upload_date, "%Y%m%d"))
        except Exception:  # noqa: BLE001
            continue
    if len(dates) < 2:
        return None
    return abs((max(dates) - min(dates)).days)


def guess_content_type(info: dict, entries: Optional[list[dict]] = None, *,
                       cookies: Optional["CookieSource"] = None) -> str:
    """粗略猜测这批视频是"一场大会/峰会的演讲合集"（summit）还是"一个频道/播客栏目的多期内容"（series）。
    依次尝试三个信号，命中一个就不看后面的：
    1. 播放列表/频道标题里的关键词（"Podcast""Interview""峰会""Summit" 之类）——
       最快，大部分播客/访谈类播放列表（而不只是频道 videos 标签页）都能靠这条识别出来。
    2. YouTube 频道的"视频/直播/Shorts"等标签页在 yt-dlp 里没有独立的播放列表实体，
       返回的 id 直接就是频道 id（channel_id）；用户自建或会议官方整理的播放列表则有
       自己独立的 id，和频道 id 不同——这条能识别"整个频道当播客栏目在处理"的情况。
    3. 都判断不出来时，抽样看首尾两个视频的发布时间跨度：跨度很大（同一个"系列"
       里的视频分散在几个月甚至几年）大概率是持续更新的播客/栏目，跨度很小
       （比如就一两天）大概率是集中录制的大会/峰会。
    这只是一个默认猜测，前端会展示出来并允许用户手动改，不影响实际处理逻辑，
    只影响生成的总结用什么语气和结构撰写、以及产物文件名是编号还是播出日期前缀。
    cookies：抽样时 YouTube 登录状态从哪来（见 CookieSource）；不传时按设置。
    """
    title = info.get("title") or ""
    has_series_hint = bool(_SERIES_TITLE_HINT_RE.search(title))
    has_summit_hint = bool(_SUMMIT_TITLE_HINT_RE.search(title))
    if has_series_hint and not has_summit_hint:
        return "series"
    if has_summit_hint and not has_series_hint:
        return "summit"

    playlist_id = info.get("id")
    channel_id = info.get("channel_id")
    if playlist_id and channel_id and playlist_id == channel_id:
        return "series"

    if entries and len(entries) >= 2:
        spread_days = (_sample_upload_date_spread_days(entries) if cookies is None
                       else _sample_upload_date_spread_days(entries, cookies))
        if spread_days is not None and spread_days >= 30:
            return "series"

    return "summit"


def summit_output_path(output_base_dir, summit_title, collection=None):
    from .recording_groups import output_path
    return output_path(output_base_dir, summit_title, sanitize_filename, collection)


# 规则搬到 core/filenames.py（core/subscriptions_store 也要用，core 不 import apps），这里转出同一个对象
from core.filenames import sanitize_filename  # noqa: E402,F401
from core.filenames import fit_bytes, numbered as numbered_name  # noqa: E402


# --------------------------------------------------------------------------
# YouTube 链接识别：只认 YouTube 自己的域名（按主机名整段比对，不是子串——
# "youtube.com" in host 连 youtube.com.evil.net 都放行），从里面抠出视频 id /
# 播放列表 id / 频道路径，再自己拼出规范链接交给 yt-dlp。用户原样填的字符串
# 不直接进 yt-dlp：它认几百个网站，还会自己跟跳转，给什么链接就去抓什么。
# --------------------------------------------------------------------------

_YT_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
             "youtube-nocookie.com", "www.youtube-nocookie.com"}
_YT_SHORT_HOSTS = {"youtu.be", "www.youtu.be"}
_YT_VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
_YT_LIST_ID_RE = re.compile(r"[A-Za-z0-9_-]+")
# 从 yt-dlp 结果、manifest 里读回来的视频 id 拼链接/文件名前用：宽一点（不硬卡
# 11 位），但不能带 / ? & 这类字符
_YT_ID_SAFE_RE = re.compile(r"[A-Za-z0-9_-]+")
# 单条视频的几种路径：/shorts/ID、/live/ID、/embed/ID、/v/ID
_YT_VIDEO_PATH_PREFIXES = ("shorts", "live", "embed", "v")
_YT_CHANNEL_TABS = {"videos", "streams", "shorts", "playlists", "featured", "podcasts",
                    "releases", "live", "community", "store", "about"}
_YT_CHANNEL_NAME_RE = re.compile(r"[\w.\-]+")


@dataclass(frozen=True)
class YouTubeLink:
    video_id: Optional[str] = None
    playlist_id: Optional[str] = None
    channel_path: Optional[str] = None   # "@name/videos"、"channel/UCxxx" 这种，已校验过

    @property
    def video_url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"

    @property
    def url(self) -> str:
        """交给 yt-dlp 的规范链接。视频 + 播放列表都有时保留两者（跟原来一样，
        yt-dlp 会按播放列表展开）。"""
        if self.video_id and self.playlist_id:
            return f"{self.video_url}&list={self.playlist_id}"
        if self.video_id:
            return self.video_url
        if self.playlist_id:
            return f"https://www.youtube.com/playlist?list={self.playlist_id}"
        return f"https://www.youtube.com/{self.channel_path}"


class NotYouTubeLink(ValueError):
    pass


def original_title(listed: str, detail: str) -> str:
    """频道列表里的标题可能是 YouTube 译好的英文，还被截断（硅谷101 的 Maxinsights 那期），视频详情里才是
    原标题。只在详情有中文、列表没有时才换：大会等来源的标题可能加工过，别的情况不动。"""
    detail = strip_title_hashtags(detail or "")
    has_zh = re.compile(r"[\u4e00-\u9fff]").search
    return detail if has_zh(detail) and not has_zh(listed or "") else listed


def strip_title_hashtags(title: str) -> str:
    """去掉博主写在视频标题末尾的话题标签（「… #ai #podcast」）。「#12」这种期数、「C#」不算，整个标题都是标签就不动。"""
    out = re.sub(r"(?:\s+#[^\s#\d][^\s#]*)+\s*$", "", title).strip()
    return title if not out or re.fullmatch(r"#\S+", out) else out


def parse_youtube_url(url: str) -> Optional[YouTubeLink]:
    """不是 YouTube 的链接返回 None（交给别的来源去认）；是 YouTube 域名但认不出
    视频/播放列表/频道的，抛 NotYouTubeLink——不能退回去当普通网页乱抓。"""
    url = (url or "").strip()
    if "://" not in url:
        url = f"https://{url}"
    try:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").rstrip(".").lower()
    except ValueError:
        return None
    if host not in _YT_HOSTS and host not in _YT_SHORT_HOSTS:
        return None
    if parsed.scheme not in ("http", "https"):
        raise NotYouTubeLink(f"只支持 http/https 的 YouTube 链接：{url}")
    query = urllib.parse.parse_qs(parsed.query)
    segs = [p for p in parsed.path.split("/") if p]

    def one(values, pattern):
        v = (values or [None])[0]
        return v if v and pattern.fullmatch(v) else None

    playlist_id = one(query.get("list"), _YT_LIST_ID_RE)
    if host in _YT_SHORT_HOSTS:
        video_id = segs[0] if segs and _YT_VIDEO_ID_RE.fullmatch(segs[0]) else None
        if not video_id:
            raise NotYouTubeLink(f"看不懂这个 youtu.be 链接：{url}")
        return YouTubeLink(video_id=video_id, playlist_id=playlist_id)

    video_id = None
    if segs[:1] == ["watch"]:
        video_id = one(query.get("v"), _YT_VIDEO_ID_RE)
    elif len(segs) >= 2 and segs[0] in _YT_VIDEO_PATH_PREFIXES and _YT_VIDEO_ID_RE.fullmatch(segs[1]):
        video_id = segs[1]
    if video_id:
        return YouTubeLink(video_id=video_id, playlist_id=playlist_id)
    if segs[:1] in (["playlist"], ["watch"]) and playlist_id:
        return YouTubeLink(playlist_id=playlist_id)
    if segs[:1] in (["watch"], *([p] for p in _YT_VIDEO_PATH_PREFIXES)):
        raise NotYouTubeLink(f"这个 YouTube 链接里没有有效的视频 id：{url}")

    # 频道：/@name、/channel/UCxxx、/c/name、/user/name，后面可以跟一个标签页
    if segs and segs[0].startswith("@") and _YT_CHANNEL_NAME_RE.fullmatch(segs[0][1:]):
        base, rest = [segs[0]], segs[1:]
    elif len(segs) >= 2 and segs[0] in ("channel", "c", "user") and _YT_CHANNEL_NAME_RE.fullmatch(segs[1]):
        base, rest = segs[:2], segs[2:]
    else:
        raise NotYouTubeLink(f"看不懂这个 YouTube 链接（不是视频、播放列表或频道）：{url}")
    if rest and rest[0] in _YT_CHANNEL_TABS:
        base.append(rest[0])
    return YouTubeLink(channel_path="/".join(urllib.parse.quote(p, safe="@") for p in base))


def _require_youtube(url: str) -> YouTubeLink:
    link = parse_youtube_url(url)
    if link is None:
        raise NotYouTubeLink(f"不是 YouTube 链接：{url}")
    return link


def _safe_video_url(vid) -> Optional[str]:
    return f"https://www.youtube.com/watch?v={vid}" if vid and _YT_ID_SAFE_RE.fullmatch(str(vid)) else None


# 播放列表里没有标题的条目：私享、已删除、还没公开的视频。yt-dlp 2026.10.26 平铺取播放列表时有两种样子
# （2026-11-23 实测）：title 是 None（Training Data 播放列表里的私享视频 tRaFbDFBl_A），或者是 YouTube
# 自己的占位文字「[Private video]」「[Deleted video]」（老式列表页，yt-dlp 原样转过来）。
# 占位文字只认整串一模一样的：「[ORIGINAL] …」这类真标题照常处理。手机上 YouTubeAccess.isUntitled 同一套口径
UNTITLED_PLACEHOLDERS = frozenset({"[Private video]", "[Deleted video]"})


def is_untitled_entry(title) -> bool:
    """播放列表条目算不算没有标题：没有、空串、只有空白、yt-dlp 转过来的占位文字。"""
    if not isinstance(title, str):
        return True
    title = title.strip()
    return not title or title in UNTITLED_PLACEHOLDERS


def untitled_skip_note(count: int) -> str:
    """结果说明里那一句；一个都没跳过时是空串（手机上 YouTubeAccess.untitledNote 同一句）。"""
    return f"跳过了 {count} 个没有标题的条目（可能是私享、已删除或还没公开的视频）" if count > 0 else ""


def fetch_playlist(url: str, light: bool = False, recent: int = 0, *,
                   cookies: Optional["CookieSource"] = None) -> dict:
    """发现入口：按链接形态分派到对应来源的解析路径。light=True 时 sitemap 源只列
    链接、不逐篇抓正文（添加订阅只需要知道"这是什么源、有多少条"）。
    recent>0 时 YouTube 频道页只取最新的这么多期（见 _fetch_youtube_playlist）。
    cookies：YouTube 登录状态从哪来（见 CookieSource）；不传时按设置（youtube_cookie_opts）。"""
    from . import recorded_content
    if recorded_content.can_discover(url):
        return recorded_content.discover(url)
    yt = parse_youtube_url(url)
    if yt is not None:
        if cookies is None:
            return _fetch_youtube_playlist(yt.url, recent=recent)
        return _fetch_youtube_playlist(yt.url, recent=recent, cookies=cookies)
    if sources.is_apple_podcast_url(url):
        return sources.fetch_apple_podcast_playlist(url)
    if sources.is_wechat_article_url(url):
        return sources.fetch_wechat_article_playlist(url)
    if sources.is_rss_url(url):
        return sources.fetch_rss_playlist(url)
    try:
        return _fetch_substack_playlist(url)
    except RuntimeError as substack_err:
        if getattr(substack_err, "confirmed_substack", False):
            raise
        # 域名不像 Substack、路径也没有 .xml/.rss 这类明显后缀——有可能是个不走
        # 寻常路径的 RSS/Atom 地址（不少播客 feed 长在 /feed、/podcast.rss 这类
        # 没有固定规律的路径上），顺手当 RSS 试一次；再不行，试试这个网站有没有
        # sitemap.xml（多数现代网站都有，不管是不是博客）；三条路都走不通，就把
        # Substack 那次的报错抛出去，它的措辞已经提示了"确认是有效链接"，对
        # 用户更好懂，比亮出最后一次尝试（sitemap）的报错更贴近用户实际输错了
        # 什么。
        try:
            return sources.fetch_rss_playlist(url)
        except Exception:
            pass
        try:
            return sources.fetch_sitemap_playlist(url, fetch_bodies=not light)
        except Exception:
            raise substack_err from None


# --------------------------------------------------------------------------
# 从剪贴板粘贴的自由文本里批量提取链接，逐条解析成独立议题——跟上面
# fetch_playlist 不一样：这里每个链接各自代表"一条"内容，而不是它背后可能
# 指向的一整份播放列表/订阅源/节目，链接之间也不属于同一份列表。
# （extract_urls 本身定义在 core/sources.py，洞察分析的"导入链接"
# 功能也要用同一份，不是会议整理专属的。）
# --------------------------------------------------------------------------

def _fetch_single_youtube_entry(link: YouTubeLink) -> tuple[Optional[dict], Optional[str]]:
    if not link.video_id:
        return None, "这是 YouTube 播放列表/频道链接，不是单条视频链接"
    try:
        playlist = _fetch_youtube_playlist(link.video_url)
    except Exception as e:  # noqa: BLE001
        return None, f"解析失败：{e}"
    entries = playlist.get("entries") or []
    if not entries:
        return None, "没能解析出这条视频的信息"
    return entries[0], None


def fetch_single_entry(url: str) -> tuple[Optional[dict], Optional[str]]:
    """把一个链接解析成"一条"议题。返回 (entry, skip_reason)，二者恰好一个为 None——
    链接指向的是一整份列表（播放列表/订阅源/节目主页）而不是单条内容时，给出
    人能看懂的原因，而不是把整份列表都展开（用户粘贴的这几个链接彼此独立，
    展开一整份列表会让"专题"变成大杂烩，不是这个功能的本意）。
    """
    url = url if "://" in url else f"https://{url}"
    parsed = urllib.parse.urlparse(url)

    try:
        yt = parse_youtube_url(url)
    except NotYouTubeLink as e:
        return None, str(e)
    if yt is not None:
        return _fetch_single_youtube_entry(yt)
    if sources.is_wechat_article_url(url):
        try:
            playlist = sources.fetch_wechat_article_playlist(url)
        except Exception as e:  # noqa: BLE001
            return None, f"解析失败：{e}"
        return playlist["entries"][0], None
    if sources.is_apple_podcast_url(url):
        return None, "这是 Apple Podcast 节目主页链接，不是单集"
    if sources.is_rss_url(url):
        return None, "这是 RSS/Atom 订阅源链接，不是单篇文章"

    if _SUBSTACK_POST_PATH_RE.match(parsed.path):
        try:
            playlist = _fetch_substack_playlist(url)
            return playlist["entries"][0], None
        except Exception:
            pass  # 路径长得像 Substack 单篇文章，但请求失败——当普通网页文章再试一次

    try:
        entry = sources.fetch_generic_article_entry(url)
    except Exception as e:  # noqa: BLE001
        return None, f"解析失败：{e}"
    return entry, None


def fetch_entries_from_text(text: str) -> dict:
    """从一段自由文本里批量提取链接、逐条解析成议题，供"剪贴板批量导入拼成
    专题"这个入口用。返回 {"entries", "skipped", "content_type"}；跟
    fetch_playlist 不同，这里没有单一的"节目/大会标题"可言，交给调用方自己定。
    """
    urls = sources.extract_urls(text)
    if not urls:
        raise RuntimeError("没有在这段文字里找到任何链接")
    entries: list[dict] = []
    skipped: list[dict] = []
    for url in urls:
        entry, reason = fetch_single_entry(url)
        if entry is None:
            skipped.append({"url": url, "reason": reason or "解析失败"})
            continue
        entry["index"] = len(entries) + 1
        entries.append(entry)
    if not entries:
        raise RuntimeError(
            "提取到了链接，但一条都没能解析成功——" + "；".join(f"{s['url']}：{s['reason']}" for s in skipped[:3])
        )
    return {"entries": entries, "skipped": skipped, "content_type": "series"}


def _rss_original_titles(feed_url: str) -> dict:
    """YouTube 的 RSS（最新约 15 条）里的「视频 id → 作者写的原标题」。任何失败（网络、超时、坏 XML）都返回空表。
    走 core.sources.http_get（有公网检查和大小上限），feedparser 解析（不展开外部实体），不占 yt-dlp 的锁。"""
    try:
        import feedparser

        feed = feedparser.parse(sources.http_get(feed_url, timeout=10, max_bytes=2 * 1024 * 1024))
        return {
            e.get("yt_videoid"): (e.get("title") or "").strip()
            for e in feed.entries
            if e.get("yt_videoid") and (e.get("title") or "").strip()
        }
    except Exception:  # noqa: BLE001  取不到就照列表原样
        return {}


def _apply_rss_titles(raw_entries: list, feed_url: str) -> list:
    """平铺列表里的标题可能是 YouTube 按英文界面给的译名：用 RSS 的原标题换回来。规则同 original_title
    （RSS 有中文、列表没有才换，并去掉末尾话题标签）。返回新列表，不改原条目。"""
    rss = _rss_original_titles(feed_url)
    if not rss:
        return raw_entries
    out = []
    for e in raw_entries:
        if e and e.get("id") in rss:
            title = original_title(e.get("title") or "", rss[e["id"]])
            if title != (e.get("title") or ""):
                e = {**e, "title": title}
        out.append(e)
    return out


_CHANNEL_SUBTAB_EXCLUDE_RE =re.compile(r"/(shorts|streams|playlists|community|store|about)(/|$|\?)", re.IGNORECASE)


def _fetch_youtube_playlist(url: str, recent: int = 0, cookies: Optional["CookieSource"] = None, *,
                            playlist_limit: int = 0) -> dict:
    """轻量拉取播放列表元数据（不解析每条视频的完整信息，速度快）。
    url 先规范化成 YouTube 自己的链接再交给 yt-dlp（见 parse_youtube_url）。

    recent>0 且是频道页（从新到旧排）时只翻到最新的 recent 期：大频道有上千期，
    全部翻一遍要几十秒，检查新单集用不着。返回里 capped=True 表示后面可能还有。
    播放列表默认按作者顺序全部列出；云端私有导入可显式限制条目数。"""
    link = _require_youtube(url)
    url = link.url
    ydl_opts = {
        "extract_flat": "in_playlist",
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "ignoreerrors": True,
    }
    if playlist_limit > 0:
        ydl_opts["playlistend"] = playlist_limit
    if recent > 0 and link.channel_path:
        ydl_opts["playlistend"] = recent
    else:
        recent = 0
    with _ydl(ydl_opts, cookies) as ydl:
        info = ydl.extract_info(url, download=False)
        if info and info.get("entries") is not None:
            info["entries"] = list(info["entries"])

    if info is None:
        raise RuntimeError("无法解析该链接，请确认是有效的 YouTube 播放列表或视频链接")

    is_list = "entries" in info and info["entries"] is not None
    if is_list:
        raw_entries = list(info["entries"])
        summit_title = info.get("title") or "Untitled Summit"
        playlist_id = info.get("id")

        # 频道「视频」标签页有时候第一页就没有翻页 token 了，导致抓不全
        # （实测 SemiAnalysis 频道实际发布 185 期，直接抓 /videos 标签页却只拿到 35 期）。
        # 频道自带的「上传」播放列表（list=UUxxxx）走的是另一条更可靠的分页路径，
        # 这里做兜底：只要能从结果里识别出频道 id，且原链接本身不是一个具体播放列表
        # 或 shorts/直播回放等子标签页，就用 uploads 播放列表重抓一遍，条目更多就采用它。
        channel_id = info.get("channel_id")
        if "list=" not in url and not _CHANNEL_SUBTAB_EXCLUDE_RE.search(url) and channel_id and channel_id.startswith("UC"):
            uploads_url = f"https://www.youtube.com/playlist?list=UU{channel_id[2:]}"
            try:
                with _ydl(ydl_opts, cookies) as ydl2:
                    uploads_info = ydl2.extract_info(uploads_url, download=False)
                    if uploads_info and uploads_info.get("entries") is not None:
                        uploads_info["entries"] = list(uploads_info["entries"])
            except Exception:
                uploads_info = None
            if uploads_info and uploads_info.get("entries") is not None:
                uploads_entries = list(uploads_info["entries"])
                if len(uploads_entries) > len(raw_entries):
                    raw_entries = uploads_entries
        # 列表阶段就换回原标题（检查新单集、任务卡、日志、没拿到字幕的报错都用得上）。单个视频链接不做
        if not link.video_id:
            cid = info.get("channel_id") or ""
            if link.playlist_id:
                feed_url = f"https://www.youtube.com/feeds/videos.xml?playlist_id={link.playlist_id}"
            elif cid.startswith("UC"):
                feed_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}"
            else:
                feed_url = ""
            if feed_url:
                raw_entries = _apply_rss_titles(raw_entries, feed_url)
    else:
        raw_entries = [info]
        summit_title = strip_title_hashtags(info.get("title") or "Untitled Video")
        playlist_id = info.get("id")

    entries = []
    # 播放列表里没有标题的条目（is_untitled_entry）不列。index 仍是在列表里的位置，不往前补：
    # 已处理条目的编号（manifest 的 rank）就是当时的位置，补位会让没处理过的条目跟它们撞号。单个视频照旧
    skipped_untitled = 0
    for idx, e in enumerate(raw_entries, start=1):
        if not e:
            continue
        vid = e.get("id")
        if is_list and _safe_video_url(vid) and is_untitled_entry(e.get("title")):
            skipped_untitled += 1
            continue
        title = strip_title_hashtags(e.get("title") or f"Untitled-{idx}")
        if not _safe_video_url(vid) or title in UNTITLED_PLACEHOLDERS:
            continue
        duration = e.get("duration") or 0
        entries.append(
            {
                "index": idx,
                "id": vid,
                "title": title,
                "duration": duration,
                "url": f"https://www.youtube.com/watch?v={vid}",
                "is_raw_session": is_raw_session(title, duration),
                "session_type": session_types.from_title(title),
                # 输出计划里挑节目时参考（频道列表里有就带上，没有不写）
                **({"view_count": e["view_count"]} if isinstance(e.get("view_count"), int) else {}),
            }
        )

    return {
        "summit_title": summit_title,
        "playlist_id": playlist_id,
        "entries": entries,
        "content_type": guess_content_type(info, entries, **_given(cookies=cookies)),
        "capped": bool(recent) and len(raw_entries) >= recent,
        # 跳过了几个没有标题的条目：有才写，结果说明里用 untitled_skip_note 告诉用户
        **({"skipped_untitled": skipped_untitled} if skipped_untitled else {}),
    }


def fetch_subtitle_languages(url: str) -> dict:
    """探测某个视频实际可用的字幕语言（自动字幕 + 人工上传字幕），用于 GUI 里的语言下拉菜单。
    只按链接里的视频 id 重新拼一个单条视频链接去问（&list=... 之类都丢掉），
    避免误触发整个播放列表的深度抓取。
    """
    link = _require_youtube(url)
    if not link.video_id:
        raise NotYouTubeLink("这不是单条 YouTube 视频链接，探测不了字幕语言")
    url = link.video_url
    ydl_opts = {
        "skip_download": True,
        "quiet": True,
        "no_warnings": True,
    }
    try:
        with _youtube_dl(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False) or {}
    except Exception as e:  # noqa: BLE001
        # 被 YouTube 拦下（要求验证不是机器人）或读不了浏览器登录状态时要说出来——
        # 不然页面上只看到"没有可选语言"，以为是视频没字幕。其它错误照旧当成探测不到
        if is_youtube_bot_check(str(e)):
            raise RuntimeError(YOUTUBE_BOT_CHECK_MESSAGE) from e
        if is_youtube_cookie_error(str(e)):
            raise RuntimeError(YOUTUBE_COOKIE_ERROR_MESSAGE) from e
        info = {}
    if info.get("entries") is not None:
        info = next((e for e in info["entries"] if e), {}) or {}

    auto = info.get("automatic_captions") or {}
    manual = info.get("subtitles") or {}

    # YouTube 的自动字幕列表几乎总是带着一整套"自动翻译"目标语言——不管这条视频
    # 实际说的是什么语言，都会把 ab/aa/af/ak/sq/... 这上百种翻译目标一起列出来，
    # GUI 下拉菜单里一次甩出一大串，挑起来很难受，而且这些译文对我们没用：翻译轨道
    # 是拿原始字幕机翻出来的，比直接喂原始语言给后面的 LLM 更差。真正有意义的只有
    # 两种：key 以 "-orig" 结尾的轨道（YouTube 用这个后缀标记"不是翻译来的、直接
    # 识别出的原始语言"，yt-dlp 接受这种带后缀的 code 直接下载）和人工上传的官方字幕。
    codes = {c for c in auto if c.endswith("-orig")} | set(manual)
    if not codes:
        # 极少数视频探测不到任何 -orig 轨道（比如自动字幕本身就没生成），退回
        # 完整列表——不能因为猜不出"原始语言"就让语言选项直接消失。
        codes = set(auto) | set(manual)

    languages = [{"code": c, "name": _lang_display_name(c)} for c in sorted(codes)]
    return {"languages": languages, "original_language": info.get("language")}


# --------------------------------------------------------------------------
# Substack 播客站点的发现 + 转写抓取
#
# 这类站点（包括自定义域名，比如 dwarkesh.com）每篇播客文章正文里通常已经带有
# 官方整理好、按发言人分段的完整对话转写（不是语音识别产物），并且站点自己有一套
# 公开、不需要鉴权的 JSON API，比爬取页面 HTML 或指望 yt-dlp/语音识别更快也更准。
# --------------------------------------------------------------------------

_SUBSTACK_POST_PATH_RE = re.compile(r"^/p/([a-zA-Z0-9_-]+)")
_TRANSCRIPT_HEADING_RE = re.compile(r"^\s*transcript\s*$", re.IGNORECASE)
_CHAPTER_TIME_RE = re.compile(r"^\s*(?:(\d{1,2}):)?(\d{1,2}):(\d{2})\b")
_SPEAKER_STAMP_RE = re.compile(r"^(?:(\d{1,2}):)?(\d{1,2}):(\d{2})$")
# 有些播客单集正文其实很短，只是"这是我上周那篇文章的语音朗读版，完整原文在这里"
# 之类的一句话加一个跳转链接（真正的转写/正文在被链接的那篇文章里）。正文长度明显
# 超过这个阈值就不再当作跳转页处理，避免误把长文里的引用链接当成跳转目标。
_SUBSTACK_REDIRECT_MAX_BODY_LEN = 3000
# 兜底把正文按纯段落抠出来时，抠到的文字太少（比如整页就一句"本期仅限付费订阅者"）
# 就不当作有效内容，视为该文章确实没有公开内容，避免把付费墙提示当成"转写"存下来。
_SUBSTACK_MIN_PLAIN_BODY_LEN = 300


class SubstackUnreachable(RuntimeError):
    """站点是 Substack，但重试几次都没拿到数据（超时、连接断开、限流、5xx）。
    这时不该再去试 RSS/sitemap，也不该说"链接无效"——链接没问题，过一会儿再查就行。"""


# 连着翻页时 Substack 偶尔会把某一页卡住不回（读超时）或回 429：等一会儿重试。
# 只对这几类"过一会儿可能就好"的失败重试；404/400 这类是真不对，立刻抛出。
_SUBSTACK_RETRY_WAITS = (2, 5)
_substack_sleep = time.sleep   # 测试里换掉，免得真等


def _substack_retryable(e: Exception) -> bool:
    if isinstance(e, urllib.error.HTTPError):
        return e.code == 429 or e.code >= 500
    return isinstance(e, urllib.error.URLError)


def _substack_api_get(domain: str, path: str) -> dict:
    for wait in (*_SUBSTACK_RETRY_WAITS, None):
        try:
            return json.loads(sources.http_get(f"https://{domain}{path}"))
        except urllib.error.URLError as e:
            if not _substack_retryable(e):
                raise
            if wait is None:
                raise SubstackUnreachable(
                    f"连不上 {domain}（{e}），重试了 {len(_SUBSTACK_RETRY_WAITS) + 1} 次都没成功。"
                    "链接没问题，多半是网络不稳或对方暂时限流，过几分钟再检查") from e
            _substack_sleep(wait)
    raise AssertionError("unreachable")


def _guess_substack_pub_title(domain: str) -> str:
    name = re.sub(r"^www\.", "", domain)
    name = re.sub(r"\.(substack\.com|com|org|net|io|co)$", "", name)
    return name.replace("-", " ").replace(".", " ").title() or domain


def _fetch_substack_archive_podcasts(domain: str) -> list[dict]:
    """翻页拉取该站点全部「播客」类型的文章（跳过普通图文/newsletter），
    最多翻 200 页防止异常情况下死循环。

    Substack 的 /api/v1/archive 有两种翻页方式，两种都要认：
    - 旧版：返回文章列表，用 offset 翻页。某一页实际返回的条数可能比 limit
      少却还没到底（dwarkesh.com 第一页就只给过 23 条），所以 offset 要按
      "实际收到的条数"累加，只有一条都没返回才算到底。
    - 新版（2026-11 起 dwarkesh.com 已经换成这种）：返回
      {"posts": [...], "nextCursor": "..."}，用 cursor 翻页；这时再带 offset
      或 limit 超过 25 都会直接 400。nextCursor 为空才算到底。
    第一页不带 offset、limit 取 25，两种接口都接受，再按返回的形状决定怎么翻。
    """
    items: list[dict] = []
    base = "/api/v1/archive?sort=new&search=&limit=25"
    page = _substack_api_get(domain, base)
    offset = 0
    seen_cursors: set[str] = set()
    try:
        for _ in range(200):
            if isinstance(page, dict) and isinstance(page.get("posts"), list):
                posts, cursor = page["posts"], page.get("nextCursor")
            elif isinstance(page, list):
                posts, cursor = page, None
            else:
                # 不是 Substack 的站点（或者接口改了）会返回一个对象甚至 HTML 错误页，
                # 按"不是 Substack"报错，好让 fetch_playlist 接着试 RSS / sitemap
                raise RuntimeError("这个站点的 /api/v1/archive 返回的不是 Substack 的文章列表")
            items.extend(p for p in posts if isinstance(p, dict) and p.get("type") == "podcast")
            if isinstance(page, dict):
                if not cursor or not posts or cursor in seen_cursors:
                    break
                seen_cursors.add(cursor)
                page = _substack_api_get(domain, f"{base}&cursor={urllib.parse.quote(str(cursor), safe='')}")
            else:
                if not posts:
                    break
                offset += len(posts)
                page = _substack_api_get(domain, f"{base}&offset={offset}")
    except SubstackUnreachable as e:
        # 第一页已经拿到了，确定是 Substack：后面某页卡住就别再去试 RSS/sitemap
        e.confirmed_substack = True
        raise
    return items


_SUBSTACK_POST_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


def _substack_item_to_entry(item: dict, idx: int) -> dict:
    slug = item.get("slug") or f"untitled-{idx}"
    entry = {
        "index": idx,
        "id": slug,
        "title": item.get("title") or f"Untitled-{idx}",
        "duration": round(item.get("podcast_duration") or 0),
        "url": item.get("canonical_url") or "",
        "source_type": "substack",
        "is_raw_session": False,
    }
    date_m = _SUBSTACK_POST_DATE_RE.match(item.get("post_date") or "")
    if date_m:
        # 播客单集用发布日期命名文件（而不是处理顺序编号），方便直接从文件名看出期数时间。
        entry["publish_date"] = "".join(date_m.groups())
        # post_date 是带时差的时刻（2026-11-19T13:12:00.000Z）：记下时刻，日期换成本机时区的那天
        doctime.stamp_entry(entry, doctime.parse(item.get("post_date")))
    return entry


def _fetch_substack_playlist(url: str) -> dict:
    """单集页面（路径形如 /p/<slug>）直接返回这一集；否则当成归档/标签页
    （比如 /t/podcast、/archive 或站点首页），翻页拉取该站点全部播客单集。
    """
    parsed = urllib.parse.urlparse(url if "://" in url else f"https://{url}")
    domain = parsed.netloc
    m = _SUBSTACK_POST_PATH_RE.match(parsed.path)
    try:
        if m:
            post = _substack_api_get(domain, f"/api/v1/posts/{m.group(1)}")
            entries = [_substack_item_to_entry(post, 1)]
            return {
                "summit_title": post.get("title") or "Untitled Podcast",
                "playlist_id": m.group(1),
                "entries": entries,
                "content_type": "series",
            }

        items = _fetch_substack_archive_podcasts(domain)
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError) as e:
        raise RuntimeError(
            f"无法解析该链接（{e}），请确认是有效的 YouTube 播放列表/视频，或 Substack 播客链接"
        ) from e
    if not items:
        raise RuntimeError("无法解析该链接：既不是 YouTube 播放列表/视频，也没能在这个 Substack 站点里找到任何播客单集")
    entries = [_substack_item_to_entry(it, idx) for idx, it in enumerate(items, start=1)]
    return {
        "summit_title": _guess_substack_pub_title(domain),
        "playlist_id": domain,
        "entries": entries,
        "content_type": "series",
    }


def _extract_substack_youtube_id(body_html: str, soup: Optional[BeautifulSoup] = None) -> Optional[str]:
    soup = soup if soup is not None else BeautifulSoup(body_html, "lxml")
    youtube_id = None
    wrap = soup.select_one("[data-attrs*='videoId']")
    if wrap is not None:
        try:
            attrs = json.loads(html.unescape(wrap.get("data-attrs", "")))
            youtube_id = attrs.get("videoId")
        except (ValueError, TypeError):
            youtube_id = None
    if not youtube_id:
        yt_link = soup.select_one("a[href*='youtube.com/watch'], a[href*='youtu.be']")
        if yt_link is not None:
            youtube_id = _extract_youtube_id(yt_link.get("href", ""))
    return youtube_id


def _find_substack_redirect_link(body_html: str, own_host: str, own_slug: str) -> Optional[str]:
    """短正文里如果有一个指向同站另一篇文章的链接（比如"完整原文在这里"），
    返回那篇文章的 slug；找不到就返回 None。不跟随跳到别的站点的链接。
    """
    soup = BeautifulSoup(body_html, "lxml")
    for a in soup.find_all("a", href=True):
        href = a["href"]
        parsed = urllib.parse.urlparse(href)
        if parsed.netloc and parsed.netloc != own_host:
            continue
        m = _SUBSTACK_POST_PATH_RE.match(parsed.path or href)
        if m and m.group(1) != own_slug:
            return m.group(1)
    return None


def _extract_substack_plain_paragraphs(body_html: str) -> list[tuple[float, str]]:
    """把一篇没有「Transcript」小节的文章正文（比如某期播客其实是另一篇文章的
    语音朗读版，原文本身是随笔而不是对话）按段落抠成 paragraphs。这种情况下没有
    真实的语音时间戳，统一用 0 占位——下游据此生成的"跳转到这段"链接实际就是
    跳到视频开头，不会指向错误的时间点。
    """
    soup = BeautifulSoup(body_html, "lxml")
    paragraphs: list[tuple[float, str]] = []
    for tag in soup.find_all(["p", "h1", "h2", "h3", "h4"]):
        text = re.sub(r"\s+", " ", tag.get_text(" ", strip=True)).strip()
        if not text:
            continue
        if tag.name in ("h1", "h2", "h3", "h4"):
            text = f"**{text}**"
        paragraphs.append((0.0, text))
    return paragraphs


def _substantial_substack_plain_paragraphs(body_html: str) -> Optional[list[tuple[float, str]]]:
    """跟 _extract_substack_plain_paragraphs 一样抠段落，但抠出来的文字太短
    （比如整页正文就一句"本期仅限付费订阅者"）就当作没有有效内容返回 None，
    避免把付费墙提示之类的空壳当成"转写"存下来。
    """
    paragraphs = _extract_substack_plain_paragraphs(body_html)
    if not paragraphs or sum(len(t) for _, t in paragraphs) < _SUBSTACK_MIN_PLAIN_BODY_LEN:
        return None
    return paragraphs


def _parse_substack_transcript_html(body_html: str) -> Optional[dict]:
    """从 Substack 文章正文 HTML 里抠出「Transcript」小节，还原成
    (paragraphs, speakers, speaker_mode)：小节里按时间戳分成若干章节（<h3>），
    发言人切换是一个只包含一段粗体文字的独立 <p>，后面跟着这个人说的话，
    直到下一个发言人标记或下一个章节标题。找不到「Transcript」标题就返回 None，
    调用方据此判断这篇文章没有公开转写。
    """
    soup = BeautifulSoup(body_html, "lxml")
    youtube_id = _extract_substack_youtube_id(body_html, soup)

    heading = None
    for tag in soup.find_all(["h1", "h2", "h3", "h4"]):
        if _TRANSCRIPT_HEADING_RE.match(tag.get_text(strip=True)):
            heading = tag
            break
    if heading is None:
        return None

    paragraphs: list[tuple[float, str]] = []
    speakers: list[Optional[str]] = []
    cur_time = 0.0
    cur_speaker: Optional[str] = None
    for sib in heading.find_all_next():
        if sib.name in ("h1", "h2"):
            break
        if sib.name == "h3":
            tm = _CHAPTER_TIME_RE.match(sib.get_text(" ", strip=True))
            if tm:
                hh = int(tm.group(1)) if tm.group(1) else 0
                cur_time = hh * 3600 + int(tm.group(2)) * 60 + int(tm.group(3))
            continue
        if sib.name != "p":
            continue
        text = re.sub(r"\s+", " ", sib.get_text(" ", strip=True)).strip()
        if not text:
            continue
        strong = sib.find(["strong", "b"])
        strong_text = re.sub(r"\s+", " ", strong.get_text(" ", strip=True)).strip() if strong else ""
        # 发言人标记：一段只有粗体人名，或者粗体人名后面跟着这句话的时间戳
        # （dwarkesh.com：<p><strong>Andrej Karpathy </strong><em>00:00:07</em></p>）
        stamp = text[len(strong_text):].strip() if strong_text and text.startswith(strong_text) else None
        if strong is not None and len(strong_text) <= 60 and (stamp == "" or (stamp and _SPEAKER_STAMP_RE.match(stamp))):
            if stamp:
                sm = _SPEAKER_STAMP_RE.match(stamp)
                cur_time = (int(sm.group(1) or 0) * 3600 + int(sm.group(2)) * 60 + int(sm.group(3)))
            cur_speaker = strong_text
            continue
        paragraphs.append((float(cur_time), text))
        speakers.append(cur_speaker)

    if not paragraphs:
        return None

    speaker_mode = None
    speakers_out: Optional[list[str]] = None
    if any(s is not None for s in speakers):
        distinct = {s for s in speakers if s is not None}
        speaker_mode = "single" if len(distinct) <= 1 else "multi"
        speakers_out = [s or "未知发言人" for s in speakers]

    return {
        "paragraphs": paragraphs,
        "speakers": speakers_out,
        "speaker_mode": speaker_mode,
        "youtube_id": youtube_id,
    }


def _read_json_cache(path: str) -> Optional[dict]:
    """读缓存；文件不存在或损坏（比如上次写到一半被中断）都当没缓存，重新抓一次。"""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("paragraphs") else None


def fetch_substack_transcript(entry: dict, cache_dir: str) -> Optional[dict]:
    """抓取某个 Substack 播客单集的完整对话文字稿。本地缓存里已经解析过这一集
    就直接读缓存，不用再重新请求一遍。返回 {"paragraphs", "speakers", "speaker_mode",
    "youtube_id", "lang"}；该文章没有公开转写就返回 None。
    """
    slug = entry["id"]
    os.makedirs(cache_dir, exist_ok=True)
    cache_path = os.path.join(cache_dir, f"{slug}.substack.json")
    cached = _read_json_cache(cache_path)
    if cached:
        cached["paragraphs"] = [tuple(p) for p in cached["paragraphs"]]
        return cached

    parsed = urllib.parse.urlparse(entry["url"])
    m = _SUBSTACK_POST_PATH_RE.match(parsed.path)
    post_slug = m.group(1) if m else slug
    post = _substack_api_get(parsed.netloc, f"/api/v1/posts/{post_slug}")
    body_html = post.get("body_html") or ""
    lang_post = post
    result = _parse_substack_transcript_html(body_html)

    if result is None and len(body_html) <= _SUBSTACK_REDIRECT_MAX_BODY_LEN:
        # 这一集本身没有转写，正文可能只是"这是我上周那篇文章的语音朗读版，
        # 完整原文在这里"外加一个跳转链接——顺着同站链接去看原文章：可能是
        # 另一期带转写的播客（少见），更常见的是一篇没有「Transcript」小节、
        # 需要按纯文章正文抠段落的随笔。
        redirect_slug = _find_substack_redirect_link(body_html, parsed.netloc, post_slug)
        if redirect_slug:
            own_youtube_id = _extract_substack_youtube_id(body_html)
            target_post = _substack_api_get(parsed.netloc, f"/api/v1/posts/{redirect_slug}")
            target_body = target_post.get("body_html") or ""
            result = _parse_substack_transcript_html(target_body)
            if result is None:
                plain = _substantial_substack_plain_paragraphs(target_body)
                if plain:
                    result = {
                        "paragraphs": plain, "speakers": None, "speaker_mode": None,
                        "youtube_id": _extract_substack_youtube_id(target_body),
                    }
            if result is not None:
                lang_post = target_post
                if not result.get("youtube_id"):
                    result["youtube_id"] = own_youtube_id

    if result is None:
        # 既没有「Transcript」小节，也不是指向别处的跳转页——很可能这一集本身
        # 就是图文/清单型的文章（发布在播客分类下，但没有对话转写这种结构），
        # 正文本身就是完整内容，直接按段落抠出来用即可。
        plain = _substantial_substack_plain_paragraphs(body_html)
        if plain:
            result = {
                "paragraphs": plain, "speakers": None, "speaker_mode": None,
                "youtube_id": _extract_substack_youtube_id(body_html),
            }

    if result is None:
        return None
    result["lang"] = lang_post.get("language") or "en"
    atomic.write_json(cache_path, result)
    return result


# --------------------------------------------------------------------------
# 按会议官网议程重新排序
# --------------------------------------------------------------------------

_AGENDA_TRACK_PRIORITY = {"Plenary": 0, "Atlas": 1, "Nexus": 2, "Compass": 3}
_AGENDA_DAY_PRIORITY = {"sat": 0, "sun": 1, "mon": 2, "tue": 3, "wed": 4, "thu": 5, "fri": 6}
_AGENDA_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})\s*([AaPp][Mm])")
_YOUTUBE_ID_RE = re.compile(r"(?:youtube\.com/watch\?v=|youtu\.be/)([a-zA-Z0-9_-]{6,})")


def _parse_agenda_time(text: str) -> int:
    """把"9:15 AM"这样的文本转成从当天0点算起的分钟数，解析不出来就排到当天最后。"""
    m = _AGENDA_TIME_RE.search(text or "")
    if not m:
        return 24 * 60
    h, minute, ap = int(m.group(1)), int(m.group(2)), m.group(3).lower()
    if ap == "pm" and h != 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    return h * 60 + minute


def _extract_youtube_id(href: str) -> Optional[str]:
    m = _YOUTUBE_ID_RE.search(href or "")
    return m.group(1) if m else None


def _extract_entry_id(url: str) -> str:
    """从渲染产物里记录的链接还原出议题的稳定 id（YouTube 视频 id 或 Substack 文章 slug），
    用于 manifest 的兜底恢复/校验逻辑（读旧文件、按链接反查议题）——必须和发现阶段
    构造 entry["id"] 时用的是同一个 id，否则这些兜底逻辑会错认成两个不同的议题。
    """
    vid = _extract_youtube_id(url)
    if vid:
        return vid
    m = _SUBSTACK_POST_PATH_RE.match(urllib.parse.urlparse(url).path)
    if m:
        return m.group(1)
    # RSS / 公众号 / 网页文章：发现阶段的 id 是链接的 sha1 前 16 位（core/sources._stable_id），
    # 不是链接尾段——之前这里退化成尾段，兜底修复永远对不上，会把移动过的文章当丢失重做
    return sources._stable_id(url)


_TRAILING_VIDEO_TAG_RE = re.compile(r"\s*\[Video\]\s*$", re.IGNORECASE)


def fetch_agenda_order(agenda_url: str, entries: Optional[list[dict]] = None, *, http_get=None) -> dict:
    """抓取会议官网议程页面，尽量解析出每场议题对应的 YouTube 视频、以及它在议程里的真实顺序
    （按"天 -> 时间 -> 分会场"排序，同一时间不同分会场按分会场名做稳定排序）。

    这是针对"标签页(tab) + 按时间排列的事件卡片"这种常见议程页面结构写的通用解析：
    按 class="agenda-tab" 取各个 tab 的标题（一般是"分会场 - 星期几"），按
    class="resource-container" 取每个 tab 对应的内容区，再按文档顺序遍历其中的
    class="session-header"（分组标题，如"Panel: xxx"）和 class="event"（时间 + 具体条目）。
    视频链接有两种常见挂法：挂在某个 class="speaker" 下（单人演讲，一个 event 一个视频），
    或者直接挂在 event 内、不属于任何单个 speaker（多人对话共用一个视频）——按文档顺序
    遍历 event 内所有指向 YouTube 的链接，能落在具体 speaker 下就取那个人的名字，
    否则取该 event 内全部发言人的名字。标题优先用 event 自己的标题，没有就用最近一个
    session-header 的标题（多人对话场次通常是这种情况）。

    如果页面完全是另一套结构、找不到任何 YouTube 链接，返回空结果，调用方应回退为原始
    播放列表顺序，不强行报错。

    返回 {"matched": {<video_id>: {"order": int, "day":, "track":, "time":, "agenda_title":,
    "agenda_speaker":}}}，order 是可以直接用于排序的整数，值本身没有业务含义。
    """
    fetch = http_get or sources.http_get
    soup = BeautifulSoup(fetch(agenda_url), "lxml")
    from .agenda import fetch_fnvirtual_agenda
    dynamic = fetch_fnvirtual_agenda(soup, agenda_url, entries or [], fetch)
    if dynamic is not None:
        return dynamic

    tabs = [t.get_text(strip=True) for t in soup.select(".agenda-tab")]
    containers = soup.select(".resource-container")
    if not containers:
        containers = [soup]
        tabs = [""]

    matched: dict[str, dict] = {}
    for tab_idx, container in enumerate(containers):
        tab_label = tabs[tab_idx] if tab_idx < len(tabs) else ""
        track_name, _, day_name = tab_label.rpartition(" - ")
        track_name = (track_name or tab_label).strip()
        day_name = day_name.strip()
        day_key = _AGENDA_DAY_PRIORITY.get(day_name[:3].lower(), len(_AGENDA_DAY_PRIORITY))
        track_key = _AGENDA_TRACK_PRIORITY.get(track_name, len(_AGENDA_TRACK_PRIORITY))

        current_session_title = ""
        nodes = container.select(".session-header, .event") or container.select(".timeline .event")
        for node in nodes:
            if "session-header" in (node.get("class") or []):
                title_el = node.select_one(".session-title")
                current_session_title = title_el.get_text(strip=True) if title_el else node.get_text(strip=True)
                continue

            event = node
            time_el = event.select_one(".event-time")
            time_text = time_el.get_text(strip=True) if time_el else ""
            time_key = _parse_agenda_time(time_text)
            title_el = event.select_one(".event-title")
            event_title = title_el.get_text(strip=True) if title_el else ""
            title_text = event_title or current_session_title

            links = event.select("a[href*='youtube.com/watch'], a[href*='youtu.be']")
            for sp_idx, link in enumerate(links):
                vid = _extract_youtube_id(link.get("href", ""))
                if not vid or vid in matched:
                    continue
                speaker_el = link.find_parent(class_="speaker")
                if speaker_el is not None:
                    name_el = speaker_el.select_one(".speaker-name")
                    speaker_name = name_el.get_text(strip=True) if name_el else ""
                else:
                    names = [n.get_text(strip=True) for n in event.select(".speaker-name")]
                    speaker_name = "、".join(names)
                order = day_key * 10_000_000 + time_key * 10_000 + track_key * 100 + sp_idx
                matched[vid] = {
                    "order": order,
                    "day": day_name,
                    "track": track_name,
                    "time": time_text,
                    "agenda_title": _TRAILING_VIDEO_TAG_RE.sub("", title_text),
                    "agenda_speaker": speaker_name,
                }
    return {"matched": matched}


# --------------------------------------------------------------------------
# 字幕下载 + 清洗
# --------------------------------------------------------------------------


_SUB_SOURCE_RE = re.compile(r"字幕来源：YouTube (?:自动生成|上传者提供的)字幕（([^）]+)）")


def _pick_subtitle_track(info: dict, lang_prefs: list[str]) -> Optional[tuple[str, str]]:
    """在 yt-dlp 列出的字幕里挑一条：(语言代码, "manual"/"auto")。

    1. 上传者自己传的字幕（subtitles）：质量最好，而且实测不受自动字幕接口的限流影响
       （2026-10 SemiAnalysis 的自动字幕一律 HTTP 429，同一个视频的 en-US 人工字幕照常能下）。
       en 也认 en-US / en-GB 这种带地区的。
    2. 自动字幕里的 "<语言>-orig"：直接对原声做的语音识别。
    3. 自动字幕里的 "<语言>" 本身。开了 AI 配音的频道（多条 xx-orig 轨道）里，这条可能是
       从别的语种识别结果机翻回来的，词序全乱（SemiAnalysis Ep. 034 就是这样），所以排最后。
    """
    subs = {k: v for k, v in (info.get("subtitles") or {}).items() if v and k != "live_chat"}
    auto = {k: v for k, v in (info.get("automatic_captions") or {}).items() if v}

    def base(code: str) -> str:
        """同一种语言的地区/orig 变体归一：en-US / en-orig → en。中文分简繁，
        简体偏好不能配到繁体轨道（zh-TW / zh-HK / zh-Hant 算一组，其余 zh 算简体）。"""
        parts = [x for x in code.lower().split("-") if x != "orig"]
        if parts[0] == "zh":
            return "zh-hant" if any(x in ("hant", "tw", "hk", "mo") for x in parts[1:]) else "zh-hans"
        return parts[0]

    for p in lang_prefs:
        if p in subs:
            return p, "manual"
    for p in lang_prefs:
        for k in sorted(subs):
            if base(k) == base(p):
                return k, "manual"
    for p in lang_prefs:
        orig = p if p.endswith("-orig") else f"{p}-orig"
        if orig in auto:
            return orig, "auto"
    for p in lang_prefs:
        for k in sorted(auto):
            if k.endswith("-orig") and base(k) == base(p):
                return k, "auto"
    for p in lang_prefs:
        if p in auto:
            return p, "auto"
    return None


def download_subtitle(video_id: str, out_dir: str, lang_prefs: list[str],
                      status: Optional[dict] = None, *, cookies: Optional["CookieSource"] = None) -> Optional[dict]:
    """
    下载自动字幕（vtt），顺带把该视频的简介（description）和发布日期（upload_date，
    形如 "20260915"）一起取回——简介里常有嘉宾名单，供后面做发言人推测用；发布日期
    给播客/访谈类节目的文件名当前缀用。都不用再多打一次请求。
    返回 {"lang":, "path":, "description":, "upload_date":, "kind": "manual"/"auto"}，
    找不到字幕则返回 None；传了 status 的话，失败原因写进 status["reason"]：
    "rate_limited"（YouTube 限流）/ "no_subtitles"（列表里就没有能用的字幕）/ "failed"。
    cookies：YouTube 登录状态从哪来（见 CookieSource）；不传时按设置（youtube_cookie_opts）。
    """
    if status is None:
        status = {}
    # video_id 会拼进 yt-dlp 的链接和缓存文件名；任务参数里的 entries 是页面发来的，
    # 带 / ? & 的一律不认
    url = _safe_video_url(video_id)
    if not url:
        return None
    os.makedirs(out_dir, exist_ok=True)
    # 本地缓存里已经有这个视频的字幕文件，就不用再问 YouTube 要一遍
    # （字幕内容不会变，重跑/补生成时这一步经常是纯浪费的重复请求）。
    # 这个分支没有真的请求 yt-dlp，description/upload_date 从当初下载时顺手存的
    # {id}.meta.json 里取——不然重试时笔记的文件名就丢了日期前缀。
    meta_path = os.path.join(out_dir, f"{video_id}.meta.json")
    try:
        with open(meta_path, encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    # 上次挑中的轨道记在 meta 里（en-orig、en-US 这种不在 lang_prefs 里的也能命中缓存）——
    # 但只在它和这次要的语言是同一种时才算命中：用户把字幕语言从 zh 改成 en 重跑，
    # 不能还拿上次的 zh 字幕糊弄过去
    wanted = {str(p).split("-")[0].lower() for p in lang_prefs}
    track = meta.get("track") or ""
    cached = ([track] if track and track.split("-")[0].lower() in wanted else []) + list(lang_prefs)
    for lang in cached:
        p = os.path.join(out_dir, f"{video_id}.{lang}.vtt")
        if os.path.exists(p) and os.path.getsize(p) > 0:
            return {"lang": lang, "path": p, "description": meta.get("description") or "",
                    "upload_date": meta.get("upload_date") or "", "timestamp": meta.get("timestamp"),
                    "title": meta.get("title") or "",
                    "kind": (meta.get("kind") or "auto") if lang == meta.get("track") else "auto"}

    def found(lang: str, path: str) -> dict:
        atomic.write_json(meta_path, {"description": description, "upload_date": upload_date, "timestamp": stamp,
                                      "title": video_title, "track": lang, "kind": kind})
        return {"lang": lang, "path": path, "description": description, "upload_date": upload_date,
                "timestamp": stamp, "title": video_title, "kind": kind}

    quiet = {"quiet": True, "no_warnings": True, "noprogress": True}
    # 先只拿信息、不下字幕，挑好轨道再只下那一条（见 _pick_subtitle_track）。
    # 这一步失败（比如网络抖动）就退回老办法：把 lang_prefs 整个交给 yt-dlp。
    description = ""
    upload_date = ""
    stamp = None   # 发布的时刻（秒）：yt-dlp 的 release_timestamp（首播）或 timestamp（上传），没有就只有 upload_date 那天
    video_title = ""
    langs, kind, write_manual, write_auto = list(lang_prefs), "auto", True, True

    blocked = []

    def list_info() -> dict:
        try:
            with _ydl({"skip_download": True, "ignore_no_formats_error": True, **quiet}, cookies) as ydl:
                return ydl.extract_info(url, download=False) or {}
        except Exception as e:  # noqa: BLE001
            if is_youtube_bot_check(str(e)):
                blocked.append("bot_check")
            elif is_youtube_cookie_error(str(e)):
                blocked.append("cookie_error")
            return {}

    cookies_were_on = youtube_cookies_active()
    listing = list_info()
    if blocked == ["bot_check"] and not cookies_were_on and youtube_cookies_active():
        # 刚被拦、登录状态刚启用：带上登录状态马上再问一次
        blocked.clear()
        listing = list_info()
    if blocked:
        # YouTube 要求"验证不是机器人"（整个网络被暂时拦了）或者读不了浏览器的登录状态：
        # 再试几遍、换下一集都一样，直接报
        status["reason"] = blocked[0]
        return None
    if listing.get("id") and not (listing.get("subtitles") or listing.get("automatic_captions")):
        # 视频信息拿到了、字幕列表却是空的：YouTube 偶尔会这样回一次，过一会儿再问就有了，再确认一遍
        time.sleep(SUBTITLE_RELIST_WAIT)
        listing = list_info() or listing
    description = listing.get("description") or ""
    upload_date = listing.get("upload_date") or ""
    stamp = video_timestamp(listing)
    video_title = status["title"] = listing.get("title") or ""
    if listing.get("subtitles") or listing.get("automatic_captions"):
        picked = _pick_subtitle_track(listing, lang_prefs)
        if not picked:
            status["reason"] = "no_subtitles"
            return None
        track, kind = picked
        langs, write_manual, write_auto = [track], kind == "manual", kind == "auto"
    elif listing.get("id"):
        # 视频信息正常拿到了，字幕列表却是空的：这个视频就是没有字幕，不用再下四遍。
        # 刚上传几天的视频例外——YouTube 的自动字幕要过几小时到一两天才生成，是"还没有"不是"没有"。
        # 短视频（Shorts、十几秒的宣传片）不等：多半没有人声，YouTube 可能一直不生成字幕，
        # 等着只会每次检查都列出来再失败一遍；直接按没有字幕走（交给语音识别）
        status["upload_date"] = upload_date
        pending = _uploaded_recently(upload_date) and not _is_short_duration(listing.get("duration"))
        status["reason"] = "captions_pending" if pending else "no_subtitles"
        return None

    ydl_opts = {
        "skip_download": True,
        "ignore_no_formats_error": True,
        "writeautomaticsub": write_auto,
        "writesubtitles": write_manual,
        "subtitleslangs": langs,
        "subtitlesformat": "vtt",
        "outtmpl": os.path.join(out_dir, "%(id)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
    }

    # YouTube 的字幕接口偶尔会瞬时失败/被限流（连续给一整场大会的十几个视频要字幕
    # 时最容易触发 HTTP 429）——429 跟"这个视频真的没字幕"长得不一样：真没字幕时
    # yt-dlp 正常返回、只是没写出文件；429 会抛 DownloadError。这里特意不吞掉异常
    # （ignoreerrors=False，自己 try/except），才分得清"该多等一会儿重试"还是"这
    # 条大概率是真没字幕"——统一按 3 秒退避重试的话，429 基本等不过去，会被误判
    # 成"未找到可用的自动字幕"。
    attempts = 4
    for attempt in range(attempts):
        rate_limited = False
        try:
            with _ydl(ydl_opts, cookies) as ydl:
                info = ydl.extract_info(url, download=True) or {}
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if is_youtube_bot_check(msg) or is_youtube_cookie_error(msg):
                status["reason"] = "bot_check" if is_youtube_bot_check(msg) else "cookie_error"
                return None
            rate_limited = "429" in msg or "Too Many Requests" in msg
            info = {}
        description = info.get("description") or description
        upload_date = info.get("upload_date") or upload_date
        stamp = video_timestamp(info) or stamp

        for lang in langs:
            p = os.path.join(out_dir, f"{video_id}.{lang}.vtt")
            if os.path.exists(p):
                return found(lang, p)
        # yt-dlp 有时会返回带地区后缀的语言代码（如 en-US），兜底模糊匹配一次
        matches = sorted(glob.glob(os.path.join(out_dir, f"{video_id}.*.vtt")))
        if matches:
            m = re.search(rf"{re.escape(video_id)}\.([\w-]+)\.vtt$", matches[0])
            lang = m.group(1) if m else "unknown"
            return found(lang, matches[0])

        if attempt < attempts - 1:
            time.sleep(20 if rate_limited else 3)
    status["reason"] = "rate_limited" if rate_limited else "failed"
    return None


def video_timestamp(info: dict) -> Optional[float]:
    """yt-dlp 给的视频发布时刻（秒）：首播的 release_timestamp 优先，其次上传的 timestamp；都没有返回 None。"""
    for key in ("release_timestamp", "timestamp"):
        v = (info or {}).get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            return float(v)
    return None


def stamp_video_publish(entry: dict, info: dict) -> bool:
    """把视频的发布时间记进条目（publish_date + publish_at）：有时刻记时刻，没有就记 upload_date 那天。记了返回 True。"""
    at = doctime.from_epoch(video_timestamp(info)) if video_timestamp(info) else None
    if at is not None:
        doctime.stamp_entry(entry, at)
        return True
    day = doctime.parse(info.get("upload_date"))
    if day is not None:
        doctime.stamp_entry(entry, day)
        return True
    return False


# 字幕列表空着时，隔 10 秒再问一次 YouTube：躲过偶发的空列表和轻度限流；真没字幕的视频批量跑时每集多等这么久，不宜再长
SUBTITLE_RELIST_WAIT = 10
# 上传多少天以内的视频，没字幕算"自动字幕还没生成"
CAPTIONS_PENDING_DAYS = 7


def _is_short_duration(duration) -> bool:
    """不超过 SHORT_VIDEO_SECONDS 的短视频（同 tracking.is_short_video 按时长的那一半）。时长不知道的不算。"""
    try:
        return 0 < float(duration or 0) <= SHORT_VIDEO_SECONDS
    except (TypeError, ValueError):
        return False


def _uploaded_recently(upload_date: str, today=None) -> bool:
    try:
        d = datetime.strptime(upload_date or "", "%Y%m%d").date()
    except ValueError:
        return False
    return ((today or datetime.now().date()) - d).days <= CAPTIONS_PENDING_DAYS


# 整个服务里同一时间最多几个 YouTube 请求、相邻两个请求最少隔几秒。几个节目同时更新、
# 一次检查几十个订阅时，请求全挤在一起最容易被 YouTube 判成机器人、整个网络被拦几个小时；
# 这里统一排队放慢，比每个调用的地方各自限流可靠。
YOUTUBE_MAX_CONCURRENT = 1
YOUTUBE_MIN_INTERVAL = 5.0
YOUTUBE_RATE_LIMIT_COOLDOWN = 60.0
YOUTUBE_MAX_COOLDOWN = 300.0
_YT_GATE = threading.BoundedSemaphore(YOUTUBE_MAX_CONCURRENT)
_YT_PACE_LOCK = threading.Lock()
_yt_last_start = [0.0]
_yt_last_finish = [0.0]
_yt_cooldown_until = [0.0]
_yt_rate_limit_streak = [0]
# 浏览器 cookies 读不读得到：{浏览器: (检查时间, 错误信息或空串)}。读不到（没授权、浏览器没装）
# 就不带 cookies 照常请求——cookies 只是锦上添花，不能因为它让整个 YouTube 都用不了。隔一阵再试
_COOKIE_CHECK: dict[str, tuple[float, str]] = {}
COOKIE_RECHECK_SECONDS = 600


def youtube_cookie_problem(browser: str) -> str:
    """这个浏览器的 cookies 读不读得到；读得到返回空串，读不到返回原因（结果缓存一阵）。"""
    now = time.monotonic()
    cached = _COOKIE_CHECK.get(browser)
    if cached and now - cached[0] < COOKIE_RECHECK_SECONDS:
        return cached[1]
    try:
        yt_dlp.cookies.extract_cookies_from_browser(browser)
        problem = ""
    except Exception as e:  # noqa: BLE001
        problem = str(e)[:300] or e.__class__.__name__
        print(f"⚠️ 读不到 {browser} 浏览器里的 YouTube 登录状态，先不带登录状态访问 YouTube：{problem}",
              file=sys.stderr)
    _COOKIE_CHECK[browser] = (now, problem)
    return problem


# 登录状态只在 YouTube 要求"验证不是机器人"之后的一阵子里带上。平时不带：实测（yt-dlp 2026.07.04，
# 2026-10-30）带着登录状态时 YouTube 返回的字幕列表几乎是空的（同一视频不带 182 条自动字幕、
# 带上 0 条），一直带着反而整场大会都"没有字幕"。升到 2026.10.26 后带不带结果一样了，仍保持
# 平时不带：账号 cookies 拿去批量抓取有被 YouTube 风控的风险，只在被拦时才借用。
COOKIE_FALLBACK_SECONDS = 3600
_yt_cookies_until = [0.0]


@dataclass(frozen=True)
class CookieSource:
    """调用方自己给的 YouTube 登录状态来源。file：导出的 cookies.txt 路径；browser：借用哪个浏览器。
    两项都空（NO_COOKIES）就是「不用登录状态」。传了它就只按它来，不读设置。"""
    file: str = ""
    browser: str = ""


NO_COOKIES = CookieSource()


def youtube_cookie_opts(source: Optional[CookieSource] = None) -> dict:
    """能用的登录状态对应的 yt-dlp 参数：导出的 cookies 文件优先，其次设置里选的浏览器；都没有返回 {}。
    source 不传（None）时读设置，跟以前一样；传了就只看它（NO_COOKIES 返回 {}），不读设置。"""
    if source is not None:
        if source.file:
            return {"cookiefile": source.file}
        if source.browser and not youtube_cookie_problem(source.browser):
            return {"cookiesfrombrowser": (source.browser,)}
        return {}
    cookie_file, _problem = core_settings.youtube_cookies_file()
    if cookie_file:
        return {"cookiefile": cookie_file}
    browser = core_settings.get("youtube.cookies_browser") or ""
    if browser and not youtube_cookie_problem(browser):
        return {"cookiesfrombrowser": (browser,)}
    return {}


def youtube_cookies_active() -> bool:
    return time.monotonic() < _yt_cookies_until[0]


@contextlib.contextmanager
def _youtube_dl(opts: dict, cookies: Optional[CookieSource] = None):
    """所有访问 YouTube 的地方都从这里建 YoutubeDL（用法同 `with yt_dlp.YoutubeDL(opts) as ydl`）：
    - 全局排队：同时最多 YOUTUBE_MAX_CONCURRENT 个，两次开始之间至少隔 YOUTUBE_MIN_INTERVAL 秒；
    - YouTube 要求"验证不是机器人"之后的一阵子里，借用导出的 cookies 文件或设置里选的浏览器的
      登录状态（见 youtube_cookie_opts）；平时不带，带了字幕列表会变空。
    cookies：调用方给的登录状态来源（见 CookieSource）；不传时按设置。"""
    if youtube_cookies_active():
        opts = {**opts, **youtube_cookie_opts(cookies)}
    # 此锁覆盖完整的 extract_info / 字幕下载生命周期；所有会议、播客、语言探测、
    # 列表发现共用一个实例。模型处理不占锁。
    with _YT_GATE:
        with _YT_PACE_LOCK:
            now = time.monotonic()
            wait = max(_yt_last_finish[0] + YOUTUBE_MIN_INTERVAL, _yt_cooldown_until[0]) - now
            if wait > 0:
                time.sleep(wait)
            _yt_last_start[0] = time.monotonic()
        try:
            with yt_dlp.YoutubeDL({**opts, "concurrent_fragment_downloads": 1}) as ydl:
                yield ydl
        except Exception as e:
            msg = str(e)
            if is_youtube_bot_check(msg) and youtube_cookie_opts(cookies):
                # 被要求"验证不是机器人"：接下来一阵子带上登录状态再访问
                _yt_cookies_until[0] = time.monotonic() + COOKIE_FALLBACK_SECONDS
            if "429" in msg or "too many requests" in msg.lower() or is_youtube_bot_check(msg):
                with _YT_PACE_LOCK:
                    _yt_rate_limit_streak[0] = min(_yt_rate_limit_streak[0] + 1, 4)
                    cooldown = min(YOUTUBE_MAX_COOLDOWN,
                                   YOUTUBE_RATE_LIMIT_COOLDOWN * 2 ** (_yt_rate_limit_streak[0] - 1))
                    _yt_cooldown_until[0] = max(_yt_cooldown_until[0], time.monotonic() + cooldown)
            raise
        else:
            # 一次成功的抓取后恢复初始冷却长度。
            _yt_rate_limit_streak[0] = 0
        finally:
            _yt_last_finish[0] = time.monotonic()


def _ydl(opts: dict, cookies: Optional[CookieSource]):
    """调 _youtube_dl。没给 cookies 时只传 opts，跟以前的调用一模一样（测试里换掉的 _youtube_dl 只收 opts）。"""
    if cookies is None:
        return _youtube_dl(opts)
    return _youtube_dl(opts, cookies=cookies)


def is_youtube_cookie_error(msg: str) -> bool:
    """读浏览器 cookies 失败（浏览器没装、钥匙串没授权、数据库被锁）。"""
    low = msg.lower()
    return "cookie" in low and any(k in low for k in ("database", "decrypt", "keyring", "keychain",
                                                       "could not find", "permission"))


def is_youtube_bot_check(msg: str) -> bool:
    """YouTube 的"请登录以确认你不是机器人"：同一网络短时间请求太多被暂时拦下，跟视频本身无关。"""
    return "not a bot" in msg or "Sign in to confirm" in msg


YOUTUBE_BOT_CHECK_MESSAGE = ("YouTube 暂时要求验证「不是机器人」（同一网络短时间内请求太多，被临时拦下了），"
                             "跟视频本身无关；通常几个小时后自己解除，到时再重试。经常遇到的话，可以在设置页"
                             "让程序借用浏览器里 YouTube 的登录状态")
YOUTUBE_COOKIE_ERROR_MESSAGE = ("读取浏览器里 YouTube 的登录状态失败（浏览器没装、钥匙串没允许访问、或浏览器正开着锁住了"
                                "数据库）；到设置页换一个浏览器，或者选「不借用」")


def subtitle_error_message(reason: str, upload_date: str = "") -> str:
    if reason == "bot_check":
        return YOUTUBE_BOT_CHECK_MESSAGE
    if reason == "cookie_error":
        return YOUTUBE_COOKIE_ERROR_MESSAGE
    if reason == "captions_pending":
        day = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:]}" if len(upload_date) == 8 else "最近"
        return (f"YouTube 还没给这个视频生成自动字幕（{day} 才上传，一般要几小时到一两天）；"
                "这一集没记成已处理，过段时间再检查新单集会重新列出来")
    if reason == "rate_limited":
        return ("YouTube 暂时限制了字幕下载（HTTP 429，同一网络短时间内请求太多），"
                "不是视频没字幕；过几个小时再重试")
    if reason == "no_subtitles":
        return "这个视频没有可用的字幕（上传者没传、YouTube 也没生成自动字幕）"
    return "未能下载到字幕（该视频可能未生成字幕，或网络出错）"



def _given(**kwargs) -> dict:
    """只留不是 None 的参数：没给新参数时，调用跟以前一模一样（测试里换掉的函数不一定收这些参数）。"""
    return {k: v for k, v in kwargs.items() if v is not None}


def _carry_asr_source(entry: dict, sub: dict) -> None:
    """把这份语音识别转写实际用的后端和模型挂到 entry，渲染「字幕来源」时用。"""
    if sub.get("kind") == "asr":
        entry["asr_backend"] = sub.get("asr_backend") or local_asr.LEGACY_LOCAL_BACKEND
        entry["asr_model"] = sub.get("asr_model") or ""


_ASR_NOTE_RE = re.compile(r"字幕来源：YouTube 上没有字幕，下载音频后(用语音识别服务识别|用云端语音识别)（([^，）]*)")


def _asr_source_from_note(entry: dict, content: str) -> None:
    """复用已有转写稿时，从原来的「字幕来源」行还原后端，避免用现在的设置改写它。"""
    m = _ASR_NOTE_RE.search(content)
    if not m:
        entry["asr_backend"], entry["asr_model"] = local_asr.LEGACY_LOCAL_BACKEND, ""
        return
    entry["asr_backend"] = "asr_server" if m.group(1) == "用语音识别服务识别" else "openai_audio"
    entry["asr_model"] = "" if m.group(2) == "未注明模型" else m.group(2)


def transcribe_without_captions(entry: dict, cache_dir: str, report: Optional[Callable[..., None]] = None,
                                stop_flag: Optional[Callable[[], bool]] = None,
                                why: str = "YouTube 上没有字幕", *, asr_config=None,
                                cookies: Optional[CookieSource] = None) -> tuple[Optional[dict], str]:
    """YouTube 上确实没有字幕（或字幕不完整）时，下载音频交给语音识别服务（见 local_asr、asr_backends）。
    设置里没选识别服务时不识别，返回 (None, 原因)，调用方把这一条留在「等转写」。
    返回 (和 download_subtitle 一样的 dict 或 None, 失败原因)。用户停止时抛 Stopped。
    asr_config：调用方给的 asr_backends.ASRConfig，传了就不读设置和钥匙；cookies：下载音频时的登录状态来源。
    两个都不传时跟以前一样按设置走。"""
    video_id = entry.get("id") or ""
    hit = local_asr.cached(video_id, cache_dir)
    if hit:
        return hit, ""
    url = _safe_video_url(video_id)
    if not url:
        return None, "视频链接不合法"
    problem = local_asr.unavailable_reason() if asr_config is None else local_asr.unavailable_reason(asr_config)
    if problem:
        return None, problem
    if report:
        method, tag = local_asr.active_source() if asr_config is None else local_asr.active_source(asr_config)
        report(log=f"  {why}，改用{method}（{tag}，几分钟）："
                   f"{entry.get('title') or video_id}")
    youtube_dl = _youtube_dl
    if cookies is not None:
        def youtube_dl(opts: dict):
            return _ydl(opts, cookies)
    try:
        got = local_asr.transcribe(video_id, url, cache_dir, youtube_dl=youtube_dl,
                                   title=entry.get("title") or "", stop_flag=stop_flag,
                                   **_given(asr_config=asr_config))
    except Stopped:
        raise
    except RuntimeError as e:
        return None, str(e)
    if report and got.get("dropped_echo_cues"):
        report(log=f"  已删掉 {got['dropped_echo_cues']} 条识别模型在无人讲话处念出的提示词")
    return got, ""

# 字幕完整性校验：拿视频时长（列表里就有）和字幕最后一段的时间比。字幕只覆盖了
# 前面一截（下载中断、自动字幕只生成了一部分、识别半路出错）时不该照常出小结，
# 否则会得到一份看着正常、其实只讲了开头几分钟的笔记。片尾音乐、致谢之类没有字幕
# 很正常，所以缺得超过 2 分钟、并且超过总长两成才算不完整；2 分钟以内的短视频不查。
_COVERAGE_MIN_DURATION = 120
_COVERAGE_MAX_MISSING_SECONDS = 120
_COVERAGE_MAX_MISSING_RATIO = 0.2


def _fmt_minutes(seconds: float) -> str:
    seconds = int(round(seconds))
    return f"{seconds // 60} 分 {seconds % 60:02d} 秒" if seconds >= 60 else f"{seconds} 秒"


def subtitle_coverage_problem(paragraphs: list, duration) -> str:
    """字幕明显没覆盖完整个视频时返回一句说明，完整或无从判断时返回空串。"""
    try:
        duration = float(duration or 0)
    except (TypeError, ValueError):
        return ""
    if duration < _COVERAGE_MIN_DURATION:
        return ""
    last = max((float(t or 0) for t, _ in paragraphs), default=0.0)
    missing = duration - last
    if missing > _COVERAGE_MAX_MISSING_SECONDS and missing > duration * _COVERAGE_MAX_MISSING_RATIO:
        return f"字幕只到 {_fmt_minutes(last)}，视频长 {_fmt_minutes(duration)}"
    return ""


_TAG_RE = re.compile(r"<[^>]+>")
_TIME_LINE_RE = re.compile(
    r"\s*(?:(\d{2,}):)?(\d{2}):(\d{2})\.(\d{3})"
    r"\s*-->\s*(?:\d{2,}:)?\d{2}:\d{2}\.\d{3}(?=\s|$)"
)


def _vtt_time_to_seconds(h, m, s, ms) -> float:
    return int(h or 0) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def _parse_vtt_cues(path: str) -> list[tuple[float, list[str]]]:
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()

    cues = []
    i, n = 0, len(lines)
    while i < n and "-->" not in lines[i]:
        i += 1
    while i < n:
        line = lines[i]
        m = _TIME_LINE_RE.match(line)
        if m:
            start = _vtt_time_to_seconds(*m.groups())
            i += 1
            text_lines = []
            # 只有真正的空行（0 个字符）才是 VTT 里两个 cue 之间的分隔符；
            # 一行只有空格字符也是合法的 cue 内容（YouTube 自动字幕里常见），
            # 不能当成分隔符提前截断，否则会把这类 cue 的正文整段丢掉。
            while i < n and lines[i] != "":
                text_lines.append(lines[i])
                i += 1
            cues.append((start, text_lines))
        i += 1
    return cues


_SPEAKER_CHANGE_RE = re.compile(r"^\s*>>\s*")
_CJK_CHAR = re.compile("[\u3400-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]")


def _clean_cue_text(text_lines: list[str]) -> tuple[str, bool]:
    """返回 (清洗后的文本, 是否带有说话人切换标记)。
    YouTube 自动字幕会用行首的 ">>"（HTML 转义后是 "&gt;&gt;"）标记发言人切换，
    这里解码 HTML 实体、去掉格式标签，并把 ">>" 标记摘出来单独返回，
    而不是把 "&gt;&gt;" 这种没解码的乱码留在最终文字记录里。
    """
    joined = " ".join(text_lines)
    joined = _TAG_RE.sub("", joined)
    joined = html.unescape(joined)
    joined = re.sub(r"\s+", " ", joined).strip()
    is_speaker_change = bool(_SPEAKER_CHANGE_RE.match(joined))
    joined = _SPEAKER_CHANGE_RE.sub("", joined).strip()
    return joined, is_speaker_change


def vtt_to_paragraphs(path: str, max_chars: int = 480, gap_seconds: float = 4.0) -> list[tuple[float, str]]:
    """
    YouTube 自动字幕用的是"两行滚动窗口"：每个 cue 最多显示两行文字，
    上一个 cue 里较新的那行会原样出现在下一个 cue 的第一行（已稳定、不再变化），
    第二行才是新滚入的文字。逐行比较、跳过与"上一条保留下来的行"完全相同的行，
    就能还原出无重复的完整文字流，再按时间间隔/长度重新分段。
    字幕里如果带有 ">>" 说话人切换标记，也在这里强制断一个新段落，
    这样多人对话（Panel/Fireside Chat）不会被揉进同一段里。
    """
    cues = _parse_vtt_cues(path)
    segments: list[tuple[float, str, bool]] = []
    last_line = None
    for start, raw_lines in cues:
        for raw_line in raw_lines:
            line, speaker_change = _clean_cue_text([raw_line])
            if not line or line == last_line:
                continue
            segments.append((start, line, speaker_change))
            last_line = line

    if not segments:
        return []

    def join(parts: list[str]) -> str:
        # 中文字幕的两条之间不能插空格（"应 用"），中西文、西文之间照常用空格
        out = parts[0]
        for part in parts[1:]:
            out += part if _CJK_CHAR.match(out[-1:]) and _CJK_CHAR.match(part[:1]) else " " + part
        return out

    paragraphs: list[tuple[float, str]] = []
    cur_start = segments[0][0]
    cur_parts: list[str] = []
    cur_len = 0
    last_start = None
    for start, text, speaker_change in segments:
        if cur_parts and (
            speaker_change
            or (last_start is not None and start - last_start > gap_seconds)
            or cur_len > max_chars
        ):
            paragraphs.append((cur_start, join(cur_parts)))
            cur_start = start
            cur_parts = []
            cur_len = 0
        cur_parts.append(text)
        cur_len += len(text) + 1
        last_start = start
    if cur_parts:
        paragraphs.append((cur_start, join(cur_parts)))
    return paragraphs


def format_timestamp(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def format_duration(seconds: float) -> str:
    return format_timestamp(seconds)


_PUBLISH_DATE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")


def format_publish_date(date_str: str) -> str:
    """把 "20260915" 这种 YYYYMMDD 格式转成人读的 "2026-09-15"；格式不对就原样返回。"""
    m = _PUBLISH_DATE_RE.match(date_str or "")
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else date_str


_MD_DURATION_LINE_RE = re.compile(r"^- 时长：约\s*\S+\s*$", re.MULTILINE)


def _ensure_publish_date_line(content: str, date_str: str) -> str:
    """给已经生成好的旧文档补一行「发布时间」（插在「时长」那行后面）；
    已经有这行了（新写法或旧的「播出时间」）就不重复插入，方便重复调用（幂等）。"""
    if doctime.PUBLISHED_LINE.search(content):
        return content
    m = _MD_DURATION_LINE_RE.search(content)
    when = doctime.parse(date_str)
    if not m or when is None:
        return content
    insert_at = m.end()
    return content[:insert_at] + "\n" + doctime.lines(when, None)[0] + content[insert_at:]


def entry_time_lines(entry: dict, processed_at: str = "") -> list[str]:
    """文字记录、整理稿开头的「发布时间」「收录时间」两行（core/doctime.py）。
    收录时间取条目里的 captured_at；没有时老条目用处理记录的 updated_at（processed_at）那天——它是最后一次处理的
    本地时间、不是收进来的那一刻，只写日期、不记回条目；都没有（新收的）就是现在，并记回条目（跟着存进处理记录，以后重写这篇不变）。
    publish_guessed：手机上源里没给日期、publish_date 是处理那天，只用来起文件名，不当发表时间写。"""
    captured = doctime.parse(entry.get("captured_at"))
    if not isinstance(captured, datetime):
        old = doctime.parse_local(processed_at)
        if old is not None:
            captured = old.date()
        else:
            captured = doctime.now()
            entry["captured_at"] = doctime.iso(captured)
    published = None if entry.get("publish_guessed") else doctime.entry_published(entry)
    return doctime.lines(published, captured)


def _append_time_param(url: str, seconds: float) -> str:
    """给链接加上跳转到指定时间点的参数——YouTube watch 链接（已经带 ?v=）用 "&"，
    没有查询串的链接（比如播客文章页面）用 "?"，避免拼出 "...&t=30s" 这种不合法的写法。
    """
    if not url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}t={int(seconds)}s"


# --------------------------------------------------------------------------
# 摘要后端：实现已移到 core/llm.py（与洞察分析共用同一份）。这里保留原来的
# 名字和默认参数，pipeline / server 里的调用点一行都不用改。
#
# core.llm.complete() 的默认 max_tokens/timeout 比这里大（4000/600），但本文件里
# 不显式传参的调用点（发言人标注、逐议题小结）一直是按 2000/300 跑的——下面这个
# 包装保持原值，免得在"只搬代码"的这一步里顺手改掉了产出长度和成本。
# --------------------------------------------------------------------------

from core.llm import (  # noqa: E402
    LLMError as SummarizeError,
    Stopped,
    list_ollama_models,
    strip_think,
    DEFAULT_OLLAMA_HOST,
    OPENROUTER_API_BASE,
)
from core.llm import complete as _complete  # noqa: E402


def summarize(prompt: str, backend: str, *, api_key: str = "", model: str = "",
              api_base: str = "", max_tokens: int = 2000, timeout: int = 300,
              stop_flag=None) -> str:
    return _complete(prompt, backend, api_key=api_key, model=model, api_base=api_base,
                     max_tokens=max_tokens, timeout=timeout, stop_flag=stop_flag)

# 单篇议题喂给 LLM（小结/演讲稿）的文字记录最多读多少字符；0 表示不限制。超长播客
# （两三个小时的对谈很常见）如果不限制，一次调用的输入 token 会很可观，且大部分模型
# 也有上下文长度限制。超过这个上限时只截断喂给模型的这份输入，保存到 transcripts/
# 目录的原始文字记录不受影响、永远是完整的；截断发生时会在议题小结/演讲稿末尾注明，
# 不会悄悄发生。
DEFAULT_MAX_TRANSCRIPT_CHARS = 120000


_LLM_CACHE_VERSION = "v1"


def llm_cache_dir(out_dir: str) -> str:
    """LLM 结果缓存放在输出目录下，和字幕缓存做邻居：跟着产物一起搬，整个输出目录
    挪到别处也不会丢缓存（manifest 存的同样是相对路径）。"""
    return os.path.join(out_dir, ".cache", "llm")


def _cached_summarize(prompt: str, backend: str, *, api_key: str = "", model: str = "",
                      api_base: str = "", max_tokens: int = 2000, timeout: int = 300,
                      cache_dir: str = "", force: bool = False, stop_flag=None) -> str:
    """带缓存的 summarize；cache_dir 为空就退化成直接调用，保持老行为。

    键 = 提示词全文的哈希 + 后端 + 模型 + 输出上限。这里可以直接哈希提示词，是因为
    会议整理的提示词里没有会无谓变化的成分（不像洞察分析的提示词带着笔记
    路径和本次选择里的序号）：同一个议题、同一套设置，拼出来的提示词逐字相同。
    换模型、改篇幅档位、改截断上限都会让键变化，该重算的照样重算。

    这层缓存原本完全不存在——重试失败项、补生成演讲稿、换个模型重跑总结，之前都会
    把已经算过的东西整份重算一遍。

    force=True 时跳过缓存读取、强制真正调用一次模型（结果还是会写回缓存，供下次用）。
    给"主题总结/聚焦总结"的"重新生成一遍"用——选择没变、内容也没变时，提示词逐字
    相同，普通走一遍生成流程只会命中缓存拿回一模一样的旧文本，用户会觉得"重新生成
    根本没用"。这个选项存在的意义就是让用户能真正拿到模型的一次新输出，所以不能
    走缓存。
    """
    def call() -> str:
        return summarize(prompt, backend, api_key=api_key, model=model, api_base=api_base,
                         max_tokens=max_tokens, timeout=timeout, stop_flag=stop_flag)

    if not cache_dir:
        return call()
    key = _digest.cache_key(_LLM_CACHE_VERSION, backend, model or "-", str(max_tokens),
                            _digest.content_hash(prompt))
    text, hit = _digest.cached_call(key, call, cache_dir=cache_dir, use_cache=not force)
    # 修好 strip_think 之前写进缓存的输出可能还带着思考过程，读缓存时也剥一遍；
    # 剥完什么都不剩（那次只有思考）就当没缓存，真调一次
    text = strip_think(text)
    if hit and not text:
        text, _hit = _digest.cached_call(key, call, cache_dir=cache_dir, use_cache=False)
    return text


def _cap_transcript(text: str, max_chars: int) -> str:
    return text[:max_chars] if max_chars and len(text) > max_chars else text


PER_TOPIC_ROLE_CONTEXT = {
    "summit": "你是技术峰会内容编辑。下面是一场峰会中单个议题（演讲/圆桌/工作坊）的自动语音转写文字记录，可能包含少量识别错误，请结合上下文合理理解。",
    "series": "你是播客/视频节目内容编辑。下面是该节目其中一期内容（访谈/对谈/独白等）的自动语音转写文字记录，可能包含少量识别错误，请结合上下文合理理解。",
}

PER_TOPIC_LENGTH_INSTRUCTIONS = {
    "short": (
        "- <要点1：核心方法或观点，一句话>\n"
        "- <要点2：最关键的数据、案例或产品名（如有，保留英文原名），一句话，非必要可省略>\n"
        "只写 2-3 条要点，每条一句话，不要展开分析。"
    ),
    "medium": (
        "- <要点1：背景/问题>\n"
        "- <要点2：核心方法或观点>\n"
        "- <要点3：关键数据、案例或产品名（如有，保留英文原名）>\n"
        "- <要点4，如有必要>\n"
        "- <要点5，如有必要>\n"
        "写 3-5 条要点，每条一句话即可，不用展开。"
    ),
    "long": (
        "- <要点1：背景/问题，用1-2句话说明>\n"
        "- <要点2：核心方法或观点，用1-2句话说明>\n"
        "- <要点3：关键数据、案例或产品名（如有，保留英文原名），用1-2句话说明>\n"
        "- <要点4~8，如有必要，同样每条用1-2句话展开>\n"
        "写 5-8 条要点，每条用1-2句话具体展开说明（不要只写一句话标题），信息量要明显多于简洁/标准版本。"
    ),
}

# 小结的写法：模型容易写成「节目开篇指出……」「节目用 1917 年的研究说明……」「演讲提到……」这种
# 以节目/演讲为主语的转述腔，一条条读下来很碍眼（2026-11 用户指出）。要求直接说内容，交代来源时写人名。
SUMMARY_VOICE_RULE = (
    "写法：直接陈述内容和观点本身；需要交代是谁说的，就写说话人的名字（如「Huberman 认为」「索金解释」）。"
    "不要用「节目指出」「节目开篇提到」「节目用某研究说明」「本期强调」「演讲提到」「视频介绍」这类以节目、本期、"
    "演讲、视频为主语的转述口吻，也不要写「本文未核实」之类的编者按。"
)

PER_TOPIC_PROMPT = """{role_context}

议题标题：{title}
大约时长：{duration}

请用中文输出，严格按以下格式（不要输出多余的开场白或解释）：
""" + SUMMARY_VOICE_RULE + """

TLDR: <一句话核心结论，不超过40字，不要markdown>
{length_instruction}

文字记录：
\"\"\"
{transcript}
\"\"\"
"""

# ---- 节目（series）的单集小结：篇幅跟着时长走，分段带时间戳 ----
# 半小时以内的短节目 3-5 条要点就够；一个半小时的圆桌往往一期谈四五件互不相干的事，
# 挤进 5 条要点只能每件事一句话带过，所以长节目的要点更多、每条更展开。
SERIES_POINTS_TIERS = [
    ("3-5 条，每条一句话", "2-4"),
    ("6-9 条，每条 1-2 句话，写出具体的论据、数据或例子", "3-6"),
    ("10-15 条，每条 2-3 句话展开：具体说了什么、依据是什么（数据/案例/人名/产品名保留原文）、"
     "为什么重要；要覆盖全期所有主要话题，不要只写前半段", "4-8"),
]

SERIES_EPISODE_PROMPT = """{role_context}

单集标题：{title}
时长：{duration}

请用中文输出，严格按下面的格式（不要开场白和解释；各节标题照抄）：{zh_rule}
""" + SUMMARY_VOICE_RULE + """

TLDR: <一句话核心结论，不超过40字，不要markdown>
嘉宾: <出场的主持人和嘉宾，逗号分隔，名字保留原文，看得出身份就在括号里注明；看不出来写"无">
话题: <3-6 个关键话题，逗号分隔，每个 2-8 个字，可以直接当标签用>

### 本期要点
<{points}>

### 分段
<按内容自然分成 {segments} 段。每段一个四级标题 "#### {segment_heading}"，下面 2-4 条要点。>

### 观点与分歧
<多人对谈：谁持什么立场、分歧在哪里，每人一条；单人独白或访谈没有明显分歧，就写主讲人或嘉宾（写名字）的核心主张 2-3 条>

### 值得记下的话
<2-4 句原话，{quote_rule}，句末注明说话人{quote_time}；没有值得引用的就省略这一节（连标题一起）>

### 预测与判断
<对未来的具体预测或可以日后验证的判断，每条注明是谁说的；没有就省略这一节（连标题一起），不要写"没有明确预测">

文字记录{transcript_note}：
\"\"\"
{transcript}
\"\"\"
"""


def series_points_tier(duration_seconds: Optional[float], text: str, summary_length: str) -> int:
    """按时长（没有就按文字量估算）决定单集要点写多细：0 短 / 1 中 / 2 长。
    「小结篇幅」选简洁/详细时在这个基础上降/升一档。"""
    minutes = (duration_seconds or 0) / 60
    if not minutes and text:
        latin = sum(1 for ch in text[:5000] if ch.isascii())
        # 英文口语大约每分钟 900 个字符，中文大约 250 个字
        minutes = len(text) / (900 if latin > 2500 else 250)
    tier = 0 if minutes <= 35 else 1 if minutes <= 75 else 2
    if summary_length == "short":
        tier -= 1
    elif summary_length == "long":
        tier += 1
    return max(0, min(2, tier))


def _fmt_ts(seconds: float) -> str:
    s = int(seconds or 0)
    h, m, sec = s // 3600, (s % 3600) // 60, s % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def build_series_episode_prompt(*, role_context: str, title: str, duration: Optional[float],
                                paragraphs: list[tuple[float, str]], max_chars: int,
                                summary_length: str) -> str:
    plain = "\n".join(t for _, t in paragraphs)
    zh = _cjk_share(plain[:5000]) > 0.5
    has_ts = any((t or 0) > 0 for t, _ in paragraphs)
    # 分段要标时间，就得让模型看见时间戳；文章/官方转写没有时间，就不要求
    text = "\n".join(f"[{_fmt_ts(t)}] {x}" for t, x in paragraphs) if has_ts else plain
    points, segments = SERIES_POINTS_TIERS[series_points_tier(duration, plain, summary_length)]
    return SERIES_EPISODE_PROMPT.format(
        role_context=role_context, title=title, duration=format_duration(duration or 0),
        points=points, segments=segments,
        segment_heading="[这一段开始的时间，照抄文字记录里的时间戳] 段落标题" if has_ts else "段落标题",
        quote_time="和时间 [m:ss]" if has_ts else "",
        # 中文节目整份小结都用中文：嘉宾随口说的英文也译过来。外文节目照旧保留原文引语
        zh_rule="\n（这是中文节目：除了人名、公司名、产品名和业内通用的术语，不要夹英文词句。）" if zh else "",
        quote_rule="用中文写，嘉宾说的是英文就只写中文译文" if zh else "保留原文，非中文的在后面括号里给出中文翻译",
        transcript_note="（每段开头方括号里是时间戳）" if has_ts else "",
        # 时间戳前缀（"[12:34] "）不算进读取上限，不然离上限不远的记录会被悄悄截掉结尾
        transcript=_cap_transcript(text, max_chars + (10 * len(paragraphs) if has_ts and max_chars else 0)),
    )


def parse_series_summary(raw: str) -> dict:
    """单集小结：开头的 TLDR/嘉宾/话题 三行拆成字段，其余是 Markdown 正文。"""
    head = {"TLDR": "", "嘉宾": "", "话题": ""}
    body_lines = []
    in_head = True
    for line in (raw or "").strip().splitlines():
        # 模型有时写成 "**TLDR:** ..." 或 "- 嘉宾：..."，先把这些装饰去掉再认
        clean = line.strip().lstrip("-*#> ").replace("**", "").strip()
        key = re.split(r"[:：]", clean, maxsplit=1)[0].strip().upper() if in_head and re.search(r"[:：]", clean) else ""
        key = {"TLDR": "TLDR", "嘉宾": "嘉宾", "话题": "话题"}.get(key)
        if in_head and key:
            head[key] = re.split(r"[:：]", clean, maxsplit=1)[1].strip()
            continue
        if line.strip():
            in_head = False
        body_lines.append(line)
    def split(v: str) -> list[str]:
        # 括号里的逗号不算分隔（"Jason (Jason Calacanis，主持人)" 是一个人）
        out, buf, depth = [], "", 0
        for ch in v:
            depth += ch in "(（[【"
            depth -= ch in ")）]】" and depth > 0
            if ch in ",，、" and depth == 0:
                out.append(buf)
                buf = ""
            else:
                buf += ch
        out.append(buf)
        return [x.strip() for x in out if x.strip() and x.strip() != "无"]
    body = "\n".join(body_lines).strip()
    first = next((x.lstrip("#-* ").strip() for x in body_lines if x.strip() and not x.lstrip().startswith("#")), "")
    tldr = head["TLDR"] or first[:60]
    return {"tldr": tldr, "body": body or (raw or "").strip(),
            "guests": split(head["嘉宾"]), "topics": split(head["话题"])}


_TS_REF_RE = re.compile(r"\[(\d{1,2}:\d{2}(?::\d{2})?)\](?!\()")


_YT_ID_RE = re.compile(r"(?:youtube\.com/watch\?(?:[^#]*&)?v=|youtu\.be/)([A-Za-z0-9_-]+)")


def linkify_timestamps(text: str, url: str) -> str:
    """小结里的 [12:34] 变成跳到视频那一秒的链接（只对 YouTube 视频；链接按视频 id 重新
    拼，原链接里自带的 t=、#片段、youtu.be 短链都不影响）。"""
    m = _YT_ID_RE.search(url or "")
    if not text or not m:
        return text
    base = f"https://www.youtube.com/watch?v={m.group(1)}"

    def sub(mm):
        parts = [int(x) for x in mm.group(1).split(":")]
        sec = parts[0] * 3600 + parts[1] * 60 + parts[2] if len(parts) == 3 else parts[0] * 60 + parts[1]
        return f"[{mm.group(1)}]({base}&t={sec}s)"
    return _TS_REF_RE.sub(sub, text)


SUMMIT_PROMPT = """你是大会内容主编。以下是「{summit_title}」这场峰会中各议题的标题与小结（共 {count} 个议题）。

请用中文撰写一份内容详尽、篇幅充分的大会总结报告，Markdown 格式，包含以下小节（用 "### " 三级标题，不要用一级或二级标题）。
篇幅要求：整体不少于 3000 字（至少是"精简摘要"篇幅的 3 倍以上），每个小节都要充分展开、有具体分析和例证，
不要写成一句话标题式的流水账罗列。

### 大会概览
4-6段文字，除了主题、规模、议程结构（如分会场/track）之外，还要说明大会的定位、举办背景、
主办方/发起机构的角色，以及从整体议程编排能看出的策展思路。

### 主要趋势与共识
8-15条要点，每条至少用2-3句话展开：具体是什么趋势/共识、有哪些议题或案例支撑它、
背后的原因或对行业的影响是什么，不要只写一句话标题。

### 值得关注的演讲
挑选 8-15 个信息量最大或最具讨论性的议题，每个给出标题 + 至少2-3句话说明具体讲了什么、
为什么值得关注、和其他议题有什么关联或互补。

### 分主题看点
请根据实际议题内容自行归纳自然分组（例如基础设施、机器人、企业应用、安全治理、科研等，
具体分组以内容为准，不要生搬硬套）。每组除了列出代表性议题标题，还要用一段话说明这组议题
共同关心的问题、彼此之间的联系或分歧、以及这组议题反映出的行业动向。

### 主题索引
把上面"分主题看点"里出现的每一组，按下面这种格式**再重复列一遍**（这部分只列组名和议题标题，
不要写分析文字，也不要遗漏任何一组）：

主题：<分组名>
- <议题标题>
- <议题标题>

主题：<下一个分组名>
- <议题标题>

议题标题必须逐字复制自下面"议题列表"里的原文，不要改写、不要缩写、不要加序号或多余符号。

只输出报告正文，不要多余开场白。

议题列表：
{topic_list}
"""

# ---- 节目（series）的节目总结 ----
# 节目是持续更新的：不再每次拿全部期数重写一篇三千字的长文（贵、每次都变、还会越来越
# 长），而是「内容总结 + 长期主线」两块，之后每次更新只把新增的几期并进去。
_SERIES_SUMMARY_SECTIONS = """### 内容总结
{overview_paras} 段：这个节目主要讲什么、常见的主持人/嘉宾和形式、最近一段时间关注的重心。{span_note}写给想快速了解这个节目
的人看——直接说内容，不要评论节目的编排手法或标题风格，不要臆测节目隶属于哪个公司/机构。

### 长期主线
{mainlines} 条被反复讨论的主线，按最近的活跃程度排序。每条用 "#### 主线名"，下面 {mainline_sentences} 句话：这条线在讨论
什么、最近几期有什么新进展或变化（提到具体期数时用它的标题）、各方的主要观点。

### 主题索引
把上面每条长期主线按下面的格式再列一遍（只列主线名和期数标题，不写分析，不漏任何一条）：

主题：<主线名>
- <期数标题>
- <期数标题>

期数标题必须逐字复制自下面"期数标题清单"里的原文，不要改写、缩写、加序号。
"""

SERIES_PROMPT = """你是节目主编。以下是「{summit_title}」这个播客/视频节目各期的标题与一句话小结（共 {count} 期{span_text}，
按播出时间从新到旧；期数太多时只列最近的一部分）。

请用中文输出 Markdown，只包含下面三节（用 "### " 三级标题，不要一级或二级标题），不要开场白：

""" + _SERIES_SUMMARY_SECTIONS + """
期数标题清单（附一句话小结）：
{topic_list}
{details}"""

SERIES_UPDATE_PROMPT = """你是节目主编。下面是「{summit_title}」之前写好的节目总结，以及这次新增的 {count} 期内容
（加上之前的，这个节目一共 {total} 期{span_text}）。

请在原总结的基础上更新，输出完整的新版总结（同样只包含下面三节，用 "### " 三级标题，不要开场白）：
- 内容总结：反映新增内容带来的关注重心变化；没有明显变化就基本保留原文；
- 长期主线：把新增内容归进已有主线并写出新进展；出现新的主线就新增；很久没再提到的可以合并或删掉；
- 主题索引：在原来的分组里加上新增的期数，新主线也要列出。

""" + _SERIES_SUMMARY_SECTIONS + """
原总结：
\"\"\"
{previous}
\"\"\"

这次新增的期数：
{new_items}

期数标题清单：
{topic_list}
"""

TOPIC_SUMMARY_PROMPT = """你是内容编辑。以下是「{summit_title}」里「{theme_name}」这个主题下几个{unit}的标题与小结（共 {count} 个）。

请用中文撰写一份围绕这个主题的综合总结，要写得充分详尽、信息量大，不要写成蜻蜓点水的摘要。Markdown 格式，包含以下小节（用 "### " 三级标题，不要用一级或二级标题）：

### 主题综述
8-12段文字，展开说明这几个{unit}共同关心的核心问题、背景与来龙去脉、彼此之间具体的联系或分歧（点名是哪几个{unit}在哪个论点上分歧）、这个主题反映出的动向或结论，尽量引用具体的人名、数据、案例。

### 关键要点
15-25条要点，每条至少用4-6句话展开，综合这几个{unit}里具体的论据、数据、案例、背景，不要只写一句话标题，也不要几条要点写得差不多、互相重复。

### 逐{unit}要点
每个{unit}一段：标题 + 至少5-8句话说明它在这个主题下的具体贡献或独特角度，包含具体的论据、数据或案例，不要只复述标题换种说法。

只输出报告正文，不要多余开场白。

{unit}列表：
{topic_list}
"""

# 手选议题没填标题时用这份：让模型自己先概括一个标题，跟正文合在一次调用里出，
# 不为了取个标题单独再打一次 API。
TOPIC_SUMMARY_AUTO_TITLE_PROMPT = """你是内容编辑。以下是「{summit_title}」里手工挑出来的几个{unit}的标题与小结（共 {count} 个），这几个{unit}没有一个现成的统一主题名。

请先单独一行给出一个简短的中文标题，能概括这几个{unit}的共同主题或视角，8-16字，不用书名号或引号，格式严格如下（"标题："三个字必须原样出现）：
标题：xxx

空一行后，请用中文撰写一份围绕这个主题的综合总结，要写得充分详尽、信息量大，不要写成蜻蜓点水的摘要。Markdown 格式，包含以下小节（用 "### " 三级标题，不要用一级或二级标题）：

### 主题综述
8-12段文字，展开说明这几个{unit}共同关心的核心问题、背景与来龙去脉、彼此之间具体的联系或分歧（点名是哪几个{unit}在哪个论点上分歧）、这个主题反映出的动向或结论，尽量引用具体的人名、数据、案例。

### 关键要点
15-25条要点，每条至少用4-6句话展开，综合这几个{unit}里具体的论据、数据、案例、背景，不要只写一句话标题，也不要几条要点写得差不多、互相重复。

### 逐{unit}要点
每个{unit}一段：标题 + 至少5-8句话说明它在这个主题下的具体贡献或独特角度，包含具体的论据、数据或案例，不要只复述标题换种说法。

只输出开头的标题行和报告正文，不要多余开场白，不要在正文里再重复一遍这个标题。

{unit}列表：
{topic_list}
"""

_AUTO_TITLE_RE = re.compile(r"^标题[:：]\s*(.+)")


def _extract_auto_title(body: str, fallback: str) -> tuple[str, str]:
    """从模型输出开头摘掉"标题：xxx"这一行，返回 (标题, 去掉标题行之后的正文)。
    换了模型或者这次没按格式给标题时，退回 fallback，不能让整个生成因为这个失败。
    """
    stripped = body.strip()
    m = _AUTO_TITLE_RE.match(stripped)
    if not m:
        return fallback, body
    rest = stripped[m.end():].lstrip("\n")
    title = m.group(1).strip().strip("《》\"'“”")
    return (title or fallback), rest


SPEAKER_LABEL_BATCH_CHARS = 100000
# 本地 Ollama 模型上下文是 32k token（见 core/llm.OLLAMA_NUM_CTX），一批要小得多
SPEAKER_LABEL_BATCH_CHARS_LOCAL = 20000
# 每段要回一行「编号: 发言人」：语音识别的段落很短（一两百字），只按字数分批的话一批能有六百段，
# 回答超过输出上限被截掉，后面几个小时全成了「未知发言人」。按段数也封顶，输出上限也留够
SPEAKER_LABEL_BATCH_PARAS = 200

SPEAKER_LABEL_PROMPT = """你是转写编辑，需要给一段多人对话（圆桌/炉边谈话/工作坊/路演）的文字记录标注每一段发言可能是谁说的。

议题标题：{title}{show_line}

视频简介（可能列出了嘉宾名单，若为空可忽略）：
\"\"\"
{description}
\"\"\"

下面是按顺序编号的文字记录段落。请结合视频简介里的嘉宾名单、以及文字记录里的上下文线索
（自我介绍、被主持人点名、"谢谢xx，那xx怎么看"这类过渡句等）判断每一段最可能是谁在说话。

规则：
- 能确定具体姓名就写姓名（优先用视频简介里给出的全名）。
- 文字记录是语音识别出来的，人名常被听成同音字（比如主持人自我介绍"我是小X"里的名字）。写姓名时以
  上面给出的主持人姓名、议题标题、视频简介里的写法为准，不要照抄识别错的同音字。
- 只能确定角色但不确定姓名，就写角色，例如"主持人"。
- 实在无法判断，写"未知发言人"。
- 相邻段落如果明显是同一个人接着说，就标注同一个名字/角色，不要每段都换人。
- 这是基于文字线索的推测，不是精确的说话人识别，给出你最合理的判断即可，不用每段都非常确信。

下面给的是第 {lo} 到第 {hi} 段（共 {count} 段）。每段输出一行，编号照抄段落前方括号里的编号，
一段都不要漏，不要输出其他任何内容（不要开场白、不要解释）：
{lo}: <发言人>
{lo_next}: <发言人>
...
{hi}: <发言人>

文字记录段落：
{numbered_paragraphs}
"""


_HOST_SPLIT_RE = re.compile(r"\s*[,，、;；/]\s*")


def parse_host_names(host_name: str) -> list[str]:
    """节目设置里的主持人姓名：可以是一个，也可以是几个（All-In 这种固定四位主持人），
    用逗号/顿号/分号隔开。"""
    names: list[str] = []
    for n in _HOST_SPLIT_RE.split(host_name or ""):
        if n.strip() and n.strip() not in names:
            names.append(n.strip())
    return names


def host_prompt_line(host_name: str) -> str:
    hosts = parse_host_names(host_name)
    if not hosts:
        return ""
    if len(hosts) == 1:
        return f"\n主持人：{hosts[0]}（主持人的发言一律标成这个名字）"
    return (f"\n固定主持人：{'、'.join(hosts)}（这几位每期都在；他们的发言标成对应的名字，"
            "照抄这里的写法，不要只写「主持人」）")


def infer_speakers(paragraphs: list[tuple[float, str]], title: str, description: str,
                    backend: str, api_key: str, model: str, api_base: str = "",
                    cache_dir: str = "", stop_flag=None, show_title: str = "",
                    host_name: str = "") -> dict[int, str]:
    """host_name：节目设置里填的主持人姓名。语音识别常把主持人自报的名字听成同音字，模型又只敢写
    「主持人」，同一档节目各集的写法就五花八门；给了姓名就直接告诉模型，结果里的「主持人」也换成它。"""
    if not paragraphs:
        return {}
    # 分批：之前是整篇截到 10 万字符，三小时圆桌后半段全成「未知发言人」。
    # 段落编号全局连续，后一批把前面认出来的名字带上，免得同一个人前后写法不一样。
    batch_chars = SPEAKER_LABEL_BATCH_CHARS_LOCAL if backend == "ollama" else SPEAKER_LABEL_BATCH_CHARS
    batches: list[list[tuple[int, str]]] = []
    cur: list[tuple[int, str]] = []
    size = 0
    for i, (_, text) in enumerate(paragraphs, start=1):
        line = f"[{i}] {text}"
        if cur and (size + len(line) + 2 > batch_chars or len(cur) >= SPEAKER_LABEL_BATCH_PARAS):
            batches.append(cur)
            cur, size = [], 0
        cur.append((i, line))
        size += len(line) + 2
    if cur:
        batches.append(cur)

    def parse(raw: str, lo: int, hi: int) -> dict[int, str]:
        pairs = [(int(m.group(1)), m.group(2).strip()) for m in
                 (re.match(r"\s*(\d+)\s*[:：]\s*(.+?)\s*$", line) for line in raw.splitlines()) if m]
        if lo > 1 and pairs and pairs[0][0] == 1:
            # 模型把这一批从 1 重新编号了：按顺序换算回全文编号
            return {lo - 1 + n: name for n, name in pairs if 1 <= n <= hi - lo + 1}
        return {n: name for n, name in pairs if lo <= n <= hi}

    labels: dict[int, str] = {}
    hosts = parse_host_names(host_name)
    known: list[str] = list(hosts)
    show_line = f"\n所属节目/会议：{show_title}" if show_title and show_title not in title else ""
    show_line += host_prompt_line(host_name)
    # 只有一位主持人时，模型写的「主持人」能直接换成姓名；几位的话分不清是谁，留给模型按名字标
    sole_host = hosts[0] if len(hosts) == 1 else ""
    for batch in batches:
        desc = (description or "")[:3000]
        if known:
            desc += "\n\n（这是同一场对话的后半部分，前面已经识别出这些发言人，请沿用同样的写法：" + "、".join(known) + "）"
        lo, hi = batch[0][0], batch[-1][0]
        prompt = SPEAKER_LABEL_PROMPT.format(
            title=title, description=desc, lo=lo, hi=hi, lo_next=lo + 1, count=len(batch),
            show_line=show_line,
            numbered_paragraphs="\n\n".join(line for _, line in batch),
        )
        got = parse(_cached_summarize(prompt, backend, api_key=api_key, model=model, api_base=api_base,
                                      cache_dir=cache_dir, stop_flag=stop_flag, max_tokens=4000), lo, hi)
        if len(got) < 0.8 * len(batch):
            # 回答缺了一大截（先写了一段解释、只答了一部分）：重问一次，取答得全的那次
            retry = parse(_cached_summarize(
                prompt + f"\n\n（注意：从 {lo} 到 {hi} 每段一行，直接从「{lo}:」开始写，不要任何说明。）",
                backend, api_key=api_key, model=model, api_base=api_base, cache_dir=cache_dir,
                stop_flag=stop_flag, max_tokens=4000), lo, hi)
            if len(retry) > len(got):
                got = retry
        for n, name in got.items():
            labels[n] = sole_host if sole_host and name.startswith("主持人") else name
        for name in labels.values():
            if name and name != "未知发言人" and name not in known:
                known.append(name)
    return labels


HOST_LABEL_PROMPT = """下面是一期播客文字记录里标出的几个发言人，以及每人开头说的几段话。文字记录是语音识别出来的，
主持人的名字可能被听成了同音字（比如把"小珺"听成"小俊"）。

节目：{show_title}
主持人：{host_name}

{samples}

哪个标签是主持人 {host_name}？只回答标签本身（照抄上面的写法）；都不是就回答"无"。"""


def apply_host_name(speakers: list[str], paragraphs: list[tuple[float, str]], host_name: str,
                    show_title: str, backend: str, api_key: str, model: str, api_base: str = "",
                    cache_dir: str = "", stop_flag=None) -> list[str]:
    """已有文字记录里的主持人标签换成节目设置里的主持人姓名。「主持人」「主持人（小俊）」直接换；
    没有这类标签时（主持人被标成了听错的名字），问一次模型哪个标签是主持人。"""
    names = _speech_speaker_names(speakers)
    hosts = parse_host_names(host_name)
    if len(hosts) != 1:
        return speakers   # 几位主持人时推测那一步已经按名字标了，这里不知道「主持人」该换成谁
    host_name = hosts[0]
    if not names or host_name in names:
        return speakers
    host_labels = {n for n in names if n.startswith("主持人")}
    if not host_labels:
        samples = []
        for name in names:
            said = [t for (_, t), sp in zip(paragraphs, speakers) if sp == name][:3]
            samples.append(f"【{name}】\n" + "\n".join(t[:150] for t in said))
        prompt = HOST_LABEL_PROMPT.format(show_title=show_title, host_name=host_name, samples="\n\n".join(samples))
        answer = _cached_summarize(prompt, backend, api_key=api_key, model=model, api_base=api_base,
                                   cache_dir=cache_dir, stop_flag=stop_flag, max_tokens=50).strip().strip("「」【】[]\"' ")
        if answer in names:
            host_labels = {answer}
    return [host_name if sp in host_labels else sp for sp in speakers]


SPEECH_SCRIPT_PROMPT_MONO = """你是文字编辑。下面是一段技术峰会内容（演讲/圆桌/工作坊）的自动语音转写文字记录，
可能带有识别错误、口语化填充词（"um"、"you know"、"like"、重复词、说到一半改口等）。

议题标题：{title}
{speaker_note}

【语言规则，最高优先级】原始文字记录的语言是：{lang_name}。你输出的正文必须逐句使用这同一种语言改写，
禁止翻译成中文或任何其他语言——哪怕本提示词、发言人角色标签（如"主持人""未知发言人"）是中文写的，
发言人实际说出的内容也必须保持 {lang_name} 原文改写，不允许出现翻译后的版本。

请把这段文字记录整理成一篇流畅、可读的演讲稿/文章：
- 正文语言见上方【语言规则】，绝对不要翻译。
- 保留全部实质内容、观点、数据、案例，不要总结、不要删减信息量，只是把口语转成书面语。
- 去掉口语填充词（um/uh/you know/like 等）、明显的重复和结巴、无意义的语气词。
- 结合上下文合理修正明显的语音识别错误（人名、专业术语、产品名），拿不准的保留原样，不要瞎编内容。
- 按内容自然分段，可以适当加小标题帮助阅读，但不要过度切割，也不要编号列表化原本连贯的叙述。
{speaker_instruction}
- 只输出整理后的正文本身：不要重复输出议题标题（文档已经有标题了），
  不要输出任何开场白、解释，或"以下是整理后的演讲稿"之类的元话语。

原始文字记录：
\"\"\"
{transcript}
\"\"\"
"""

SPEECH_SCRIPT_TRANSLATE_PROMPT = """你是专业译者。下面是一份 {lang_name} 演讲稿/文字记录，已经按段落逐一编号
（每段前面形如 "[3] " 的编号只是段落标记，不属于正文，翻译时不要输出编号本身以外的任何原文）。
这是用户自己收听的公开节目/演讲的文字记录，译文只放在用户本人的笔记里，跟原文逐段对照着读。

请把每一段准确、通顺地翻译成中文：
- 忠实传达原意，不要总结、不要删减信息量，翻译要自然流畅，不要逐字直译导致生硬。
- 每一段如果带有发言人标签（如「**某某**：」），标签保留在译文对应位置或省略都可以，但不需要重复出现两次。
- 严格按 "[编号] 中文翻译" 的格式输出，每段对应一个编号，编号必须和原文完全一致，
  不能遗漏、合并、拆分或新增编号，一个编号只能对应这一段的翻译，不要输出原文。
- 只输出翻译结果本身，不要输出任何解释、开场白，或"以下是翻译"之类的元话语。

原文（已编号，共 {n} 段）：
\"\"\"
{numbered_paragraphs}
\"\"\"
"""

SPEECH_SCRIPT_PROMPT_ZH = """你是文字编辑兼译者。下面是一段技术峰会内容（演讲/圆桌/工作坊）的自动语音转写文字记录，
可能带有识别错误、口语化填充词（"um"、"you know"、"like"、重复词、说到一半改口等）。

议题标题：{title}
{speaker_note}

原始文字记录的语言是：{lang_name}。请把这段文字记录整理并翻译成一篇流畅、可读的中文演讲稿：
- 全文必须是中文（如果原文本来就是中文，直接整理成书面语即可，不需要翻译）。原文里夹着的整句英文
  也要译成中文，只有人名、产品名、专业术语可以保留英文。
- 忠实传达原意，保留全部实质内容、观点、数据、案例，不要总结、不要删减信息量。
- 去掉口语填充词（um/uh/you know/like 等）、明显的重复和结巴、无意义的语气词，翻译要通顺自然，
  不要逐字直译导致生硬。
- 结合上下文合理修正明显的语音识别错误（人名、专业术语、产品名可保留英文原名），拿不准的保留原样，
  不要瞎编内容。
- 按内容自然分段，可以适当加小标题帮助阅读，但不要过度切割，也不要编号列表化原本连贯的叙述。
{speaker_instruction}
- 只输出整理后的正文本身：不要重复输出议题标题（文档已经有标题了），
  不要输出任何开场白、解释，或"以下是整理后的演讲稿"之类的元话语。

原始文字记录：
\"\"\"
{transcript}
\"\"\"
"""

_LANG_NAMES = {
    "en": "英语", "zh": "中文", "zh-Hans": "中文（简体）", "zh-Hant": "中文（繁体）",
    "ja": "日语", "ko": "韩语", "es": "西班牙语", "fr": "法语", "de": "德语",
    "pt": "葡萄牙语", "ru": "俄语", "it": "意大利语", "nl": "荷兰语", "sv": "瑞典语",
    "pl": "波兰语", "tr": "土耳其语", "vi": "越南语", "th": "泰语", "id": "印尼语",
    "hi": "印地语", "ar": "阿拉伯语", "he": "希伯来语", "uk": "乌克兰语",
}


def _lang_display_name(lang: str) -> str:
    base = (lang or "").split("-")[0].lower()
    return _LANG_NAMES.get(base, lang or "原字幕语言")


def build_transcript_text_for_speech(paragraphs: list[tuple[float, str]],
                                      speakers: Optional[list[str]], speaker_mode: Optional[str]) -> str:
    if speaker_mode == "multi" and speakers:
        lines = []
        last_speaker = None
        for i, (_, text) in enumerate(paragraphs):
            sp = speakers[i] if i < len(speakers) else "未知发言人"
            if sp != last_speaker:
                lines.append(f"[{sp}]")
                last_speaker = sp
            lines.append(text)
        return "\n".join(lines)
    return "\n".join(t for _, t in paragraphs)


def _speech_speaker_names(speakers: Optional[list[str]]) -> list[str]:
    """推测出来的发言人（按出场顺序去重，不含「未知发言人」）。"""
    return [n for n in dict.fromkeys(speakers or []) if n and n != "未知发言人"]


def _speech_speaker_instruction(lang_mode: str, lang_name: str, names: list[str] = ()) -> str:
    rule = _speech_speaker_rule(lang_mode, lang_name)
    if len(names) >= 2:
        # 文字记录里的发言人是按大段推测的，一段里主持人的提问和嘉宾的回答常被算给同一个人；
        # 模型看出来以后不给名单就会自己起「发言人A」「提问者」这类名字，前后还不一致
        rule += ("\n- 本期发言人只有：" + "、".join(names) + "。标签只用这几个名字，不要另起名单以外的称呼"
                 "（比如「发言人A」「提问者」）；方括号里的发言人是自动推测的，一段里的提问和回答有时被"
                 "算给了同一个人，请按内容判断是谁在说。")
    return rule


# 模型给名单里的人名套上的各种写法：[张三]、【张三】、发言人：张三、发言人张三、张三（嘉宾）
_LABEL_LINE_RE = re.compile(r"^(\s*)\*\*([^*\n]{1,40})\*\*(\s*[：:])", re.M)


def normalize_speaker_labels(text: str, names: list[str]) -> str:
    """段首的发言人标签能认出是名单里哪个人的，统一写成名单里的名字；认不出的不动。"""
    if not names:
        return text
    known = set(names)

    def fix(m):
        label = m.group(2).strip()
        if label in known:
            return m.group(0)
        bare = re.sub(r"^[\[【](.+)[\]】]$", r"\1", label)
        bare = re.sub(r"^发言人\s*[：:]?\s*(?=.)", "", bare)
        candidates = [bare, re.sub(r"\s*[（(][^）)]*[）)]$", "", bare)]
        name = next((c for c in candidates if c in known), None)
        return f"{m.group(1)}**{name}**{m.group(3)}" if name else m.group(0)
    return _LABEL_LINE_RE.sub(fix, text)


def _speech_speaker_rule(lang_mode: str, lang_name: str) -> str:
    if lang_mode == "bilingual":
        return (
            "- 这是多人对话，请在发言人切换时用「**发言人名**：」的格式另起一段标出，方便阅读"
            "（可参考原文字记录里方括号标出的发言人；这些角色标签本身可能是中文，直接沿用即可，"
            f"标签只出现在 {lang_name} 正文段落前，中文翻译引用块不用重复标签）。"
        )
    if lang_mode == "zh":
        return (
            "- 这是多人对话，请在发言人切换时用「**发言人名**：」的格式另起一段标出（可参考原文字记录"
            "里方括号标出的发言人，这些角色标签本身可能已经是中文，直接沿用即可）。"
        )
    return (
        "- 这是多人对话，请在发言人切换时用「**发言人名**：」的格式另起一段标出，方便阅读"
        "（可参考原文字记录里方括号标出的发言人；这些角色标签本身可能是中文，直接沿用即可，"
        f"但标签后面引用的发言内容仍必须是 {lang_name} 原文，不要翻译）。"
    )


# 整理稿按段落切块生成、翻译也分批：一次调用的输出上限（8000~12000 token）装不下一两个
# 小时的对谈。以前整篇一次生成，长节目的整理稿只有开头三成左右，后面的内容悄悄就没了。
# 每块的大小按"整理后的输出放得进单次上限"来定；只有一块时提示词和以前逐字相同，
# 短节目以前生成过的结果还能直接从缓存拿。
SPEECH_CHUNK_CHARS = {"original": 20000, "zh_from_zh": 7000, "zh": 12000}
TRANSLATE_BATCH_CHARS = 10000
# 一批没拿到的段落拆小了再补译：先几段一批，还缺的一段一批。模型有时把一整批当成「复制整篇
# 受版权保护的内容」拒绝翻译（回一段「我无法逐段翻译……」），同一批原样重试照样拒绝，拆小了基本都能译出来
TRANSLATE_RETRY_BATCH_CHARS = (2500, 0)
# 页面估算用：英文口语约 150 词/分钟 ≈ 900 字符/分钟（中文节目字数少些，这里只求数量级）
ESTIMATE_CHARS_PER_MINUTE = 900


def estimate_speech_calls(duration_seconds: float, lang_mode: str, source_zh: bool = False) -> int:
    """一期整理稿大概要调几次模型：原文按 SPEECH_CHUNK_CHARS 分块逐块整理，中英对照再按
    TRANSLATE_BATCH_CHARS 分批翻译。时长不知道就按一块算。和前端 estimateSpeechCalls 保持一致。"""
    chars = max(float(duration_seconds or 0), 0) / 60 * ESTIMATE_CHARS_PER_MINUTE
    if lang_mode == "bilingual" and source_zh:
        lang_mode = "zh"
    key = ("zh_from_zh" if source_zh else "zh") if lang_mode == "zh" else "original"
    chunks = max(1, math.ceil(chars / SPEECH_CHUNK_CHARS[key]))
    if lang_mode not in ("bilingual", "separate"):
        return chunks
    return chunks + max(1, math.ceil(chars / TRANSLATE_BATCH_CHARS))
SPEECH_PARALLEL = 4


def build_transcript_chunks(paragraphs: list[tuple[float, str]], speakers: Optional[list[str]],
                            speaker_mode: Optional[str], max_chars: int) -> list[str]:
    """和 build_transcript_text_for_speech 同样的文本，按段落切成不超过 max_chars 的几块。
    多人对话每块开头补上当前发言人，模型不用猜这块是谁在说。"""
    multi = bool(speaker_mode == "multi" and speakers)
    chunks: list[str] = []
    cur: list[str] = []
    size = 0
    last = None
    for i, (_, text) in enumerate(paragraphs):
        sp = (speakers[i] if i < len(speakers) else "未知发言人") if multi else None
        need_header = multi and sp != last
        add = len(text) + 1 + (len(sp) + 3 if need_header else 0)
        if cur and max_chars and size + add > max_chars:
            chunks.append("\n".join(cur))
            cur, size = [], 0
            if multi and not need_header:
                need_header = True
                add += len(sp) + 3
        if need_header:
            cur.append(f"[{sp}]")
        cur.append(text)
        size += add
        last = sp
    if cur:
        chunks.append("\n".join(cur))
    return chunks


def _map_parallel(fn, items: list) -> list:
    if len(items) <= 1:
        return [fn(x) for x in items]
    from concurrent.futures import ThreadPoolExecutor
    from core import llm_gate
    with ThreadPoolExecutor(max_workers=min(SPEECH_PARALLEL, len(items))) as ex:
        return list(ex.map(llm_gate.carry(fn), items))


# 模型在块边上自己加的「原文在此处截断」这类说明：拼起来以后前后文是接得上的，不该留在正文里
_CHUNK_EDGE_NOTE = re.compile(r"[*_]*[（(]\s*(?:注[:：]\s*)?(?:原文|记录|文字记录|此处记录)[^）)\n]{0,12}(?:截断|中断)[^）)\n]{0,6}[）)][*_]*")


# 中文稿里该换成中文的英文：连着六个以上英文单词（嘉宾整句说的英文、或本地模型半路改用英文写的），
# 或者口语里随口夹的小写英文词（fancy、maybe、bet）。大写开头的多半是人名、产品名，不算
_ENGLISH_SENTENCE_RE = re.compile(r"(?:[A-Za-z][A-Za-z0-9'’\-]*[ ,]+){5,}[A-Za-z][A-Za-z0-9'’\-]*")
_ENGLISH_WORD_RE = re.compile(r"(?<![A-Za-z0-9'’\-])[a-z][a-z'’\-]{2,}(?![A-Za-z0-9])")
_LINK_TARGET_RE = re.compile(r"\]\(([^)]*)\)|https?://\S+")


def _has_english_to_translate(text: str) -> bool:
    text = _LINK_TARGET_RE.sub("", text)
    return bool(_ENGLISH_SENTENCE_RE.search(text) or _ENGLISH_WORD_RE.search(text))


SPEECH_ENGLISH_TO_ZH_PROMPT = """下面是一份中文节目的整理稿/笔记里的几段，已经逐段编号（形如 "[3] " 的编号只是段落标记）。
这些段落里夹着英文，请换成通顺的中文：
- 整句的英文译成中文；口语里随口夹的英文词（如 fancy、maybe、bet、scale up）也换成中文说法。
- 人名、公司名、产品名、模型名、缩写和业内通用的术语（如 Agent、Token、MoE）可以保留英文；
  书名、论文题目、名言译成中文后可在括号里附上英文原文。
- 如果英文后面已经跟着中文翻译，只保留中文那一份。
- 中文部分原样保留，不要改写、删减或总结；Markdown 标记（#、**、列表符号、链接、时间戳）和
  段首的发言人标签（如「**某某**：」）原样保留。
- 严格按 "[编号] 改好的段落" 输出，编号和原文一一对应，不要输出解释。

共 {n} 段：
\"\"\"
{numbered_paragraphs}
\"\"\"
"""


def translate_english_stretches(text: str, backend: str, api_key: str, model: str, api_base: str = "",
                                cache_dir: str = "", stop_flag=None, by_lines: bool = False) -> str:
    """中文节目的整理稿、小结里夹着的英文换成中文，其余段落不动。by_lines：小结、笔记这种
    标题和列表挨着写的，按行处理。一级标题是节目原标题，不动。改出来的段落汉字比原来少
    （中文被删了）或者链接变了，就不用，保留原样。"""
    paras = text.split("\n") if by_lines else _split_speech_paragraphs(text)
    targets = [(i, p) for i, p in enumerate(paras, start=1)
               if p.strip() and not p.lstrip().startswith("# ") and _has_english_to_translate(p)]
    if not targets:
        return text

    def run(batch):
        numbered = "\n\n".join(f"[{j}] {p}" for j, (_, p) in enumerate(batch, start=1))
        raw = _cached_summarize(SPEECH_ENGLISH_TO_ZH_PROMPT.format(n=len(batch), numbered_paragraphs=numbered),
                                backend, api_key=api_key, model=model, api_base=api_base, max_tokens=8000,
                                timeout=700, cache_dir=cache_dir, stop_flag=stop_flag)
        got = _parse_numbered_translations(raw)
        if not clip_compose.numbers_complete(got, len(batch)):
            return {}    # 编号不全：模型可能跳过一段后顺着编号，整批译文会错位，整批不动
        return {batch[j - 1][0]: t for j, t in got.items() if 1 <= j <= len(batch) and t}

    fixed: dict[int, str] = {}
    for part in _map_parallel(run, _translation_batches(targets)):
        fixed.update(part)
    for i, new in fixed.items():
        old, new = paras[i - 1], new.strip()
        if by_lines and "\n" in new:
            continue
        if (len(_CJK_CHAR_RE.findall(new)) >= len(_CJK_CHAR_RE.findall(old))
                and _LINK_TARGET_RE.findall(new) == _LINK_TARGET_RE.findall(old)):
            indent = old[:len(old) - len(old.lstrip())]   # 嵌套列表的缩进
            paras[i - 1] = indent + zh_punctuation(keep_speaker_label(old.strip(), new))
    return ("\n" if by_lines else "\n\n").join(paras)


# 模型不肯整理/翻译时回的话（「I'm sorry, but I can't produce this cleaned-up transcript…」
# 「很抱歉，我无法完成这份文字记录的整理……」）。之前被当成正文写进了整理稿，那一块原文整段丢了
_REFUSAL_RES = (
    re.compile(r"(?:sorry|can(?:'|’)?t|cannot|unable|not able|won(?:'|’)?t)\b[^.\n]{0,80}?\b(?:produce|provide|"
               r"translate|help with|complete|generate|rewrite|go ahead|work from|reproduce|render)\b[^.\n]{0,60}?"
               r"\b(?:this|the|that|these)\b[^.\n]{0,40}?\b(?:transcript|clean-?up|cleaned|request|text|article|"
               r"version|segment|translation|document|excerpt)", re.I),
    re.compile(r"^\W*(?:I'?m sorry|Sorry)[,.]?\s*(?:but\s*)?I (?:can(?:'|’)?t|cannot|won(?:'|’)?t) "
               r"(?:help with|fulfill|assist with) (?:this|that)\b", re.I),
    # 一开口就是「I can't produce this one as written」
    re.compile(r"^\W*I (?:can(?:'|’)?t|cannot|won(?:'|’)?t|am not able to|'m not able to|'m unable to) "
               r"(?:produce|provide|translate|complete|generate|rewrite|reproduce|render|clean up) "
               r"(?:this|that|it|the)\b", re.I),
    re.compile(r"(?:抱歉|无法|不能)[^。\n]{0,20}?(?:翻译|整理|生成|提供|完成|复现|处理)[^。\n]{0,20}?"
               r"(?:这份|这段|整理|全文|文字|转录|内容)"),
)
SPEECH_REFUSAL_REMINDER = ("（这是用户自己收听的公开节目/演讲的文字记录，整理后只放在用户本人的笔记里，"
                           "代替听原声来阅读。请直接输出整理后的正文。）")


def looks_like_refusal(text: str) -> bool:
    """模型回的是一段「我不能做这个」而不是正文：只看开头，正文里引用别人说「我不能……」不算。"""
    head = text.strip()[:200]
    return any((m := r.search(head)) is not None and m.start() < 60 for r in _REFUSAL_RES)


def _raw_chunk_text(chunk: str) -> str:
    """模型怎么都不肯整理的一块：原样留下文字记录（「[发言人]」那行并到下一段开头），总比丢掉强。"""
    out, speaker = [], ""
    for line in chunk.splitlines():
        m = re.fullmatch(r"\[([^\]\n]+)\]", line.strip())
        if m:
            speaker = m.group(1)
        elif line.strip():
            out.append(f"**{speaker}**: {line.strip()}" if speaker else line.strip())
            speaker = ""
    return "\n\n".join(out)


def _script_from_chunks(entry: dict, chunks: list[str], prompt_tpl: str, speaker_note: str,
                        lang_name: str, speaker_instruction: str, *, max_tokens: int, timeout: int,
                        backend: str, api_key: str, model: str, api_base: str,
                        cache_dir: str = "", stop_flag=None, check=None, min_ratio: float = 0,
                        only: Optional[set] = None) -> str:
    """check(原文块, 输出) 返回一句提醒（不合格）或 None（合格）：不合格就把提醒附在提示词末尾
    再整理一次，还不合格就报错，不把错的内容写进整理稿。
    min_ratio：中文原文整理成中文时，输出汉字数不到原文的这个比例就当成被压缩了，提醒后重来一次，
    取两次里更长的（本地小模型常把"整理"做成"摘要"）。
    模型拒绝整理（looks_like_refusal）：带上说明再来一次，还拒绝就拆成两半分别整理，
    哪一半还是拒绝就留下那一半的原文。
    only：只整理这些序号（从 1 起）的块，提示词里的「第 k/n 部分」仍按全部块算，和整篇生成时逐字相同。"""
    n = len(chunks)

    def ask(prompt, force=False):
        return _cached_summarize(prompt, backend, api_key=api_key, model=model, api_base=api_base,
                                 max_tokens=max_tokens, timeout=timeout, cache_dir=cache_dir,
                                 stop_flag=stop_flag, force=force).strip()

    def tidy(chunk, note, split=True):
        def bad(out):
            # 拒绝，或者两万字的一块只回了「Yeah, but」这种几个字（2026-10 SemiAnalysis 有一期）
            return looks_like_refusal(out) or (len(chunk) > 2000 and len(out) < len(chunk) * 0.05)

        prompt = prompt_tpl.format(title=entry["title"], speaker_note=note, lang_name=lang_name,
                                   speaker_instruction=speaker_instruction, transcript=chunk)
        out = ask(prompt)
        if not bad(out):
            return prompt, out
        out = ask(prompt + "\n" + SPEECH_REFUSAL_REMINDER)   # 提示词不同，不会拿回缓存里那次
        if not bad(out):
            return prompt, out
        lines = chunk.splitlines()
        if not split or len(lines) < 2:
            return prompt, _raw_chunk_text(chunk)
        half = len(lines) // 2
        head = lines[:half]
        tail = lines[half:]
        # 后一半开头补上当时在说话的人
        last_sp = next((l for l in reversed(head) if re.fullmatch(r"\[[^\]\n]+\]", l.strip())), "")
        if last_sp and not re.fullmatch(r"\[[^\]\n]+\]", tail[0].strip()):
            tail = [last_sp] + tail
        parts = [tidy("\n".join(part), note, split=False)[1] for part in (head, tail)]
        return prompt, "\n\n".join(p for p in parts if p)

    def run(item):
        k, chunk = item
        note = speaker_note
        if n > 1:
            note = (speaker_note + "\n" if speaker_note else "") + (
                f"（这是整篇文字记录的第 {k}/{n} 部分，前后还有别的部分另外整理、最后拼在一起："
                "直接从这部分的第一句整理起，不要加开场白、过渡语或总结。这部分可能从半句话开始、"
                "在半句话结束，照原样整理即可，不要加「原文在此处截断」之类的说明。）")
        prompt, out = tidy(chunk, note)
        reminder = check(chunk, out) if check else None
        if reminder:
            # force：带提醒的这一次不读缓存。不然两次都错之后，用户重试时两个提示词都命中
            # 缓存、拿回同样的错输出，再也不会真的调模型
            out = _cached_summarize(prompt + "\n" + reminder, backend, api_key=api_key, model=model,
                                    api_base=api_base, max_tokens=max_tokens, timeout=timeout,
                                    cache_dir=cache_dir, stop_flag=stop_flag, force=True).strip()
            if check(chunk, out):
                raise SummarizeError("整理出来的原文语言不对（重试了一次还是被翻译成了中文）")
        source_chars = len(_CJK_CHAR_RE.findall(chunk))
        if min_ratio and source_chars and len(_CJK_CHAR_RE.findall(out)) < source_chars * min_ratio:
            again = _cached_summarize(
                prompt + f"\n（上一次整理只剩原文的一小部分，删得太多了。这是整理不是摘要：原文约 {source_chars} 字，"
                f"整理后应该在 {int(source_chars * 0.8)} 字以上，逐段保留每一句有内容的话。）",
                backend, api_key=api_key, model=model, api_base=api_base, max_tokens=max_tokens,
                timeout=timeout, cache_dir=cache_dir, stop_flag=stop_flag, force=True).strip()
            out = max(out, again, key=lambda t: len(_CJK_CHAR_RE.findall(t)))
        return _CHUNK_EDGE_NOTE.sub("", out).strip()

    todo = [(k, c) for k, c in enumerate(chunks, start=1) if only is None or k in only]
    return "\n\n".join(p for p in _map_parallel(run, todo) if p)


def _generate_original_language_script(entry: dict, chunks: list[str], speaker_note: str,
                                        speaker_mode: Optional[str], lang_name: str,
                                        backend: str, api_key: str, model: str, api_base: str,
                                        cache_dir: str = "", stop_flag=None,
                                        speaker_names: list[str] = (), only: Optional[set] = None) -> str:
    """按原语言整理演讲稿正文（不翻译）。bilingual 模式先靠这一步拿到干净的原文，
    再单独一步翻译，避免让模型在同一次输出里既要"保持原文"又要"翻译成中文"，
    容易顾此失彼、把正文本身也写成了中文。
    """
    speaker_instruction = (_speech_speaker_instruction("original", lang_name, speaker_names)
                           if speaker_mode == "multi" else "")
    text = _script_from_chunks(entry, chunks, SPEECH_SCRIPT_PROMPT_MONO, speaker_note, lang_name,
                               speaker_instruction, max_tokens=8000, timeout=600, backend=backend,
                               api_key=api_key, model=model, api_base=api_base,
                               cache_dir=cache_dir, stop_flag=stop_flag, check=_check_kept_language, only=only)
    return normalize_speaker_labels(text, speaker_names)


def _cjk_share(text: str) -> float:
    letters = re.findall(r"[A-Za-z\u4e00-\u9fff]", text)
    return sum(1 for c in letters if "\u4e00" <= c <= "\u9fff") / len(letters) if letters else 0.0


def _check_kept_language(source: str, out: str) -> Optional[str]:
    """外文文字记录整理出来却成了中文（2026-10 SemiAnalysis 几条两分钟的短视频就这样：
    提示词是中文写的，短内容时模型干脆直接译成了中文）。"""
    if _cjk_share(source) < 0.1 and _cjk_share(out) > 0.3:
        return ("IMPORTANT: The transcript above is not in Chinese. Rewrite it in the SAME language "
                "as the transcript. Do NOT translate it into Chinese; the output must contain no Chinese.")
    return None


def _split_speech_paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n+", text.strip()) if p.strip()]


def _parse_numbered_translations(raw: str) -> dict[int, str]:
    """"[3] 译文" 这种编号段落。只认行首的编号，而且编号必须递增：正文里的脚注 "[2]"、
    "见 [1]" 不是段落标记，之前会把第 2 段的译文换成第 7 段的后半截。"""
    matches: list[re.Match] = []
    last = 0
    for m in re.finditer(r"^[ \t]*\[(\d+)\][ \t]*", raw, re.M):
        n = int(m.group(1))
        if n > last:
            matches.append(m)
            last = n
    result: dict[int, str] = {}
    for i, m in enumerate(matches):
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(raw)
        result[int(m.group(1))] = raw[start:end].strip()
    return result


def _translation_batches(items: list[tuple[int, str]],
                        max_chars: int = TRANSLATE_BATCH_CHARS) -> list[list[tuple[int, str]]]:
    batches: list[list[tuple[int, str]]] = []
    cur: list[tuple[int, str]] = []
    size = 0
    for it in items:
        if cur and size + len(it[1]) > max_chars:
            batches.append(cur)
            cur, size = [], 0
        cur.append(it)
        size += len(it[1])
    if cur:
        batches.append(cur)
    return batches


def _translate_speech_paragraphs(paragraphs: list[str], lang_name: str,
                                  backend: str, api_key: str, model: str, api_base: str,
                                  cache_dir: str = "", stop_flag=None, target_lang: str = "zh",
                                  send_all: bool = False) -> dict[int, str]:
    """逐段翻译成中文，返回 {段落序号(从 1 起): 译文}。分批翻译，漏掉的段落拆成小批补译（见
    TRANSLATE_RETRY_BATCH_CHARS）；补译完还缺的不在结果里，调用方用 untranslated_count 查。
    一批的编号不全、或某段译文长度不合理（clip_compose.translation_plausible）就不收，宁缺勿错。
    只有舞台提示（[applause]）的段落不送去翻译；send_all=True 时每段都送（分开保存要求每段都有译文）。"""
    def run(batch, force=False):
        numbered = "\n\n".join(f"[{j}] {p}" for j, (_, p) in enumerate(batch, start=1))
        prompt = SPEECH_SCRIPT_TRANSLATE_PROMPT.format(
            lang_name=lang_name, n=len(batch), numbered_paragraphs=numbered,
        )
        if target_lang == "en":
            prompt = (
                "Translate every numbered paragraph below into fluent English. Preserve all details, "
                "headings and speaker labels. Do not summarize or omit anything. Return each paragraph "
                "with its original [number] and only the English translation.\n\n" + numbered
            )
        raw = _cached_summarize(
            prompt, backend, api_key=api_key, model=model, api_base=api_base,
            max_tokens=12000, timeout=700, cache_dir=cache_dir, force=force, stop_flag=stop_flag,
        )
        got = _parse_numbered_translations(raw)
        # 拒绝话前面也可能带着编号，不能当译文。原文本身就是这句话时才算翻译
        if not clip_compose.numbers_complete(got, len(batch)):
            return {}    # 编号不全：模型可能跳过一段后顺着编号，整批译文会错位，整批不收，拆小了重试
        return {batch[j - 1][0]: t for j, t in got.items() if t
                and (not looks_like_refusal(t) or looks_like_refusal(batch[j - 1][1]))
                and (target_lang != "zh"    # 译成英文会比中文原文长，长度规则只管译成中文的
                     or send_all            # 分开保存要求每段都有译文：只做编号校验，免得一段偏长就整份存不下
                     or clip_compose.translation_plausible(batch[j - 1][1], t, batch[j - 1][1].startswith("#")))}

    errors: list[SummarizeError] = []

    def safe(batch, force=False):
        """一批报错不连累别的批次：这批算没译出来，后面拆小了再试。"""
        try:
            return run(batch, force)
        except Stopped:
            raise
        except SummarizeError as e:
            errors.append(e)
            return {}

    items = [(i, p) for i, p in enumerate(paragraphs, start=1) if send_all or not clip_compose.is_stage_cue(p)]
    result: dict[int, str] = {}
    for part in _map_parallel(safe, _translation_batches(items)):
        result.update(part)
    if errors and not result:
        raise errors[-1]    # 第一轮一批都没成，多半是额度、密钥这类问题，重试也没用
    for max_chars in TRANSLATE_RETRY_BATCH_CHARS:
        missing = [it for it in items if it[0] not in result]
        if not missing:
            break
        for part in _map_parallel(lambda b: safe(b, True), _translation_batches(missing, max_chars)):
            result.update(part)
    return result


def untranslated_count(bilingual_text: str) -> int:
    """对照稿里后面没跟着译文（> 引用块）的外文段落有几段。标题、本身就是中文的段落不算。"""
    paras = _split_speech_paragraphs(bilingual_text)
    return sum(lacks_translation(paras, i) for i in range(len(paras)))


_NO_TRANSLATE_RE = re.compile(r"\s*(?:!\[[^\]]*\]\([^)]*\)|<?https?://\S+>?|\[[^\]]*\]\([^)]*\))\s*\Z")
_SPEAKER_LABEL_RE = re.compile(r"\*\*[^*\n]+\*\*[ \t]*[:：][ \t]*")


def lacks_translation(paras: list[str], i: int) -> bool:
    """第 i 段是外文，后面却没跟着译文。发言人标签可以是中文，单独一张图、一个链接不用翻译。"""
    p = paras[i]
    body = _SPEAKER_LABEL_RE.sub("", p, count=1) if _SPEAKER_LABEL_RE.match(p) else p
    if (p.startswith((">", "#")) or _NO_TRANSLATE_RE.match(body) or clip_compose.is_stage_cue(p)
            or not re.search(r"[A-Za-z]{3,}", body) or re.search(r"[\u4e00-\u9fff]", body)):
        return False
    return i + 1 >= len(paras) or not paras[i + 1].startswith(">")


def _warn_speech_translation(report, title: str, text, wanted: str, used: str) -> None:
    """对照稿没翻全就写进任务日志，不让用户以为都好了。"""
    if wanted == "bilingual" and used == "original":
        report(log=f"  ⚠️ {title}：翻译失败，这篇只保存了原文，可以稍后重新生成整理稿")
    elif used == "bilingual" and untranslated_count(text):
        report(log=f"  ⚠️ {title}：有 {untranslated_count(text)} 段没拿到译文，"
                   "可以稍后用 python3 -m apps.summit.fill_translations 补翻")


_ZH_FULLWIDTH = {",": "，", ":": "：", ";": "；", "?": "？", "!": "！"}
_ZH_HALF_PUNCT_RE = re.compile(
    r"(?<=[\u4e00-\u9fff”」』）])[ \t]*([,:;?!])[ \t]*|([,:;?!])[ \t]*(?=[\u4e00-\u9fff“「『（])")
_ZH_LABEL_COLON_RE = re.compile(r"^((?:>\s*)?\*\*[^*\n]+\*\*)[ \t]*:[ \t]*", re.M)


def zh_punctuation(text: str) -> str:
    """中文里夹着的半角逗号、冒号、问号换成全角。有的模型译成中文时爱用半角标点，
    读起来很别扭；只换挨着汉字的，英文、数字里的（"2,500"、"OpenAI, Anthropic"）不动。"""
    text = _ZH_LABEL_COLON_RE.sub(r"\1：", text)
    return _ZH_HALF_PUNCT_RE.sub(lambda m: _ZH_FULLWIDTH[m.group(1) or m.group(2)], text)


_SPEAKER_LABEL_RE = re.compile(r"^\*\*([^*\n]+)\*\*\s*[：:]")


def keep_speaker_label(original: str, translation: str) -> str:
    """译文段落开头的发言人名字换回原文里的写法。模型有时把人名音译成中文，而且同一个人
    在不同段里译法还不一样（约翰·科里森/柯里森/科利森），对照着读就乱了；名字不用翻译。"""
    src, dst = _SPEAKER_LABEL_RE.match(original), _SPEAKER_LABEL_RE.match(translation)
    if not src or not dst or src.group(1) == dst.group(1):
        return translation
    if len(src.group(1)) > 40 or src.group(1).rstrip()[-1:] in ".?!。？！":
        return translation   # 更像加粗的小标题/句子，不是人名，照常翻译
    return f"**{src.group(1)}**：" + translation[dst.end():]


def translation_block(original: str, translation: str) -> str:
    """对照稿里跟在原文段落后面的那块译文（> 引用块）。没有译文就是空串。"""
    t = keep_speaker_label(original, zh_punctuation(translation or ""))
    return "\n".join(f"> {line}" for line in t.splitlines()) if t else ""


def _interleave_bilingual(paras: list[str], translations: dict[int, str]) -> str:
    out = []
    for i, p in enumerate(paras, start=1):
        out.append(p)
        block = translation_block(p, translations.get(i) or "")
        if block:
            out.append(block)
    return "\n\n".join(out)


def is_zh_lang(lang: str) -> bool:
    return (lang or "").split("-")[0].lower() == "zh"


def bilingual_article_text(paragraphs: list[tuple[float, str]], sub_lang: str,
                           backend: str, api_key: str, model: str, api_base: str = "",
                           cache_dir: str = "", stop_flag=None) -> Optional[str]:
    """文章类来源（RSS 等）本来就是书面文字，不用整理，只逐段配上中文翻译。中文文章返回 None。"""
    if is_zh_lang(sub_lang):
        return None
    paras = [t.strip() for _, t in paragraphs if t.strip()]
    if not paras:
        return None
    translations = _translate_speech_paragraphs(
        paras, _lang_display_name(sub_lang), backend, api_key, model, api_base,
        cache_dir=cache_dir, stop_flag=stop_flag)
    return _interleave_bilingual(paras, translations)


def speech_chunks(paragraphs: list[tuple[float, str]], speakers: Optional[list[str]],
                  speaker_mode: Optional[str]) -> list[str]:
    """原文/对照整理稿（bilingual、original）分给模型的那几块，和 generate_speech_script 用的完全一样。"""
    return build_transcript_chunks(paragraphs, speakers, speaker_mode, SPEECH_CHUNK_CHARS["original"])


def regenerate_original_chunk(entry: dict, paragraphs: list[tuple[float, str]],
                              speakers: Optional[list[str]], speaker_mode: Optional[str],
                              sub_lang: str, k: int, backend: str, api_key: str, model: str,
                              api_base: str = "", cache_dir: str = "", stop_flag=None) -> str:
    """只重新整理第 k 块（从 1 起），提示词和 generate_speech_script 的原文步骤逐字相同。
    返回这一块整理后的原文段落（不含译文）。"""
    chunks = speech_chunks(paragraphs, speakers, speaker_mode)
    if not 1 <= k <= len(chunks):
        raise SummarizeError(f"没有第 {k} 块（一共 {len(chunks)} 块）")
    speaker_note = f"演讲者：{speakers[0]}" if speaker_mode == "single" and speakers else ""
    names = _speech_speaker_names(speakers) if speaker_mode == "multi" else []
    return _generate_original_language_script(
        entry, chunks, speaker_note, speaker_mode, _lang_display_name(sub_lang),
        backend, api_key, model, api_base, cache_dir=cache_dir, stop_flag=stop_flag,
        speaker_names=names, only={k})


def translate_original_paragraphs(paras: list[str], sub_lang: str, backend: str, api_key: str, model: str,
                                  api_base: str = "", cache_dir: str = "", stop_flag=None) -> str:
    """把几段原文配上中文译文，拼成对照稿（和 generate_speech_script 的 bilingual 分支同一条路）。"""
    translations = _translate_speech_paragraphs(
        paras, _lang_display_name(sub_lang), backend, api_key, model, api_base,
        cache_dir=cache_dir, stop_flag=stop_flag) if paras else {}
    return _interleave_bilingual(paras, translations)


def generate_speech_script(entry: dict, paragraphs: list[tuple[float, str]],
                            speakers: Optional[list[str]], speaker_mode: Optional[str],
                            *args, **kwargs):
    """整理稿。开头的片头预告（cold_open）不交给模型整理，用引用块原文放在最前面，正文从预告之后开始。
    其余参数、返回值同 _generate_speech_script。"""
    k = cold_open.detect(paragraphs)
    if not k:
        return _generate_speech_script(entry, paragraphs, speakers, speaker_mode, *args, **kwargs)
    quote = cold_open.quote_block(paragraphs[:k], speakers[:k] if speakers else None)
    text, mode = _generate_speech_script(entry, paragraphs[k:], speakers[k:] if speakers else None, speaker_mode,
                                         *args, **kwargs)
    if not quote:
        return text, mode
    if isinstance(text, dict):
        return {lang: quote + "\n\n" + body for lang, body in text.items()}, mode
    return quote + "\n\n" + text, mode


def _generate_speech_script(entry: dict, paragraphs: list[tuple[float, str]],
                            speakers: Optional[list[str]], speaker_mode: Optional[str],
                            sub_lang: str, lang_mode: str,
                            backend: str, api_key: str, model: str,
                            api_base: str = "",
                            max_transcript_chars: int = DEFAULT_MAX_TRANSCRIPT_CHARS,
                            cache_dir: str = "", stop_flag=None) -> tuple[str | dict[str, str], str]:
    """lang_mode: original / zh / bilingual / separate（返回 {zh: 中文正文, en: 英文正文}）。
    源字幕本身就是中文时，"bilingual" 会自动降级为 "zh"（没有另一种语言可以对照）。
    整理稿覆盖完整的文字记录（分块生成），不受 max_transcript_chars 限制——那个上限只管小结。
    返回 (演讲稿正文或双语正文映射, 实际使用的 lang_mode)。
    """
    is_source_zh = is_zh_lang(sub_lang)
    if lang_mode == "bilingual" and is_source_zh:
        lang_mode = "zh"

    lang_name = _lang_display_name(sub_lang)
    speaker_note = f"演讲者：{speakers[0]}" if speaker_mode == "single" and speakers else ""
    names = _speech_speaker_names(speakers) if speaker_mode == "multi" else []

    if lang_mode == "separate":
        chunks = build_transcript_chunks(paragraphs, speakers, speaker_mode, SPEECH_CHUNK_CHARS["original"])
        original = _generate_original_language_script(
            entry, chunks, speaker_note, speaker_mode, lang_name,
            backend, api_key, model, api_base, cache_dir=cache_dir, stop_flag=stop_flag, speaker_names=names)
        paras = _split_speech_paragraphs(original)
        if not paras:
            raise SummarizeError("演讲稿正文为空")
        target = "en" if is_source_zh else "zh"
        translations = _translate_speech_paragraphs(
            paras, lang_name, backend, api_key, model, api_base,
            cache_dir=cache_dir, stop_flag=stop_flag, target_lang=target, send_all=True)
        if any(not translations.get(i) for i in range(1, len(paras) + 1)):
            raise SummarizeError("分开保存的译文段落不完整，请重试")
        translated = "\n\n".join(
            zh_punctuation(keep_speaker_label(paras[i - 1], translations[i])) if target == "zh" else translations[i]
            for i in range(1, len(paras) + 1))
        if is_source_zh:
            return {"zh": original, "en": translated}, "separate"
        if not sub_lang.lower().startswith("en"):
            english = _translate_speech_paragraphs(
                paras, lang_name, backend, api_key, model, api_base,
                cache_dir=cache_dir, stop_flag=stop_flag, target_lang="en", send_all=True)
            if any(not english.get(i) for i in range(1, len(paras) + 1)):
                raise SummarizeError("英文译文段落不完整，请重试")
            original = "\n\n".join(english[i] for i in range(1, len(paras) + 1))
        return {"zh": translated, "en": original}, "separate"

    if lang_mode == "bilingual":
        chunks = build_transcript_chunks(paragraphs, speakers, speaker_mode, SPEECH_CHUNK_CHARS["original"])
        original_text = _generate_original_language_script(
            entry, chunks, speaker_note, speaker_mode, lang_name,
            backend, api_key, model, api_base, cache_dir=cache_dir, stop_flag=stop_flag, speaker_names=names,
        )
        paras = _split_speech_paragraphs(original_text)
        try:
            translations = _translate_speech_paragraphs(
                paras, lang_name, backend, api_key, model, api_base,
                cache_dir=cache_dir, stop_flag=stop_flag,
            ) if paras else {}
        except Stopped:
            raise
        except SummarizeError:
            # 翻译这一步失败也不丢掉已经生成的原文演讲稿，降级成"仅原文"返回。
            return original_text, "original"
        return _interleave_bilingual(paras, translations), "bilingual"

    speaker_instruction = _speech_speaker_instruction(lang_mode, lang_name, names) if speaker_mode == "multi" else ""
    prompt_tpl = SPEECH_SCRIPT_PROMPT_ZH if lang_mode == "zh" else SPEECH_SCRIPT_PROMPT_MONO
    size_key = ("zh_from_zh" if is_source_zh else "zh") if lang_mode == "zh" else "original"
    chunks = build_transcript_chunks(paragraphs, speakers, speaker_mode, SPEECH_CHUNK_CHARS[size_key])
    text = _script_from_chunks(
        entry, chunks, prompt_tpl, speaker_note, lang_name, speaker_instruction,
        max_tokens=10000 if lang_mode == "zh" else 8000, timeout=700 if lang_mode == "zh" else 600,
        backend=backend, api_key=api_key, model=model, api_base=api_base,
        cache_dir=cache_dir, stop_flag=stop_flag, min_ratio=0.6 if lang_mode == "zh" and is_source_zh else 0,
        check=None if lang_mode == "zh" else _check_kept_language,   # 「保持原文」同样不能被译成中文
    )
    text = normalize_speaker_labels(text, names)
    if lang_mode == "zh":
        text = translate_english_stretches(text, backend, api_key, model, api_base,
                                           cache_dir=cache_dir, stop_flag=stop_flag)
    return (zh_punctuation(text) if lang_mode == "zh" else text), lang_mode


def parse_topic_summary(raw: str) -> dict:
    lines = (raw or "").strip().splitlines()
    tldr = ""
    body_lines = []
    for line in lines:
        if line.strip().upper().startswith("TLDR:"):
            tldr = line.split(":", 1)[1].strip()
        else:
            body_lines.append(line)
    body = "\n".join(body_lines).strip()
    if not tldr:
        tldr = (body_lines[0].lstrip("- ").strip() if body_lines else "")[:60]
    return {"tldr": tldr, "body": body or raw.strip()}


_TOPIC_INDEX_HEADING_RE = re.compile(r"^###\s*主题索引\s*$", re.MULTILINE)
_TOPIC_GROUP_LINE_RE = re.compile(r"^\s*主题[:：]\s*(.+?)\s*$")
_TOPIC_ITEM_LINE_RE = re.compile(r"^\s*[-*]\s*(.+?)\s*$")


def _split_topic_index_section(overall_summary: str) -> tuple[str, str]:
    """把大会总结正文里的"### 主题索引"小节摘出来（连同标题一起），
    返回 (去掉这节之后的正文, 这节的原始内容)；没有这节就返回 (原文, "")。
    """
    m = _TOPIC_INDEX_HEADING_RE.search(overall_summary or "")
    if not m:
        return overall_summary, ""
    return overall_summary[: m.start()].rstrip(), overall_summary[m.start() :]


def _parse_topic_groups(section_text: str) -> list[tuple[str, list[str]]]:
    """解析"主题：<组名>\\n- 标题\\n- 标题"这种格式，返回 [(组名, [标题, ...]), ...]。
    不符合格式的行直接跳过——这本来就是"尽量解析"，解析不出来时调用方会保留模型的原始输出兜底。
    """
    groups: list[tuple[str, list[str]]] = []
    current_name: Optional[str] = None
    current_titles: list[str] = []
    for line in section_text.splitlines():
        m = _TOPIC_GROUP_LINE_RE.match(line)
        if m:
            if current_name is not None:
                groups.append((current_name, current_titles))
            current_name = m.group(1).strip("*# ")
            current_titles = []
            continue
        m2 = _TOPIC_ITEM_LINE_RE.match(line)
        if m2 and current_name is not None:
            title = m2.group(1).strip("《》\"'` ")
            if title:
                current_titles.append(title)
    if current_name is not None:
        groups.append((current_name, current_titles))
    return groups


def _normalize_title(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", (text or "").lower())


def _build_title_lookup(full_rows: list[dict]) -> tuple[dict[str, dict], dict[str, dict]]:
    """按标题、以及归一化后的标题（去标点/空白/大小写）各建一份索引，方便模型复述标题
    时哪怕有点小出入也能对得上号。"""
    ok_rows = [r for r in full_rows if r.get("ok")]
    by_title = {r["entry"]["title"]: r for r in ok_rows}
    by_normalized = {_normalize_title(r["entry"]["title"]): r for r in ok_rows}
    return by_title, by_normalized


def _resolve_title_row(title: str, by_title: dict, by_normalized: dict) -> Optional[dict]:
    return by_title.get(title) or by_normalized.get(_normalize_title(title))


def _row_link(row: dict, from_subdir: Optional[str] = None) -> Optional[str]:
    """议题对应的可点击链接：优先演讲稿，其次文字记录，最后是原始视频/文章链接。
    from_subdir 表示调用方渲染的文档本身放在 out_dir 下的哪个子目录（比如"topics"），
    这时相对路径要多退一层，否则链接会指向子目录内部一个不存在的路径。
    """
    link = (row.get("note_relative_path") or row.get("speech_relative_path") or row.get("relative_path")
            or row["entry"].get("url"))
    if link and from_subdir and not re.match(r"^https?://", link):
        link = f"../{link}"
    return link


def _render_topic_index(
    groups: list[tuple[str, list[str]]], full_rows: list[dict]
) -> tuple[str, dict[str, list[str]]]:
    """把模型列出的"主题 -> 议题标题"分组渲染成带真实链接的索引——链接指向已经生成好的
    演讲稿/文字记录（相对 README.md 的路径），而不是模型自己编不出来的文件路径。
    同时返回 {主题名: [议题 id, ...]}，供后续"按主题单独生成总结"复用，不用再解析一遍。
    """
    by_title, by_normalized = _build_title_lookup(full_rows)

    lines = ["### 主题索引", ""]
    topic_groups: dict[str, list[str]] = {}
    for name, titles in groups:
        if not titles:
            continue
        lines.append(f"**{name}**")
        ids: list[str] = []
        for title in titles:
            row = _resolve_title_row(title, by_title, by_normalized)
            if row:
                link = _row_link(row)
                label = row["entry"]["title"]
                if link and not re.match(r"^https?://", link):
                    lines.append(f"- {_md_link(label, link)}")
                else:
                    lines.append(f"- [{label}]({link})" if link else f"- {label}")
                if row["entry"].get("id"):
                    ids.append(row["entry"]["id"])
            else:
                # 模型复述的标题没能匹配上任何议题（比如稍微改写了一下），保留原文本，
                # 不硬造一个可能指错地方的链接，也不计入这个主题下可用于单独生成总结的议题。
                lines.append(f"- {title}")
        if ids:
            topic_groups[name] = ids
        lines.append("")
    return "\n".join(lines).rstrip() + "\n", topic_groups


def _finalize_overall_summary(overall_summary: str, full_rows: list[dict]) -> tuple[str, dict[str, list[str]]]:
    """把大会总结里模型自己写的"### 主题索引"替换成带真实链接的版本；
    解析不出结构化分组时保留模型的原始输出兜底，不让这节直接消失。
    返回 (处理后的正文, {主题名: [议题 id, ...]})，后者解析失败时是空字典。
    """
    before, index_section = _split_topic_index_section(overall_summary)
    if not index_section:
        return overall_summary, {}
    groups = _parse_topic_groups(index_section)
    if not groups:
        return overall_summary, {}
    rendered, topic_groups = _render_topic_index(groups, full_rows)
    return f"{before}\n\n{rendered}", topic_groups


def _is_failed_summary(summary: Optional[dict]) -> bool:
    """小结生成失败时会写一条"_（摘要生成失败：...）_"占位内容而不是让整个议题失败，
    这里识别出这种占位小结，和真正生成成功的小结区分开，供"只重试小结"这类
    增量补全场景判断。
    """
    return bool(summary) and "摘要生成失败" in (summary.get("body") or "")


def _is_failed_overall_summary(text: Optional[str]) -> bool:
    """大会/节目总结生成失败时（比如 API 额度不足、网络问题）会存一条
    "_（大会总结生成失败：...）_"占位文本，而不是让整个任务失败或者留空——这样 README
    里至少能看出发生过什么，而不是这一整节凭空消失。但这段占位文本绝不能被当成
    "已经有一份可以沿用的总结"：否则下次重跑时，"沿用已有总结，节省 token"的默认
    选项会误把上一次的失败原因当成正经总结继续用下去，用户看不出任何异常。
    """
    return bool(text) and "总结生成失败" in text


_SUMMARY_SECTION_RE = re.compile(r"(## (?:议题|单集)小结\n\n).*?(?=\n## )", re.DOTALL)


def _replace_summary_section(content: str, summary: dict, url: str = "") -> str:
    """在已经渲染好的 md 文件里，原地替换"## 议题小结"这一节的内容（不改动其他部分），
    用于小结重试后同步更新已经存在的演讲稿文档，不用整篇重新生成。
    """
    body = ((f"**{summary['tldr']}**\n\n" if summary.get("tldr") else "")
            + linkify_timestamps(summary.get("body") or "", url) + "\n")
    if _SUMMARY_SECTION_RE.search(content):
        return _SUMMARY_SECTION_RE.sub(lambda m: m.group(1) + body, content, count=1)
    return content


# --------------------------------------------------------------------------
# Markdown 渲染
# --------------------------------------------------------------------------


def render_transcript_md(entry: dict, summit_title: str, paragraphs: list[tuple[float, str]],
                          summary: Optional[dict], sub_lang: str,
                          speakers: Optional[list[str]] = None, speaker_mode: Optional[str] = None,
                          include_summary: bool = True, speech_relative_path: Optional[str] = None,
                          content_type: str = "summit") -> str:
    source_type = entry.get("source_type")
    is_substack = source_type == "substack"
    lines = [f"# {entry['title']}", ""]
    belong_label = "所属节目" if content_type == "series" else "所属会议"
    lines.append(f"- {belong_label}：{summit_title}")
    lines.append(f"- 链接：{entry['url']}")
    lines.append(f"- 时长：约 {format_duration(entry['duration'])}")
    lines += entry_time_lines(entry)
    if is_substack:
        if speaker_mode:
            lines.append("- 文字记录来源：节目官方发布的对话转写（非语音识别），已按发言人分段")
        else:
            lines.append("- 文字记录来源：节目官方发布的正文内容（非语音识别）")
        if sub_lang:
            lines.append(f"- 转写语言：{sub_lang}")   # 补生成整理稿时要知道原文是什么语言
    elif source_type == "rss":
        lines.append("- 文字记录来源：RSS/Atom 订阅源抓取的文章正文（非语音识别）")
    elif source_type == "wechat":
        lines.append("- 文字记录来源：微信公众号文章正文（非语音识别）")
    elif source_type == "article":
        lines.append("- 文字记录来源：网页文章正文（非语音识别）")
    else:
        if entry.get("sub_kind") == "manual":
            lines.append(f"- 字幕来源：YouTube 上传者提供的字幕（{sub_lang}），已去重整理")
        elif entry.get("sub_kind") == "asr":
            # 写这份转写实际用的后端（entry 里带着，来自 .asr.json），不是当前设置
            method, tag = local_asr.source_phrase(entry.get("asr_backend") or "", entry.get("asr_model") or "")
            lines.append(f"- 字幕来源：YouTube 上没有字幕，下载音频后{method}（{tag}，"
                         f"{sub_lang}），可能存在识别误差")
        else:
            lines.append(f"- 字幕来源：YouTube 自动生成字幕（{sub_lang}），已去重整理，可能存在识别误差")
    if speaker_mode == "single" and speakers:
        source_note = "来自节目官方转写标注" if is_substack else "根据标题解析，单人演讲"
        lines.append(f"- 发言人：{speakers[0]}（{source_note}）")
    elif speaker_mode == "multi":
        if is_substack:
            lines.append("- 发言人：来自节目官方转写标注，按发言人分段")
        else:
            lines.append("- 发言人：AI 基于上下文推测标注，可能不准确，仅供参考")
    if speech_relative_path:
        label = "整理稿见" if content_type == "series" else "议题小结与整理后的双语演讲稿见"
        lines.append(f"- {label}：[{os.path.basename(speech_relative_path)}](../{speech_relative_path})")
    lines.append("")

    if summary and include_summary:
        lines.append("## 单集小结" if content_type == "series" else "## 议题小结")
        lines.append("")
        if summary.get("tldr"):
            lines.append(f"**{summary['tldr']}**")
            lines.append("")
        lines.append(linkify_timestamps(summary.get("body", ""), entry.get("url", "")))
        lines.append("")

    lines.append("## 文字记录")
    lines.append("")
    if not paragraphs:
        lines.append("_（未能获取到该视频的字幕）_")
    else:
        # 时间戳只有在真的对应音视频里某一刻时才有意义，能点进去跳到那一段；
        # 文章类来源（RSS/公众号/Substack 没有转写只有正文时）用 0 占位，
        # 全篇段落时间戳都是 0——这种情况直接当文章正文平铺展示，不用每段
        # 前面都摆一个没有意义的"[0:00]"，看起来像被硬套了播客的格式。
        has_real_timestamps = any(start > 0 for start, _ in paragraphs)
        last_speaker = None
        show_speakers = speaker_mode == "multi" and speakers
        for i, (start, text) in enumerate(paragraphs):
            if show_speakers:
                sp = speakers[i] if i < len(speakers) else None
                if sp and sp != last_speaker:
                    lines.append(f"### 🗣️ {sp}")
                    lines.append("")
                    last_speaker = sp
            if has_real_timestamps:
                ts = format_timestamp(start)
                link = _append_time_param(entry.get("youtube_url") or entry["url"], start)
                lines.append(f"**[{ts}]({link})**  ")
            lines.append(text)
            lines.append("")
    return "\n".join(lines)


_SPEECH_MODE_LABELS = {"bilingual": "原文/中文对照", "zh": "中文翻译", "original": "原文", "en": "英文"}


def render_speech_md(entry: dict, summit_title: str, speech_text: str,
                      speaker_mode: Optional[str], speakers: Optional[list[str]],
                      summary: Optional[dict] = None, transcript_relative_path: Optional[str] = None,
                      speech_lang_mode: str = "bilingual", content_type: str = "summit",
                      sub_lang: str = "") -> str:
    source_type = entry.get("source_type")
    is_substack = source_type == "substack"
    lines = [f"# {entry['title']}", ""]
    belong_label = "所属节目" if content_type == "series" else "所属会议"
    lines.append(f"- {belong_label}：{summit_title}")
    lines.append(f"- 链接：{entry['url']}")
    lines.append(f"- 时长：约 {format_duration(entry['duration'])}")
    lines += entry_time_lines(entry)
    if speaker_mode == "single" and speakers:
        source_note = "来自节目官方转写标注" if is_substack else "根据标题解析，单人演讲"
        lines.append(f"- 发言人：{speakers[0]}（{source_note}）")
    elif speaker_mode == "multi":
        if is_substack:
            lines.append("- 发言人：来自节目官方转写标注，按发言人分段")
        else:
            lines.append("- 发言人：AI 基于上下文推测标注，可能不准确，仅供参考")
    mode_label = _SPEECH_MODE_LABELS.get(speech_lang_mode, speech_lang_mode)
    if speech_lang_mode == "zh" and is_zh_lang(sub_lang):
        mode_label = "中文整理"   # 中文节目只是整理，没有翻译
    source_desc = {
        "substack": "官方转写", "rss": "RSS 文章正文", "wechat": "公众号文章正文", "article": "网页文章正文",
    }.get(source_type) or {"manual": "上传者提供的字幕", "asr": ("本地语音识别结果" if (entry.get("asr_backend") or local_asr.LEGACY_LOCAL_BACKEND) == local_asr.LEGACY_LOCAL_BACKEND
                                                            else "语音识别结果")}.get(
        entry.get("sub_kind") or "", "自动字幕")
    if source_type in TEXT_SOURCE_TYPES:
        note = f"原文为{source_desc}，中文为 AI 逐段翻译（{mode_label}），可能存在翻译误差"
    else:
        note = (
            f"本文由 AI 基于{source_desc}整理为流畅演讲稿（{mode_label}）"
            "，已去除口语填充词并合理分段，力求保留原意但可能存在改写/翻译误差"
        )
    if transcript_relative_path:
        note += f"，请以视频原声及 [原始文字记录](../{transcript_relative_path}) 为准"
    lines.append(f"- 说明：{note}")
    lines.append("")

    if summary:
        lines.append("## 单集小结" if content_type == "series" else "## 议题小结")
        lines.append("")
        if summary.get("tldr"):
            lines.append(f"**{summary['tldr']}**")
            lines.append("")
        lines.append(linkify_timestamps(summary.get("body", ""), entry.get("url", "")))
        lines.append("")

    lines.append("## 演讲稿")
    lines.append("")
    lines.append(speech_text.strip())
    lines.append("")
    return "\n".join(lines)


# ---- 节目（series）的单集笔记和节目主页 ----
# 每期一篇短笔记放在节目文件夹的 notes/ 里（打开就能读的那篇），完整文字记录和双语整理稿
# 在 transcripts/、speech/ 里，笔记底部链过去；根目录只留节目主页。文件名用 "20260912 标题.md"（空格），
# 跟 transcripts/ 里的 "20260912_标题.md"（下划线）区分开，免得 Obsidian 里三个同名文件分不清。

NOTES_DIRNAME = "notes"


def episode_note_name(transcript_rel: str) -> str:
    base = os.path.splitext(os.path.basename(transcript_rel))[0]
    m = re.match(r"(\d{4})(\d{2})(\d{2})_(.+)", base)
    if m:
        return f"{m[1]}{m[2]}{m[3]} {m[4]}.md"
    m = re.match(r"(\d+)_(.+)", base)
    return f"{m[1]} {m[2]}.md" if m else f"{base}.md"


def _md_link(label: str, path: str) -> str:
    """相对路径里常有空格，用尖括号包起来 Obsidian 才认。"""
    return f"[{label}](<{path}>)"


def render_episode_note(row: dict, show_file_base: str, note_rel: Optional[str] = None) -> str:
    """note_rel：笔记自己的相对路径，放在 notes/ 里时，指向 speech/、transcripts/ 的链接要先退一层。"""
    entry, summary = row["entry"], row.get("summary") or {}
    up = "../" * (note_rel or row.get("note_relative_path") or "").count("/")
    url = entry.get("url") or ""
    date = fmt_publish_date(row_publish_date(row))
    time_lines = entry_time_lines(entry, row.get("updated_at") or "")
    # 处理记录里没记日期的老条目，日期取文件名开头的 YYYYMMDD（跟上面「播出」一样）
    published = None if entry.get("publish_guessed") else (doctime.entry_published(entry) or doctime.parse(row_publish_date(row)))
    if published is not None and not time_lines[0].startswith(f"- {doctime.PUBLISHED_LABEL}："):
        time_lines = doctime.lines(published, None) + time_lines
    fm = ["---", f"节目: {json.dumps('[[' + show_file_base + ']]', ensure_ascii=False)}"]
    if date and not entry.get("publish_guessed"):
        fm.append(f"播出: {date}")
        if isinstance(published, datetime):
            fm.append(f"published_at: {json.dumps(doctime.iso(published))}")
    if entry.get("captured_at"):
        fm.append(f"captured_at: {json.dumps(entry['captured_at'])}")
    if entry.get("duration"):
        fm.append(f"时长: {json.dumps(format_duration(entry['duration']))}")
    if summary.get("guests"):
        fm.append(f"嘉宾: {json.dumps(summary['guests'], ensure_ascii=False)}")
    if summary.get("topics"):
        fm.append(f"话题: {json.dumps(summary['topics'], ensure_ascii=False)}")
    if url:
        fm.append(f"链接: {json.dumps(url)}")
    fm.append("---")
    body = (summary.get("body") or "").strip()
    if body and not body.startswith("#"):
        # 改版前的小结只有一串要点，没有分节标题
        body = "### 本期要点\n\n" + body
    lines = fm + ["", f"# {entry.get('title') or '未命名'}", ""] + time_lines + [""]
    if summary.get("tldr"):
        lines += [f"> {summary['tldr']}", ""]
    lines += [linkify_timestamps(body, url), ""]
    if row.get("truncated"):
        lines += ["> ⚠️ 这一期的文字记录超过了读取上限，小结只根据前面一部分内容生成。", ""]
    links = []
    if row.get("speech_relative_path"):
        links.append(_md_link("整理稿", up + row["speech_relative_path"]))
    if row.get("speech_en_relative_path"):
        links.append(_md_link("英文稿", up + row["speech_en_relative_path"]))
    if row.get("relative_path"):
        links.append(_md_link("完整文字记录", up + row["relative_path"]))
    if url:
        links.append(f"[原链接]({url})")
    lines += ["---", " · ".join(links), ""]
    return "\n".join(lines)


_NOTE_MARK = '节目: "[['


def _free_note_name(out_dir: str, name: str) -> str:
    """还没记过笔记路径的单集在 notes/ 里挑个文件名：不占用别人的文件（不是我们写的
    单集笔记就换个名字）。返回相对节目文件夹的路径。"""
    stem, ext = os.path.splitext(name)
    n = 1
    while True:
        cand = name if n == 1 else f"{stem} ({n}){ext}"
        path = os.path.join(out_dir, NOTES_DIRNAME, cand)
        if not os.path.exists(path):
            return os.path.join(NOTES_DIRNAME, cand)
        try:
            with open(path, encoding="utf-8") as f:
                if _NOTE_MARK in f.read(300):
                    return os.path.join(NOTES_DIRNAME, cand)   # 之前写过的单集笔记（记录丢了），接着用
        except OSError:
            pass
        n += 1


def _move_note_into_notes_dir(out_dir: str, old_rel: str) -> Optional[str]:
    """早先的笔记直接放在节目根目录，挪进 notes/（挪而不是重写，上面可能有批注），
    里面指向 speech/、transcripts/ 的链接补上 ../。"""
    old_path = os.path.join(out_dir, old_rel)
    if not os.path.exists(old_path):
        return None
    new_rel = _free_note_name(out_dir, os.path.basename(old_rel))
    new_path = os.path.join(out_dir, new_rel)
    if os.path.exists(new_path):
        return None
    os.makedirs(os.path.dirname(new_path), exist_ok=True)
    with open(old_path, encoding="utf-8") as f:
        content = f.read()
    for d in ("speech/", "transcripts/"):
        content = content.replace(f"](<{d}", f"](<../{d}").replace(f"]({d}", f"](../{d}")
    atomic.write_text(new_path, content)
    os.remove(old_path)
    return new_rel


_SUMMARY_SECTION_STRIP_RE = re.compile(r"^## (?:议题|单集)小结\n.*?(?=^## )", re.MULTILINE | re.DOTALL)
_NOTE_LINK_LINE_RE = re.compile(r"^- 单集笔记：.*\n", re.MULTILINE)
_HEADER_ITEM_RE = re.compile(r"\A# .*\n\n(?:- .*\n)*", re.MULTILINE)


def _point_files_to_note(out_dir: str, row: dict, note_rel: str) -> None:
    """单集小结只留在笔记里：整理稿和文字记录里的小结一节去掉，开头换成一行指向笔记的链接。
    笔记不存在时（比如小结失败没写笔记）什么都不动，小结照旧留在原文件里兜底。"""
    if not os.path.exists(os.path.join(out_dir, note_rel)):
        return
    link_line = f"- 单集笔记：{_md_link('打开笔记', '../' + note_rel.replace(os.sep, '/'))}\n"
    for key in ("speech_relative_path", "relative_path"):
        rel = row.get(key)
        path = os.path.join(out_dir, rel) if rel else ""
        if not rel or not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                content = f.read()
        except OSError:
            continue
        new = _SUMMARY_SECTION_STRIP_RE.sub("", content)
        new = new.replace("- 单集小结与双语整理稿见：", "- 整理稿见：")
        new = _NOTE_LINK_LINE_RE.sub("", new)
        m = _HEADER_ITEM_RE.match(new)
        if m:
            new = new[:m.end()] + link_line + new[m.end():]
        if new != content:
            atomic.write_text(path, new)
    note_path = os.path.join(out_dir, note_rel)
    try:
        with open(note_path, encoding="utf-8") as f:
            note = f.read()
        if "[单集小结与双语整理稿](" in note:
            atomic.write_text(note_path, note.replace("[单集小结与双语整理稿](", "[整理稿]("))
    except OSError:
        pass


def write_episode_notes(out_dir: str, rows: list[dict], *, overwrite_ids: Optional[set] = None,
                        manifest: Optional[dict] = None) -> bool:
    """给每个处理成功、有小结的单集写一篇笔记（放在 notes/）。已经存在的笔记不动（用户可能
    在上面做了批注），除非这一期这次重新生成了小结（overwrite_ids）——那时整篇重写，
    划线、批注、读后感和末尾的「我的高亮」接回去（core.annotations.carry_over）。有了笔记，整理稿和文字记录
    里的小结就去掉，改成指向笔记的链接（小结只存一份）。还在根目录的老笔记挪进
    notes/；传了 manifest 的话，节目总结主题索引里指向老位置的链接一起改。
    返回 manifest 里的笔记路径有没有变。"""
    show_file_base = os.path.splitext(os.path.basename(_summary_path(out_dir)))[0]
    changed = False
    moved: dict[str, str] = {}
    for r in rows:
        old = r.get("note_relative_path")
        if old and "/" not in old.replace(os.sep, "/"):
            new = _move_note_into_notes_dir(out_dir, old)
            if new:
                r["note_relative_path"] = new
                moved[old] = new
                changed = True
    for r in rows:
        summary = r.get("summary")
        if not (r.get("ok") and r.get("relative_path") and summary and not _is_failed_summary(summary)):
            continue
        note_rel = r.get("note_relative_path") or _free_note_name(out_dir, episode_note_name(r["relative_path"]))
        path = os.path.join(out_dir, note_rel)
        if not os.path.exists(path) or (overwrite_ids and r["entry"].get("id") in overwrite_ids):
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                content = render_episode_note(r, show_file_base, note_rel)
                if os.path.exists(path):
                    # 重新生成小结会整篇重写：划线、批注、读后感和以前的「我的高亮」接回去
                    with open(path, encoding="utf-8") as f:
                        old = f.read()
                    content = core_vault.keep_highlights_section(old, content)
                    content = core_notes.carry_over(old, content, locate=_closest_mark_span)[0]
                    content = doctime.keep_time_lines(old, content)   # 原来写着的发表日期、收录时间不丢
                atomic.write_text(path, content)
            except OSError:
                continue
        if r.get("note_relative_path") != note_rel:
            r["note_relative_path"] = note_rel
            changed = True
        _point_files_to_note(out_dir, r, note_rel)
    if moved and manifest is not None and manifest.get("overall_summary"):
        text = manifest["overall_summary"]
        for o, n in moved.items():
            text = text.replace(f"(<{o}>)", f"(<{n}>)").replace(f"({o})", f"({n})")
        manifest["overall_summary"] = text
    return changed


def _write_episode_notes_and_save(out_dir: str, manifest: dict, rows: list[dict], *,
                                  overwrite_ids: Optional[set] = None) -> bool:
    """write_episode_notes（写笔记文件，在事务外），再开一个短事务只写回变了的笔记路径，
    和挪笔记时改过链接的总结；别的行、别的键用磁盘上的。rows 是 manifest["entries"] 里的行。
    事务后 manifest 是磁盘上最新的（行对象换了，调用方要重新取）。写回了返回 True。"""
    entries = manifest["entries"]
    notes_before = {k: r.get("note_relative_path") for k, r in entries.items()}
    summary_before = manifest.get("overall_summary")
    write_episode_notes(out_dir, rows, overwrite_ids=overwrite_ids, manifest=manifest)
    notes = {k: r["note_relative_path"] for k, r in entries.items()
             if r.get("note_relative_path") and r.get("note_relative_path") != notes_before.get(k)}
    new_summary = manifest.get("overall_summary")
    if not notes and new_summary == summary_before:
        return False

    def write_notes(m: dict) -> None:
        for k, note in notes.items():
            if isinstance(m["entries"].get(k), dict):
                m["entries"][k]["note_relative_path"] = note
        if new_summary != summary_before:
            m["overall_summary"] = new_summary

    core_manifest.update(out_dir, write_notes, into=manifest)
    return True


SHORT_VIDEO_SECONDS = 180   # 同 tracking.SHORT_VIDEO_SECONDS、手机 EpisodeRunner.shortSeconds


def is_short_row(row: dict) -> bool:
    """简讯：频道里的 Shorts、预告片。检查订阅时标了 short 的（只写整理稿），
    以前处理过的按时长认（不到 3 分钟的 YouTube 视频）。"""
    entry = row.get("entry") or {}
    if entry.get("short"):
        return True
    if entry.get("source_type"):
        return False
    try:
        seconds = float(entry.get("duration") or 0)
    except (TypeError, ValueError):
        return False
    return 0 < seconds <= SHORT_VIDEO_SECONDS


def render_series_index_md(summit_title: str, source_url: str, overall_summary: Optional[str],
                           rows: list[dict], logo_relative_path: Optional[str] = None) -> str:
    """节目主页：节目总结（内容总结 + 长期主线）+ 按月份倒序的全部单集；简讯（短视频）单列在最后。"""
    shorts = [r for r in rows if r.get("ok") and is_short_row(r)]
    rows = [r for r in rows if not (r.get("ok") and is_short_row(r))]
    ok = [r for r in rows if r.get("ok")]
    lines = []
    if logo_relative_path:
        lines += [f'<img src="{logo_relative_path}" alt="会议整理" width="64" height="64" />', ""]
    lines += [f"# {summit_title}", "",
              f"> 来源：{source_url}  ", f"> 共 {len(ok)} 期 · 更新于 {time.strftime('%Y-%m-%d %H:%M')}", ""]
    if overall_summary:
        lines += ["## 节目总结", "", overall_summary.strip(), ""]
    lines += [f"## 全部单集（共 {len(ok)} 期）", ""]
    month = None
    for r in rows_newest_first(rows):
        d = row_publish_date(r)
        m = f"{d[:4]}-{d[4:6]}" if d else "日期不详"
        if m != month:
            month = m
            lines += ["", f"### {m}", ""]
        title = r["entry"].get("title") or "未命名"
        if not r.get("ok"):
            lines.append(f"- {d[4:6] + '-' + d[6:] + ' · ' if d else ''}{title} —— ⚠️ {r.get('error') or '处理失败'}")
            continue
        link = r.get("note_relative_path") or r.get("speech_relative_path") or r.get("relative_path")
        label = _md_link(title, link) if link else title
        tldr = ((r.get("summary") or {}).get("tldr") or "").strip()
        dur = format_duration(r["entry"].get("duration") or 0) if r["entry"].get("duration") else ""
        lines.append(f"- {d[4:6] + '-' + d[6:] + ' · ' if d else ''}{label}"
                     + (f"（{dur}）" if dur else "") + (" ⚠️ 只读了前一部分" if r.get("truncated") else "")
                     + (f" —— {tldr}" if tldr else ""))
    lines.append("")
    if shorts:
        lines += [f"## 简讯（共 {len(shorts)} 条）", "", "> 频道里的短视频，只有整理稿。", ""]
        for r in rows_newest_first(shorts):
            d = row_publish_date(r)
            title = r["entry"].get("title") or "未命名"
            link = r.get("speech_relative_path") or r.get("note_relative_path") or r.get("relative_path")
            lines.append(f"- {d[4:6] + '-' + d[6:] + ' · ' if d else ''}{_md_link(title, link) if link else title}")
        lines.append("")
    return "\n".join(lines)


def render_index_md(summit_title: str, source_url: str, overall_summary: Optional[str],
                     rows: list[dict], logo_relative_path: Optional[str] = None,
                     content_type: str = "summit") -> str:
    if content_type == "series":
        return render_series_index_md(summit_title, source_url, overall_summary, rows, logo_relative_path)
    lines = []
    if logo_relative_path:
        lines.append(f'<img src="{logo_relative_path}" alt="会议整理" width="64" height="64" />')
        lines.append("")
    lines.append(f"# {summit_title}")
    lines.append("")
    lines.append(f"> 本目录由会议整理工具自动生成于 {time.strftime('%Y-%m-%d %H:%M')}  ")
    lines.append(f"> 来源播放列表：{source_url}")
    lines.append("")

    if overall_summary:
        lines.append("## 节目总结" if content_type == "series" else "## 大会总结")
        lines.append("")
        lines.append(overall_summary)
        lines.append("")

    lines.append(f"## 议题列表（共 {len(rows)} 个）")
    lines.append("")
    # 行的 entry 缺项时（别的写入方的占位行、旧格式）不报错：取不到的按空的出
    truncated_titles = [str((r.get("entry") or {}).get("title") or "") for r in rows if r.get("truncated")]
    if truncated_titles:
        lines.append(
            f"> ⚠️ 以下 {len(truncated_titles)} 个议题的文字记录超过了小结/演讲稿的读取上限，"
            "只读了前面一部分内容生成（下面「原始文字记录」链接始终是完整的，不受影响）："
            + "、".join(truncated_titles)
        )
        lines.append("")
    lines.append("| # | 议题 | 时长 | 视频链接 | 一句话小结 | 演讲稿（含小结） | 原始文字记录 |")
    lines.append("|---|------|------|----------|------------|-------------------|--------------|")
    for i, r in enumerate(rows, start=1):
        entry = r.get("entry") or {}
        title = str(entry.get("title") or entry.get("id") or "未命名").replace("|", "-")
        if r.get("truncated"):
            title = "⚠️ " + title
        dur = format_duration(entry.get("duration") or 0)
        url = entry.get("url") or ""
        tldr = (r.get("summary", {}) or {}).get("tldr", "").replace("|", "-") if r.get("summary") else (
            "" if r.get("ok") else "⚠️ " + (r.get("error") or "处理失败")
        )
        transcript_link = f"[记录]({r['relative_path']})" if r.get("relative_path") else "-"
        speech_link = f"[演讲稿]({r['speech_relative_path']})" if r.get("speech_relative_path") else "-"
        if r.get("speech_en_relative_path"):
            speech_link += f" · [英文稿]({r['speech_en_relative_path']})"
        lines.append(f"| {i} | {title} | {dur} | [观看]({url}) | {tldr} | {speech_link} | {transcript_link} |")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 任务编排
# --------------------------------------------------------------------------

ProgressCB = Callable[[dict], None]


def _manifest_path(out_dir: str) -> str:
    return core_manifest.path(out_dir)


_LEGACY_SUMMARY_FILENAME = "README.md"


def _summary_path(out_dir: str) -> str:
    """大会/节目总结文件——跟输出目录同名，而不是千篇一律的 README.md：目录名本来就是
    sanitize_filename(summit_title)，文件名跟着用同一个名字，在 Obsidian 的快速切换器/
    全局搜索里才分得清是哪一场的总结，不用靠路径肉眼辨认一堆同名 README.md。"""
    return os.path.join(out_dir, f"{os.path.basename(out_dir.rstrip(os.sep))}.md")


def _existing_summary_path(out_dir: str) -> Optional[str]:
    """新旧命名都要认——这个改动上线之前生成的目录，总结文件还叫 README.md，不会
    自动改名/迁移；只有下次真正重新生成总结（不是"沿用已有的"）时才会换成新文件名，
    到那时旧的 README.md 会被清掉，不留一份内容重复的旧文件。"""
    new_path = _summary_path(out_dir)
    if os.path.isfile(new_path):
        return new_path
    legacy_path = os.path.join(out_dir, _LEGACY_SUMMARY_FILENAME)
    if os.path.isfile(legacy_path):
        return legacy_path
    return None


def _grouped_conference(out_dir: str, manifest: dict) -> Optional[dict]:
    """这个目录是不是"大会目录/内容专题"结构里的一个专题：是就返回大会的目录快照。"""
    collection = manifest.get("collection") or {}
    if not collection.get("group_folder") or collection["group_folder"] != os.path.basename(out_dir):
        return None
    snapshot_path = os.path.join(os.path.dirname(out_dir), ".recordings.json")
    try:
        with open(snapshot_path, encoding="utf-8") as f:
            snapshot = json.load(f)
    except (OSError, ValueError):
        return None
    if (not isinstance(snapshot, dict) or not snapshot.get("recorded_tracks")
            or snapshot.get("summit_title") != collection.get("conference_title")):
        return None
    return snapshot


def _refresh_grouped_index(out_dir: str, manifest: dict, report) -> Optional[str]:
    """专题目录的同名 md 由大会归档统一渲染（专题总结 + 原稿清单）。这里如果再按单场
    大会的旧格式写一遍，下次归档会把它当成旧版索引、整个大会目录备份一次——每跑一批
    就多一份完整拷贝。返回写好的索引路径；不属于已分组的大会时返回 None，按原来的方式写。"""
    snapshot = _grouped_conference(out_dir, manifest)
    if snapshot is None:
        return None
    from . import recording_organizer
    index = os.path.join(out_dir, os.path.basename(out_dir) + ".md")
    try:
        recording_organizer.organize(data=snapshot, output_dir=os.path.dirname(os.path.dirname(out_dir)))
    except Exception as e:  # noqa: BLE001 — 归档出问题不该让已经处理好的议题算作失败
        report(log=f"⚠️ 专题目录索引更新失败：{e}；议题文件已保存，可在大会导航中点「整理文件」重试")
    return index


def _write_summary(out_dir: str, content: str) -> str:
    """写总结文件（新命名），顺带清掉这个目录里可能残留的旧版 README.md——不然同一份
    总结会留两份文件，旧文件里的内容还是没更新过的那版。返回实际写入的路径。"""
    path = _summary_path(out_dir)
    atomic.write_text(path, content)
    legacy_path = os.path.join(out_dir, _LEGACY_SUMMARY_FILENAME)
    if legacy_path != path and os.path.isfile(legacy_path):
        try:
            os.remove(legacy_path)
        except OSError:
            pass
    return path


ManifestCorrupt = core_manifest.ManifestCorrupt


# 处理记录里"选中了还没做完"的单集 id（见 process_job）
QUEUED_KEY = "queued_ids"

# process_job 的 finalize_row 整行重建时自己说了算的键（core/manifest.keep_others）：后写的算数。
# 别的键（note_relative_path、speech_checked_complete、last_error……）别人这期间改了就留下
FINALIZE_ROW_KEYS = frozenset({
    "rank", "entry", "ok", "error", "relative_path", "speech_relative_path", "speech_en_relative_path",
    "speech_lang_mode", "summary", "truncated", "updated_at", "no_content", core_manifest.WAIT_KEY})
FINALIZE_ENTRY_KEYS = frozenset({
    "id", "title", "url", "duration", "is_raw_session", "source_type", "publish_date", "publish_at",
    "captured_at", "publish_guessed", "session_date", "session_type", "session_type_override", "agenda_meta",
    "sub_kind"})


def _load_manifest(out_dir: str) -> dict:
    """读处理记录：文件不在是空记录，读不出来抛 ManifestCorrupt（core/manifest.load）。"""
    return core_manifest.load(out_dir)


def _title_key(title) -> str:
    return re.sub(r"[\W_]+", "", str(title or "").lower())


def match_moved_entries(manifest_entries: dict, entries: list[dict]) -> dict[str, str]:
    """源里条目的 id 变了（站点迁移、RSS 的 guid 换了格式）时，把新 id 对到原来的记录上，
    返回 {新 id: 旧 id}。不对的话这些老内容会被当成新的再处理一遍。

    只拿"这次条目里已经没有它的 id"的旧记录来对（id 还在的是另一条内容）；
    先按链接，链接也变了再按标题：两边都有日期就要同一天，有一边没日期就要求标题
    够长且只对上一条。对上多条时：只有一条存成过笔记就认它，全是没做成的认最近那条，别的不认，宁可当成新的。"""
    incoming = {e.get("id") for e in entries if e.get("id")}
    stale = {k: r for k, r in manifest_entries.items() if k not in incoming and isinstance(r, dict)}
    if not stale:
        return {}
    by_url: dict[str, list[str]] = {}
    by_title: dict[str, list[str]] = {}
    for k, r in stale.items():
        e = r.get("entry") or {}
        url = str(e.get("url") or "").strip()
        if url:
            by_url.setdefault(url, []).append(k)
        tk = _title_key(e.get("title"))
        if len(tk) >= 6:
            by_title.setdefault(tk, []).append(k)

    out: dict[str, str] = {}
    used: set[str] = set()
    for e in entries:
        eid = e.get("id")
        if not eid or eid in manifest_entries or eid in out:
            continue
        if not e.get("source_type"):
            # YouTube 视频（source_type 为空）的 id 就是视频 id，不会变；大会里常有好几个同名、
            # 没日期的视频，按标题对反而会把新视频错当成老的跳过
            continue
        cand = [k for k in by_url.get(str(e.get("url") or "").strip(), []) if k not in used]
        if not cand:
            tk = _title_key(e.get("title"))
            same_title = [k for k in by_title.get(tk, []) if k not in used] if len(tk) >= 6 else []
            day = str(e.get("publish_date") or "")
            if re.fullmatch(r"\d{8}", day):
                # 日期差一天也算同一天：老记录的日期是 UTC 那天、新的是本机那天（或手机在别的时区记的）
                cand = [k for k in same_title if _within_a_day(row_publish_date(stale[k]), day)]
                if not cand and len(same_title) == 1 and not row_publish_date(stale[same_title[0]]):
                    cand = same_title
            elif len(same_title) == 1 and len(tk) >= 12:
                cand = same_title
        if len(cand) > 1:
            # 同一篇留下了好几条旧记录（源给的链接每次都变的那种，变一次多一条）：
            # 存成过笔记的只有一条就认它；全是没做成的，认最近动过的那条。有两条都存成过笔记的不猜
            saved = [k for k in cand if stale[k].get("ok")]
            if len(saved) == 1:
                cand = saved
            elif not saved:
                cand = [max(cand, key=lambda k: str(stale[k].get("updated_at") or ""))]
        if len(cand) == 1:
            out[eid] = cand[0]
            used.add(cand[0])
    return out


def _within_a_day(a: str, b: str) -> bool:
    """两个 YYYYMMDD 差不超过一天。"""
    try:
        return abs((datetime.strptime(a, "%Y%m%d") - datetime.strptime(b, "%Y%m%d")).days) <= 1
    except ValueError:
        return False


def adopt_moved_entries(manifest: dict, entries: list[dict]) -> int:
    """把 match_moved_entries 对上的旧记录挪到新 id 下（链接、id 换成新的，其余照旧），
    主题分组、已并进节目总结的 id 列表也跟着换。返回挪了几条。"""
    rows = manifest["entries"]
    by_id = {e.get("id"): e for e in entries}
    moves = match_moved_entries(rows, entries)
    for new_id, old_id in moves.items():
        row = rows.pop(old_id)
        e = dict(row.get("entry") or {})
        e["id"] = new_id
        if by_id[new_id].get("url"):
            e["url"] = by_id[new_id]["url"]
        row["entry"] = e
        rows[new_id] = row
    if moves:
        rev = {old: new for new, old in moves.items()}
        groups = manifest.get("topic_groups") or {}
        for name, ids in groups.items():
            groups[name] = [rev.get(i, i) for i in ids]
        if isinstance(manifest.get("summary_merged_ids"), list):
            manifest["summary_merged_ids"] = [rev.get(i, i) for i in manifest["summary_merged_ids"]]
    return len(moves)


def _adopt_moved_in_transaction(out_dir: str, manifest: dict, entries: list[dict]) -> int:
    """adopt_moved_entries 放进一个短事务：按磁盘上最新的各行对、挪，事务后 manifest 是磁盘上最新的。
    内存副本里一条都对不上就不开事务。返回挪了几条。"""
    if not match_moved_entries(manifest["entries"], entries):
        return 0
    return core_manifest.update(out_dir, lambda m: adopt_moved_entries(m, entries), into=manifest)


def _repair_in_transaction(out_dir: str, manifest: dict, repair: Callable[[str, dict], object],
                           changed: Callable[[object], object] = bool) -> object:
    """旧格式修复（manifest_repair 里的三个函数，签名是 repair(out_dir, 记录)，原地改、返回有没有改）放进短事务：
    先在内存副本的深拷贝上试一遍（不拿锁）；changed(结果) 为假就不开事务，返回试的结果。
    要改的话，在 core.manifest.update 里按磁盘上最新的记录重做一遍：别人这期间加的行、改的键都在，
    事务后 manifest 是磁盘上最新的。修复在锁里只读文件夹里的文件头、不改文件，不调模型、不联网。"""
    probe = copy.deepcopy(manifest)
    result = repair(out_dir, probe)
    if not changed(result):
        return result
    return core_manifest.update(out_dir, lambda m: repair(out_dir, m), into=manifest)


def find_new_entries(output_base_dir: str, summit_title: str, entries: list[dict]) -> list[dict]:
    """给「信息跟进」订阅列表的"检查更新"用：这个标题对应的输出目录下，manifest
    里已经有哪些 id，entries 里不在这份 id 集合里的就是新内容。跟 skip_existing
    在 process_job() 里用的是同一份 manifest、同一个"entry id"概念，不另外
    在订阅记录里维护一份可能跟 manifest 脱节的"已知 id 列表"。
    """
    out_dir = summit_output_path(output_base_dir, summit_title)
    manifest = _load_manifest(out_dir)
    known_ids = set(manifest.get("entries") or {})
    known_ids |= set(match_moved_entries(manifest.get("entries") or {}, entries))   # 换了 id 的老内容
    return [e for e in entries if e.get("id") and e["id"] not in known_ids]


def probe_overall_summary(output_base_dir: str, summit_title: str) -> bool:
    """给"重新粘贴同一个链接、再点一次获取议题列表"这条路径用的轻量探测：
    这个标题对应的输出目录下，manifest 里是不是已经有一份真正生成成功过的
    大会/节目总结。

    背景：process_job() 里"沿用已有总结、不重新生成"这个省 token 的默认值，
    原来只在走「导入已经生成过的本地目录」时才会把选择露给用户看——但后端
    判断要不要沿用，靠的是 manifest 里有没有真实总结，跟用户是不是走了导入
    这条路径无关。于是重新粘贴同一个播放列表链接（检查有没有新议题最自然的
    操作）如果发现了新议题、点了开始生成，也会命中"有真实总结"这个条件，
    在用户完全没看到任何选择的情况下，默默沿用旧总结、不把新议题纳进去。
    这个函数就是让「重新发现」也能在开始生成前，把同一个选择露出来。

    只看 manifest，不读议题列表、不解析 README——import_output_directory()
    那套完整解析是为了真正导入议题列表用的，这里只是要在开始生成之前问一句
    "有没有旧总结"，没必要付那份代价，也不需要目录已经存在（全新播放列表时
    manifest 读不到，视为没有旧总结）。
    """
    out_dir = summit_output_path(output_base_dir, summit_title)
    manifest = _load_manifest(out_dir)
    overall_summary = manifest.get("overall_summary")
    return bool(overall_summary) and not _is_failed_overall_summary(overall_summary)


def _save_manifest(out_dir: str, manifest: dict) -> None:
    # 拿着处理记录的锁存；阅读页上手动填的会议时间（event_dates，source=manual）以磁盘上的为准，
    # 不会被这里手里那份任务开始时读的旧副本冲掉（core/manifest.save）
    core_manifest.save(out_dir, manifest)


def agenda_session_date(entry: dict) -> str:
    """这一场在议程上是哪天开的（YYYY-MM-DD）：官网议程给了日期（agenda_meta.day 是 2026-10-13 这样的）才有；
    只给了星期几（「Saturday」）的不算。没有就沿用条目里已经记着的 session_date。"""
    meta = entry.get("agenda_meta") if isinstance(entry.get("agenda_meta"), dict) else {}
    day = str(meta.get("day") or "")
    return (summit_dates.iso_day(day) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) else "") \
        or summit_dates.iso_day(entry.get("session_date"))


_README_TOPIC_GROUP_HEADING_RE = re.compile(r"^\*\*(.+?)\*\*\s*$")
_README_TOPIC_ITEM_RE = re.compile(r"^-\s*(?:\[(.+?)\]\([^)]*\)|(.+?))\s*$")


def _parse_topic_index_from_readme(out_dir: str, manifest: dict) -> dict[str, list[str]]:
    """兜底方案：manifest 里没有存过 topic_groups 时（比如导入了这个功能上线之前生成的
    旧目录），直接读磁盘上已经生成好的总结文件，从渲染好的"### 主题索引"小节里把
    {主题名: [标题, ...]} 解析出来，再按标题反查回 manifest 里对应的议题 id。旧版总结
    没有这一节、或者当年生成总结时模型没按格式输出主题索引，就解析不到，返回空字典
    （调用方按"没有可用的主题分组"处理，不报错）。
    """
    readme_path = _existing_summary_path(out_dir)
    if not readme_path:
        return {}
    try:
        with open(readme_path, encoding="utf-8") as f:
            content = f.read()
    except OSError:
        return {}
    m = _TOPIC_INDEX_HEADING_RE.search(content)
    if not m:
        return {}
    rest = content[m.end():]
    end_m = re.search(r"^##\s+\S", rest, re.MULTILINE)  # 下一节（「议题列表」）开始的地方，主题索引到此为止
    section = rest[: end_m.start()] if end_m else rest

    manifest_entries: dict[str, dict] = manifest.get("entries") or {}
    by_title: dict[str, str] = {}
    by_normalized: dict[str, str] = {}
    for eid, row in manifest_entries.items():
        if not row.get("ok"):
            continue
        title = (row.get("entry") or {}).get("title")
        if not title:
            continue
        by_title[title] = eid
        by_normalized[_normalize_title(title)] = eid

    groups: dict[str, list[str]] = {}
    current_name: Optional[str] = None
    for line in section.splitlines():
        stripped = line.strip()
        hm = _README_TOPIC_GROUP_HEADING_RE.match(stripped)
        if hm:
            current_name = hm.group(1).strip()
            groups.setdefault(current_name, [])
            continue
        if current_name is None:
            continue
        im = _README_TOPIC_ITEM_RE.match(stripped)
        if not im:
            continue
        label = (im.group(1) or im.group(2) or "").strip()
        if not label:
            continue
        eid = by_title.get(label) or by_normalized.get(_normalize_title(label))
        if eid and eid not in groups[current_name]:
            groups[current_name].append(eid)

    return {name: ids for name, ids in groups.items() if ids}


def _get_or_backfill_topic_groups(out_dir: str, manifest: dict) -> dict[str, list[str]]:
    """manifest 里已经存过 topic_groups 就直接用；没有就尝试从磁盘上已有的 README.md
    现读现解析，解析出来的话顺带回填进 manifest（下次不用重新解析）。纯本地解析，
    不需要重新调用模型、不需要 API Key。
    """
    topic_groups: dict[str, list[str]] = manifest.get("topic_groups") or {}
    if topic_groups:
        return topic_groups
    topic_groups = _parse_topic_index_from_readme(out_dir, manifest)
    if topic_groups:
        # 读、解析总结文件在事务外；回填是一个短事务，只写 topic_groups，磁盘上这期间已经有了的不盖
        def backfill(m: dict) -> dict[str, list[str]]:
            if not m.get("topic_groups"):
                m["topic_groups"] = topic_groups
            return m["topic_groups"]

        topic_groups = core_manifest.update(out_dir, backfill, into=manifest)
    return topic_groups


def list_topic_groups(out_dir: str) -> list[dict]:
    """列出这个输出目录已知的主题分组（来自大会总结里的"主题索引"），供界面渲染成勾选列表。
    manifest 里没有缓存过就现读 README.md 解析一遍；两边都没有（还没生成过总结，或者
    生成总结时模型没按格式输出主题索引）就返回空列表。
    """
    manifest = _load_manifest(out_dir)
    topic_groups = _get_or_backfill_topic_groups(out_dir, manifest)
    entries = manifest.get("entries", {})
    result = []
    for name, ids in topic_groups.items():
        titles = [(entries[eid].get("entry") or {}).get("title") or eid for eid in ids if eid in entries]
        if titles:
            result.append({"name": name, "count": len(titles), "titles": titles})
    return result


def import_output_directory(path: str) -> dict:
    """导入一个此前已经用本工具处理过的输出目录（本机之前跑过、或者从别处拷贝过来的），
    不重新解析播放列表、不重新请求网络，直接从目录里的 .manifest.json（.manifest.json
    不存在时先按老规矩从 transcripts/speech 目录扫描补一份）还原出议题列表、节目类型、
    来源链接，返回的结构和 fetch_playlist() 一致，好让前端"选择议题"那一整套流程直接
    复用：用户可以照常勾选议题，只重试失败项、补生成小结/演讲稿，或者重新生成一遍
    大会/节目总结——不需要原始播放列表链接还能不能打开。
    """
    path = os.path.realpath(os.path.abspath(os.path.expanduser(path)))
    if not os.path.isdir(path):
        raise RuntimeError(f"目录不存在：{path}")

    manifest = _load_manifest(path)
    _repair_in_transaction(path, manifest, _bootstrap_manifest_from_disk)
    manifest_entries: dict[str, dict] = manifest.get("entries") or {}
    if not manifest_entries:
        raise RuntimeError(
            "这个目录里没有找到任何已生成的议题（没有 .manifest.json，也没能从 "
            "transcripts/speech 子目录扫描出内容），确认选的是会议整理生成的输出目录"
        )

    readme_path = _existing_summary_path(path)
    readme_content = ""
    if readme_path:
        try:
            with open(readme_path, encoding="utf-8") as f:
                readme_content = f.read()
        except OSError:
            readme_content = ""

    dir_basename = os.path.basename(path)
    title_m = re.search(r"^#\s+(.+)$", readme_content, re.MULTILINE) if readme_content else None
    candidate_title = title_m.group(1).strip() if title_m else ""
    # 只有「按候选标题重新 sanitize 一遍，能精确还原出目录名」时才用这个更好看的原始标题；
    # 否则（比如目录被手动改过名）就直接用目录名本身，保证后面 /api/run 用同一个标题算
    # 出来的输出目录，还是这一个目录，而不是意外新建一个。
    summit_title = (
        candidate_title if candidate_title and (sanitize_filename(candidate_title) == dir_basename or
            os.path.realpath(summit_output_path(os.path.dirname(path), candidate_title)) == path)
        else dir_basename
    )

    content_type = manifest.get("content_type")
    if content_type not in ("summit", "series"):
        # 这个功能上线之前生成的旧目录没存过这个字段，退化猜一次。
        if any((r.get("entry") or {}).get("source_type") == "substack" for r in manifest_entries.values()):
            content_type = "series"
        elif "所属节目" in readme_content or "节目总结" in readme_content:
            content_type = "series"
        else:
            content_type = "summit"

    source_url = manifest.get("source_url") or ""
    if not source_url and readme_content:
        url_m = re.search(r"^>\s*来源播放列表：(\S+)", readme_content, re.MULTILINE)
        source_url = url_m.group(1) if url_m else ""

    collection = manifest.get("collection")
    if collection:
        from .recording_groups import canonical_title
        summit_title = canonical_title(summit_title, collection)
    entries = []
    for row in sorted(manifest_entries.values(), key=lambda r: r.get("rank") or 0):
        entry = dict(row.get("entry") or {})
        if not entry.get("id"):
            continue
        entry.setdefault("duration", 0)
        if collection:
            entry["collection"] = collection
        entry.setdefault("is_raw_session", False)
        entry["session_type"] = session_types.classify(entry)
        entry["rank"] = row.get("rank")
        entries.append(entry)
    if not entries:
        raise RuntimeError("这个目录里的 .manifest.json 没有可用的议题记录")

    return {
        "summit_title": summit_title,
        "playlist_id": dir_basename,
        "entries": entries,
        "content_type": content_type,
        "source_url": source_url,
        "output_dir": os.path.dirname(path),
        # 导入目录本身的绝对路径（不是上面那个父目录）——前端读取这个目录已有的主题分组
        # （/api/topic_groups）、生成主题总结（/api/topic_summary）时要用这个，不能用
        # output_dir（那是给 /api/run 重新拼出同一个目录用的，指向的是父目录）。
        "imported_dir": path,
        # 已经有大会/节目总结了——前端据此决定要不要让用户选"沿用还是重新生成"，
        # 不然默认重新点「开始生成」就会白白重新调用一次模型生成总结，浪费 token。
        # 上一次生成失败留下的占位文本不算"有总结"：不然默认会选中"沿用"，把失败
        # 原因当成总结继续用下去，还看不出发生过什么。
        "has_overall_summary": bool(manifest.get("overall_summary")) and not _is_failed_overall_summary(manifest.get("overall_summary")),
    }


def _custom_selection_key(entry_ids: list[str]) -> str:
    """手选议题这条路的"这批议题算同一次选择"判定：跟顺序无关（界面上先勾 A 后勾 B，
    跟先勾 B 后勾 A 应该是同一次选择），去重后按字典序拼起来。"""
    return ",".join(sorted({e.strip() for e in entry_ids if e.strip()}))


def _remembered_custom_label(out_dir: str, entry_ids: list[str]) -> str:
    """标题留空、走 AI 自动概括那条路，文件名要等模型生成完才知道——但"沿用/重新
    生成"这个选择得在用户点生成之前就能判断。这里记一笔"这批 entry_ids 上次自动
    概括出的标题是什么"，下次同一批 entry_ids 再来（哪怕还是留空标题）就能查到。
    """
    manifest = _load_manifest(out_dir)
    key = _custom_selection_key(entry_ids)
    if not key:
        return ""
    return (manifest.get("custom_topic_labels") or {}).get(key, "")


def _remember_custom_label(out_dir: str, entry_ids: list[str], label: str) -> None:
    key = _custom_selection_key(entry_ids)
    if not key or not label:
        return
    # 短事务：只写 custom_topic_labels 里这一项；一样就不写（update 前后没变不写）
    def remember(m: dict) -> None:
        labels = m.get("custom_topic_labels")
        if not isinstance(labels, dict):
            labels = m["custom_topic_labels"] = {}
        labels[key] = label

    core_manifest.update(out_dir, remember)


def probe_custom_topic_summary(out_dir: str, entry_ids: list[str], label: str) -> dict:
    """给"手选议题生成聚焦总结"的"沿用/重新生成"选择用：标题手填了就直接探测
    对应文件；标题留空（走自动概括）就先查这批议题上次概括出的标题是什么，
    查得到再探测那份文件在不在。返回 {"exists", "label"}——label 是探测时
    实际用的标题（可能是从记录里查出来的），调用方要用它，不能再假设是空的。
    """
    label = (label or "").strip()
    if not label:
        label = _remembered_custom_label(out_dir, entry_ids)
    if not label:
        return {"exists": False, "label": ""}
    path = os.path.join(out_dir, "topics", sanitize_filename(label, 80) + ".md")
    return {"exists": os.path.isfile(path), "label": label}


def probe_topic_summary(out_dir: str, label: str) -> bool:
    """探测这个标签对应的主题总结文件是不是已经生成过——给"按主题生成聚焦总结"
    "手选议题生成聚焦总结"两处前端用，决定要不要露出"沿用/重新生成"的选择，跟
    probe_overall_summary() 是同一个道理，不然默认重新点一下生成按钮就会白白
    重新调用一次模型，浪费 token。标题留空走自动概括标题那条路时，文件名要
    等模型生成完才知道，没法提前探测，调用方直接跳过、不露出这个选择即可。
    """
    label = label.strip()
    if not label:
        return False
    path = os.path.join(out_dir, "topics", sanitize_filename(label, 80) + ".md")
    return os.path.isfile(path)


def generate_topic_summary(
    *, out_dir: str, summit_title: str, content_type: str, theme_names: list[str],
    backend: str, api_key: str, model: str, api_base: str, reuse: bool = False, stop_flag=None,
) -> dict:
    """从已经跑完的大会/节目总结的主题分组里，挑出选中的一个或几个主题，把这些主题下的议题
    单独抽出来再生成一份聚焦总结（复用各议题已有的小结，不重新下载字幕/不重新调用逐议题小结），
    存到 out_dir/topics/ 下。选中多个主题时，两个主题下都出现的议题只算一次，一起生成一份总结。
    """
    manifest = _load_manifest(out_dir)
    manifest_entries: dict[str, dict] = manifest.get("entries", {})
    topic_groups = _get_or_backfill_topic_groups(out_dir, manifest)
    gone = [n for n in theme_names if n not in topic_groups]
    if gone and len(gone) == len(theme_names):
        raise SummarizeError(
            f"「{'」「'.join(gone)}」在现在的总结里已经没有了——总结重新生成过、主题分组换了。"
            f"刷新页面重新勾选；现在的主题有：{'、'.join(list(topic_groups)[:12])}")

    entry_ids: list[str] = []
    seen: set[str] = set()
    for name in theme_names:
        for eid in topic_groups.get(name, []):
            if eid not in seen:
                seen.add(eid)
                entry_ids.append(eid)
    return _compose_topic_summary(
        out_dir=out_dir, summit_title=summit_title, content_type=content_type,
        entry_ids=entry_ids, label="、".join(theme_names), manifest_entries=manifest_entries,
        backend=backend, api_key=api_key, model=model, api_base=api_base,
        not_found_error="选中的主题下没有找到任何已经生成成功的议题（这些议题可能还没处理完或处理失败了）",
        reuse=reuse, stop_flag=stop_flag,
    )


def generate_custom_topic_summary(
    *, out_dir: str, summit_title: str, content_type: str, entry_ids: list[str], label: str,
    backend: str, api_key: str, model: str, api_base: str, reuse: bool = False, stop_flag=None,
) -> dict:
    """跟 generate_topic_summary() 是同一件事的另一个入口：那边的议题是从大会/节目总结
    自动分出的"主题分组"里反查出来的，这边的 entry_ids 是用户直接在议题列表里手工勾出来的，
    不依赖、也不需要总结解析出"主题索引"这一节——没生成过总结、或者上次生成时模型没按
    格式输出主题索引的目录，一样能用这条路径手选几个感兴趣的议题单独出一份聚焦总结。
    """
    manifest = _load_manifest(out_dir)
    manifest_entries: dict[str, dict] = manifest.get("entries", {})
    label = label.strip()
    return _compose_topic_summary(
        out_dir=out_dir, summit_title=summit_title, content_type=content_type,
        entry_ids=entry_ids, label=label, manifest_entries=manifest_entries,
        backend=backend, api_key=api_key, model=model, api_base=api_base,
        not_found_error="勾选的议题里没有找到任何已经生成成功的，请确认是不是还没处理完或处理失败了",
        auto_title=not label, reuse=reuse, stop_flag=stop_flag,
    )


def _compose_topic_summary(
    *, out_dir: str, summit_title: str, content_type: str, entry_ids: list[str], label: str,
    manifest_entries: dict[str, dict], backend: str, api_key: str, model: str, api_base: str,
    not_found_error: str, auto_title: bool = False, reuse: bool = False, stop_flag=None,
) -> dict:
    """按主题分组、或手选议题生成聚焦总结的共用部分：给定一批 entry_ids 和一个标签，
    过滤出真正生成成功的议题、拼提示词、调用模型、渲染、存到 out_dir/topics/ 下。
    两个调用方只在"entry_ids 从哪来"和"label 怎么定"上不同，其余完全一样。
    """
    seen: set[str] = set()
    unique_ids = [eid for eid in entry_ids if not (eid in seen or seen.add(eid))]
    rows = [manifest_entries[eid] for eid in unique_ids
           if eid in manifest_entries and manifest_entries[eid].get("ok")]
    if not rows:
        raise SummarizeError(not_found_error)

    # 标题手填/主题名时，文件名在调用模型之前就能算出来；留空走自动概括标题的
    # 那条路本身算不出文件名，但如果这批 entry_ids 之前概括过一次，记录里能查到
    # 上次用的标题——两种情况选了"沿用已有的"、且文件确实存在，都直接读文件返回，
    # 完全不碰模型。查不到记录（这批议题是第一次选、或者上次没能顺利存下记录）
    # 就照常往下走生成，不能假装"没有旧总结"这件事本身能拦住生成。
    if reuse:
        recall_label = label if not auto_title else _remembered_custom_label(out_dir, entry_ids)
        if recall_label:
            fname = sanitize_filename(recall_label, 80) + ".md"
            path = os.path.join(out_dir, "topics", fname)
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as f:
                    content = f.read()
                return {"content": content, "relative_path": os.path.join("topics", fname), "count": len(rows)}

    unit = "期数" if content_type == "series" else "议题"
    topic_list = "\n".join(
        f"- {r['entry']['title']}"
        + (f"：{r['summary']['tldr']}" if r.get("summary") and r["summary"].get("tldr") else "")
        for r in rows
    )
    if auto_title:
        prompt = TOPIC_SUMMARY_AUTO_TITLE_PROMPT.format(
            summit_title=summit_title, unit=unit, count=len(rows), topic_list=topic_list,
        )
    else:
        prompt = TOPIC_SUMMARY_PROMPT.format(
            summit_title=summit_title, theme_name=label, unit=unit,
            count=len(rows), topic_list=topic_list,
        )
    body = _cached_summarize(
        prompt, backend, api_key=api_key, model=model, api_base=api_base,
        # 篇幅要求比之前提了 2-3 倍（8-12 段综述 + 15-25 条要点），8000 tokens 装不下，
        # 提到 20000——跟大会总结用的上限一样，也是 Anthropic SDK 非流式调用允许的
        # 单次输出上限（约 21000，再高就得改流式接口）。
        max_tokens=20000, timeout=600, cache_dir=llm_cache_dir(out_dir),
        # reuse=False 只会在用户手动选了"重新生成一遍"时才出现（默认/没有旧文件时
        # 都是 reuse=True）：这时选择和内容大概率跟上次一模一样，提示词逐字相同，
        # 不强制跳过缓存的话，用户点"重新生成"只会原样拿回旧文本，跟没点一样。
        force=not reuse, stop_flag=stop_flag,
    )
    if auto_title:
        label, body = _extract_auto_title(body, fallback=f"手选 {len(rows)} 个")

    lines = [
        f"# {label}", "",
        f"> 由会议整理从「{summit_title}」提取生成于 {time.strftime('%Y-%m-%d %H:%M')}，"
        f"涵盖 {len(rows)} 个{unit}", "",
        body.strip(), "",
        f"### 包含的{unit}", "",
    ]
    for r in rows:
        link = _row_link(r, from_subdir="topics")
        row_label = r["entry"]["title"]
        lines.append(f"- [{row_label}]({link})" if link else f"- {row_label}")
    content = "\n".join(lines).rstrip() + "\n"

    topics_dir = os.path.join(out_dir, "topics")
    os.makedirs(topics_dir, exist_ok=True)
    fname = sanitize_filename(label, 80) + ".md"
    path = os.path.join(topics_dir, fname)
    if os.path.isfile(path):
        # 重新生成专题：在旧专题上做的笔记接回去
        try:
            with open(path, encoding="utf-8") as f:
                content = core_notes.carry_over(f.read(), content, locate=_closest_mark_span)[0]
        except OSError:
            pass
    atomic.write_text(path, content)
    if auto_title:
        _remember_custom_label(out_dir, entry_ids, label)
    return {"content": content, "relative_path": os.path.join("topics", fname), "count": len(rows)}


def list_manifest_entries(out_dir: str) -> list[dict]:
    """列出这个输出目录里 manifest 记录过的全部议题（不分主题、不去重成组），按已知顺序
    排好，供界面渲染成"手选议题"的勾选列表。跟 list_topic_groups() 不同：那个只列出模型
    自动分出来、且能在 manifest/README 里解析到的主题分组——没生成过总结、或者模型这次
    没按格式输出主题索引时会是空列表；这个只要 manifest 里有议题记录就总能列出来，跟
    有没有总结、总结解析得顺不顺利没关系。
    """
    manifest = _load_manifest(out_dir)
    entries = manifest.get("entries", {})
    rows = sorted(entries.items(), key=lambda kv: kv[1].get("rank", 0))
    return [
        {
            "id": eid,
            "title": row.get("entry", {}).get("title") or eid,
            "ok": bool(row.get("ok")),
        }
        for eid, row in rows
    ]


# 旧格式修复函数在 manifest_repair.py；这里转出，旧调用方和测试照旧用 pipeline.<名字>
from .manifest_repair import (  # noqa: E402,F401
    _bootstrap_manifest_from_disk, _repair_manifest_paths, _prefer_original_manifest_paths,
)



_FNAME_RANK_PREFIX_RE = re.compile(r"^\d+_(.+)$")


def _undo_renames(out_dir: str, done: list[tuple[str, str]]) -> None:
    """把已经做了的改名（(原名, 新名)，相对 out_dir，按做的先后）倒着改回去。改不回去的跳过（尽力而为）。"""
    for src, dst in reversed(done):
        try:
            os.rename(os.path.join(out_dir, dst), os.path.join(out_dir, src))
        except OSError as e:
            print(f"[renumber] 改回失败，临时文件留在原地：{os.path.join(out_dir, dst)}，本来要改回：{os.path.join(out_dir, src)}（{e}）",
                  file=sys.stderr)


def _rename_tracked(out_dir: str, src: str, dst: str, done: list[tuple[str, str]]) -> None:
    os.rename(os.path.join(out_dir, src), os.path.join(out_dir, dst))
    done.append((src, dst))


def _edit_doc_locked(path: str, transform: Callable[[str], str]) -> bool:
    """改一篇文档正文：读、算、写都在 clips.DOC_LOCK 里（阅读页写划线、批注也拿它），写之前再核对一次
    文件的修改时间和大小，变了就跳过并记一行。返回是否写了。读不了、写不了的静默跳过（尽力而为）。
    只能在没拿 manifest_lock 时调：锁序是 DOC_LOCK 在外、manifest_lock 在内，反过来会死锁。"""
    from core import clips
    with clips.DOC_LOCK:
        try:
            st = os.stat(path)
            with open(path, encoding="utf-8") as f:
                content = f.read()
        except OSError:
            return False
        new_content = transform(content)
        if new_content == content:
            return False
        try:
            st2 = os.stat(path)
            if (st2.st_mtime_ns, st2.st_size) != (st.st_mtime_ns, st.st_size):
                print(f"[renumber] 文档在改链接期间被别处改了，这一篇跳过：{path}", file=sys.stderr)
                return False
            atomic.write_text(path, new_content)
        except OSError:
            return False
        return True


def _fix_cross_links(out_dir: str, rows, path_changes: dict[str, str], keys: tuple[str, ...],
                     note_links: bool = False) -> None:
    """改名之后，各文档里彼此的相对链接（"../speech/xxx.md" 这种）和方括号里显示的旧文件名跟着改。
    只改文档正文，不碰处理记录；在事务外做（文件夹由占目录保护，见 docs/处理记录格式.md「重编号」）。
    每篇的读改写在 clips.DOC_LOCK 里（_edit_doc_locked）。"""
    for row in rows:
        for key in keys:
            rel = row.get(key)
            if not rel:
                continue
            p = os.path.join(out_dir, rel)
            if not os.path.exists(p):
                continue
            def fix(content: str) -> str:
                new_content = content
                for old_rel, new_rel in path_changes.items():
                    new_content = new_content.replace(f"../{old_rel})", f"../{new_rel})")
                    if note_links:
                        new_content = new_content.replace(f"(<{old_rel}>)", f"(<{new_rel}>)")  # 单集笔记里的链接
                        new_content = new_content.replace(f"(<../{old_rel}>)", f"(<../{new_rel}>)")  # notes/ 里的笔记
                    # 链接的方括号显示文字用的是文件名本身（如 "[015_xxx.md](../speech/015_xxx.md)"），
                    # 光改 href 里的路径不够，显示文字里的旧文件名也要一并替换。
                    old_base, new_base = os.path.basename(old_rel), os.path.basename(new_rel)
                    if old_base != new_base:
                        new_content = new_content.replace(f"[{old_base}]", f"[{new_base}]")
                return new_content

            _edit_doc_locked(p, fix)


def _relink_summary(manifest: dict, path_changes: dict[str, str]) -> None:
    """总结里主题索引的链接（(<speech/001_x.md>)）跟着改名。"""
    if path_changes and manifest.get("overall_summary"):
        text = manifest["overall_summary"]
        for old_rel, new_rel in path_changes.items():
            text = text.replace(f"(<{old_rel}>)", f"(<{new_rel}>)").replace(f"({old_rel})", f"({new_rel})")
        manifest["overall_summary"] = text


def _renumber_by_order(out_dir: str, manifest: dict, order_map: dict[str, float],
                        report: Callable[..., None]) -> dict[str, int]:
    """按 order_map（video_id -> 排序权重，通常来自"按议程重新排序"）统一重新编号：
    处理记录里已经生成好的议题，如果编号变了就把 transcripts/speech 里对应的文件改名，
    并同步修正这两个文件互相之间的相对链接；order_map 覆盖不到的议题保留原有相对顺序，
    排在后面。返回 {video_id: 新编号}，供本次运行里"还没处理过的新议题"直接使用，
    不用再各自去猜编号。

    一个短事务（core.manifest.update）：按磁盘上最新的各行算编号，改文件名，改行里的编号、路径和总结里的链接，存。
    文件改名和记录写在同一把锁里，拿锁读记录的人看不到行指着不在的文件。事务出错（改名失败、存不进去）时
    已经改的名字倒着改回去，记录不写。文档正文里彼此的链接在事务后改（只改正文，不碰记录）。
    进程在事务中途被杀：见 docs/处理记录格式.md「重编号和按日期改名」。事务后 manifest 是磁盘上最新的。
    """
    logs: list[str] = []
    done: list[tuple[str, str]] = []

    def renumber(m: dict) -> tuple[dict[str, int], dict[str, str]]:
        manifest_entries = m["entries"]
        all_ids = set(manifest_entries.keys()) | set(order_map.keys())

        def sort_key(vid: str):
            if vid in order_map:
                return (0, order_map[vid])
            old_rank = manifest_entries.get(vid, {}).get("rank")
            return (1, old_rank if old_rank is not None else float("inf"))

        ordered_ids = sorted(all_ids, key=sort_key)
        rank_map = {vid: i for i, vid in enumerate(ordered_ids, start=1)}

        path_changes: dict[str, str] = {}
        planned: list[tuple[dict, str, str, str]] = []
        for vid, new_rank in rank_map.items():
            row = manifest_entries.get(vid)
            if not row:
                continue
            if row.get("rank") == new_rank:
                continue
            for key, subdir in (("relative_path", "transcripts"), ("speech_relative_path", "speech"), ("speech_en_relative_path", "speech")):
                old_rel = row.get(key)
                if not old_rel:
                    continue
                if not os.path.exists(os.path.join(out_dir, old_rel)):
                    continue
                mm = _FNAME_RANK_PREFIX_RE.match(os.path.basename(old_rel))
                suffix = mm.group(1) if mm else os.path.basename(old_rel)
                new_rel = os.path.join(subdir, f"{new_rank:03d}_{suffix}")
                if new_rel != old_rel:
                    planned.append((row, key, old_rel, new_rel))
            row["rank"] = new_rank

        # 两步改名：先全部挪到临时名，再挪到最终名。按议程重排常常是互相换位
        # （001↔003），逐个直接改名时每一步的目标都被还没改名的文件占着，一个都改不成，
        # rank 却已经改了，README 顺序和文件名前缀对不上。
        moving = {old_rel for _, _, old_rel, _ in planned}
        targets = {new_rel for _, _, _, new_rel in planned}
        staged: list[tuple[dict, str, str, str, str]] = []
        for i, (row, key, old_rel, new_rel) in enumerate(planned):
            if os.path.exists(os.path.join(out_dir, new_rel)) and new_rel not in moving:
                # 目标名被一个不参与这次重排的文件占着（多半是用户自己放进来的）：不动那个文件，
                # 这一篇换个带 _2/_3 的名字。编号前缀照样是新编号，README 顺序和文件名对得上。
                stem, ext = os.path.splitext(new_rel)
                ending = "_EN" if key == "speech_en_relative_path" else ""
                if ending and stem.endswith(ending):
                    stem = stem[:-len(ending)]
                n = 2
                while (os.path.exists(os.path.join(out_dir, f"{stem}_{n}{ending}{ext}")) and f"{stem}_{n}{ending}{ext}" not in moving) \
                        or f"{stem}_{n}{ending}{ext}" in targets:
                    n += 1
                alt = f"{stem}_{n}{ending}{ext}"
                logs.append(f"  ⚠️ 目标文件名已被别的文件占用（没动它）：{new_rel}，这一篇改名为 {os.path.basename(alt)}")
                targets.add(alt)
                new_rel = alt
            tmp_rel = f"{new_rel}.renumbering-{i}"
            _rename_tracked(out_dir, old_rel, tmp_rel, done)
            staged.append((row, key, old_rel, tmp_rel, new_rel))
        for row, key, old_rel, tmp_rel, new_rel in staged:
            _rename_tracked(out_dir, tmp_rel, new_rel, done)
            row[key] = new_rel
            path_changes[old_rel] = new_rel
        # 大会总结里主题索引的链接也指着旧文件名
        _relink_summary(m, path_changes)
        return rank_map, path_changes

    try:
        rank_map, path_changes = core_manifest.update(out_dir, renumber, into=manifest)
    except BaseException:
        _undo_renames(out_dir, done)
        raise
    for line in logs:
        report(log=line)
    if path_changes:
        # 改名之后，transcripts 和 speech 两边文档里彼此的相对链接也要跟着修正，否则点进去会 404。
        _fix_cross_links(out_dir, list(manifest["entries"].values()), path_changes,
                         ("relative_path", "speech_relative_path", "speech_en_relative_path"))
        report(log=f"已按新顺序把 {len(path_changes)} 个已生成的文件重新编号", stage="renumber")
    return rank_map


def _read_summit_title_from_readme(out_dir: str) -> str:
    """从输出目录已有的总结文件里读回原始的会议/节目标题（第一个一级标题），
    读不到就退化用目录名——目录名本身就是 sanitize_filename() 处理过的安全版本，
    保证重新生成总结时标题不会丢。
    """
    readme_path = _existing_summary_path(out_dir)
    if readme_path:
        try:
            with open(readme_path, encoding="utf-8") as f:
                content = f.read()
            m = re.search(r"^#\s+(.+)$", content, re.MULTILINE)
            if m:
                return m.group(1).strip()
        except OSError:
            pass
    return os.path.basename(out_dir)


def refresh_series_outputs(out_dir: str) -> dict:
    """不调模型：给一个节目文件夹补上单集笔记、按新格式重写节目主页（节目总结原样保留，
    下次更新时才会改成「内容总结 + 长期主线」）。改版前处理过的节目用这个转一次。"""
    manifest = _load_manifest(out_dir)
    if manifest.get("content_type") == "summit":
        raise ValueError(f"{out_dir} 是会议/峰会的目录，不是节目")
    manifest_entries = manifest["entries"]
    full_rows = sorted(manifest_entries.values(), key=lambda r: r.get("rank", 0))
    before = sum(1 for r in full_rows if r.get("note_relative_path"))
    # 笔记文件在事务外写；写回只写变了的笔记路径（短事务），事务后按磁盘上最新的各行出主页
    if _write_episode_notes_and_save(out_dir, manifest, full_rows):
        full_rows = sorted(manifest_entries.values(), key=lambda r: r.get("rank", 0))
    logo = "../logo.svg" if os.path.exists(os.path.join(os.path.dirname(out_dir), "logo.svg")) else None
    _write_summary(out_dir, render_series_index_md(
        _read_summit_title_from_readme(out_dir), manifest.get("source_url") or "",
        manifest.get("overall_summary"), full_rows, logo))
    return {"notes": sum(1 for r in full_rows if r.get("note_relative_path")), "new_notes":
            sum(1 for r in full_rows if r.get("note_relative_path")) - before}


def rename_series_by_date(out_dir: str, content_type: Optional[str] = None,
                           report: Optional[Callable[..., None]] = None) -> dict:
    """把已经生成好的播客/访谈类节目文档，从编号命名（001_xxx.md）批量改成播出日期
    前缀命名（20260915_xxx.md）；纯本地操作——只改文件名、manifest、互相之间的链接、
    README，不重新下载字幕/正文，也不调用 LLM。
    - 已经是日期前缀的文件直接跳过，可以放心重复点。
    - manifest 里还没记录播出日期的 YouTube 议题（多是这个功能上线前生成的旧内容），
      用一次轻量元信息请求补一次日期（不下载字幕，比正常处理快得多）；单条拿不到
      （比如视频已下架/私有化）就跳过那一条，不影响其它议题。
    - Substack 议题按理发现阶段就带了发布日期，缺失的情况很少见，这里不额外重新
      请求，直接跳过并计入 skipped_no_date。
    """
    def _report(**kw):
        if report:
            report(**kw)

    out_dir = os.path.realpath(os.path.abspath(os.path.expanduser(out_dir)))
    manifest = _load_manifest(out_dir)
    manifest_entries: dict[str, dict] = manifest.get("entries") or {}
    if not manifest_entries:
        raise RuntimeError("这个目录里没有找到任何已生成的议题")

    # 顺手把这次确认过的节目类型存回 manifest——很多旧目录当初没存过这个字段，
    # 存一次以后重跑这个功能（或者以后导入这个目录）就不用每次都靠猜/靠调用方传参了。
    # 短事务，只写这一个键（事务后 manifest 是磁盘上最新的）
    def write_type(m: dict) -> str:
        m["content_type"] = content_type or m.get("content_type") or "summit"
        return m["content_type"]

    effective_content_type = core_manifest.update(out_dir, write_type, into=manifest)
    manifest_entries = manifest["entries"]
    if effective_content_type != "series":
        return {
            "renamed": 0, "dates_backfilled": 0, "skipped_no_date": 0, "already_dated": 0,
            "skipped_not_series": True,
        }

    def is_dated(row: dict) -> bool:
        rel = row.get("relative_path")
        return bool(rel and _PUBLISH_DATE_RE.match(os.path.basename(rel).split("_", 1)[0]))

    # 联网补播出日期：在事务外做，只记下补到的日期字段 {条目 id: {字段: 值}}，改名的事务里再写进行
    fetched: dict[str, dict] = {}
    for row in sorted((r for r in manifest_entries.values() if r.get("ok")), key=lambda r: r.get("rank") or 0):
        entry = row.get("entry") or {}
        vid = entry.get("id")
        video_url = _safe_video_url(vid)
        if is_dated(row) or entry.get("publish_date") or not video_url \
                or entry.get("source_type") in ("substack", "rss", "wechat", "article"):
            continue
        _report(log=f"正在获取播出日期：{entry.get('title') or 'untitled'}", stage="rename")
        try:
            ydl_opts = {"skip_download": True, "quiet": True, "no_warnings": True, "ignoreerrors": True}
            with _youtube_dl(ydl_opts) as ydl:
                video_info = ydl.extract_info(video_url, download=False) or {}
            publish_date = video_info.get("upload_date") or ""
        except Exception:  # noqa: BLE001
            video_info, publish_date = {}, ""
        if publish_date:
            stamped = dict(entry)
            stamp_video_publish(stamped, video_info)
            fetched[vid] = {k: stamped.get(k, core_manifest.ABSENT) for k in set(stamped) | set(entry)
                            if stamped.get(k, core_manifest.ABSENT) != entry.get(k, core_manifest.ABSENT)}

    logs: list[str] = []
    done: list[tuple[str, str]] = []

    def rename(m: dict) -> tuple[dict, dict[str, str], list[tuple[str, str]]]:
        """一个短事务：按磁盘上最新的各行补日期、定新名字、改文件名、写行里的路径和总结里的链接。
        文件改名和记录写在同一把锁里；出错时改过的名字倒着改回去（见 _renumber_by_order）。"""
        stats = {"renamed": 0, "dates_backfilled": 0, "skipped_no_date": 0, "already_dated": 0}
        path_changes: dict[str, str] = {}
        date_lines: list[tuple[str, str]] = []    # (改名后的文件, 播出日期)：事务后补「播出时间」那一行
        used_names: set[str] = set()
        rows = sorted((r for r in m["entries"].values() if isinstance(r, dict) and r.get("ok")),
                      key=lambda r: r.get("rank") or 0)
        for row in rows:
            entry = row.get("entry") or {}
            title = entry.get("title") or "untitled"
            if is_dated(row):
                # 已经是日期前缀命名了（比如之前点过这个功能，或者本来就是按新版本生成的）。
                stats["already_dated"] += 1
                used_names.add(os.path.splitext(os.path.basename(row["relative_path"]))[0])
                continue
            publish_date = entry.get("publish_date")
            if not publish_date and entry.get("id") in fetched:
                entry = dict(entry)
                for k, v in fetched[entry["id"]].items():
                    if v is core_manifest.ABSENT:
                        entry.pop(k, None)
                    else:
                        entry[k] = v
                row["entry"] = entry
                publish_date = entry.get("publish_date")
                stats["dates_backfilled"] += 1
            if not publish_date:
                stats["skipped_no_date"] += 1
                logs.append(f"  ⚠️ 拿不到播出日期，跳过改名：{title}")
                continue

            base_name = f"{publish_date}_{sanitize_filename(title, 80)}"
            new_name = base_name
            n = 2
            while new_name in used_names:
                new_name = f"{base_name}_{n}"
                n += 1
            used_names.add(new_name)

            old_note = row.get("note_relative_path")
            for key, subdir in (("relative_path", "transcripts"), ("speech_relative_path", "speech"), ("speech_en_relative_path", "speech")):
                old_rel = row.get(key)
                if not old_rel:
                    continue
                old_path = os.path.join(out_dir, old_rel)
                if not os.path.exists(old_path):
                    continue
                new_rel = os.path.join(subdir, new_name + ("_EN.md" if key == "speech_en_relative_path" else ".md"))
                new_path = os.path.join(out_dir, new_rel)
                if new_path != old_path:
                    if os.path.exists(new_path):
                        continue  # 目标文件名已被占用，保守起见跳过这次改名
                    _rename_tracked(out_dir, old_rel, new_rel, done)
                    path_changes[old_rel] = new_rel
                    row[key] = new_rel
                    stats["renamed"] += 1
                date_lines.append((new_path, publish_date))
            # 单集笔记跟着文字记录改名（用户可能在笔记上做过批注，挪过去而不是重写）
            if old_note and row.get("relative_path"):
                new_note = os.path.join(os.path.dirname(old_note), episode_note_name(row["relative_path"]))
                old_path, new_path = os.path.join(out_dir, old_note), os.path.join(out_dir, new_note)
                if new_note != old_note and os.path.exists(old_path) and not os.path.exists(new_path):
                    _rename_tracked(out_dir, old_note, new_note, done)
                    path_changes[old_note] = new_note
                    row["note_relative_path"] = new_note
        # 节目总结里的主题索引是渲染好的链接，也得跟着改
        _relink_summary(m, path_changes)
        return stats, path_changes, date_lines

    try:
        stats, path_changes, date_lines = core_manifest.update(out_dir, rename, into=manifest)
    except BaseException:
        _undo_renames(out_dir, done)
        raise
    for line in logs:
        _report(log=line)
    renamed, dates_backfilled = stats["renamed"], stats["dates_backfilled"]
    skipped_no_date, already_dated = stats["skipped_no_date"], stats["already_dated"]

    # 以下只改文档正文，不碰处理记录，在事务外做
    # 顺带把「播出时间」补进文档正文——这个功能上线前生成的旧文件没有这行。
    for new_path, publish_date in date_lines:
        _edit_doc_locked(new_path, lambda text, d=publish_date: _ensure_publish_date_line(text, d))
    if path_changes:
        # 改名之后，transcripts 和 speech 两边文档彼此的相对链接也要跟着修正。
        _fix_cross_links(out_dir, list(manifest_entries.values()), path_changes,
                         ("relative_path", "speech_relative_path", "speech_en_relative_path", "note_relative_path"),
                         note_links=True)

    # 重命名会改变 README 里每条议题的链接，重新生成一份索引；大会/节目总结内容本身不变。
    full_rows = sorted(manifest_entries.values(), key=lambda r: r.get("rank", 0))
    if _write_episode_notes_and_save(out_dir, manifest, full_rows):
        full_rows = sorted(manifest_entries.values(), key=lambda r: r.get("rank", 0))
    logo_relative_path = (
        "../logo.svg" if os.path.exists(os.path.join(os.path.dirname(out_dir), "logo.svg")) else None
    )
    if _refresh_grouped_index(out_dir, manifest, lambda **kw: _report(**kw)) is None:
        index_content = render_index_md(
            _read_summit_title_from_readme(out_dir), manifest.get("source_url") or "",
            manifest.get("overall_summary"), full_rows, logo_relative_path,
            content_type=effective_content_type,
        )
        _write_summary(out_dir, index_content)

    if renamed or dates_backfilled:
        _report(log=f"已按播出日期重命名 {renamed} 个文件（补了 {dates_backfilled} 条缺失的播出日期）",
                stage="rename_done")
    return {
        "renamed": renamed, "dates_backfilled": dates_backfilled,
        "skipped_no_date": skipped_no_date, "already_dated": already_dated,
    }


_TRANSCRIPT_TS_LINE_RE = re.compile(r"^\*\*\[(\d+(?::\d+){1,2})\]\([^)]+\)\*\*\s*$")
_TRANSCRIPT_SPEAKER_HEADER_RE = re.compile(r"^### 🗣️ (.+)$")


_TRANSCRIPT_LANG_LINE_RE = re.compile(r"^- 转写语言：(\S+)", re.M)
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def correct_chinese_lang(lang: str, paragraphs: list[tuple[float, str]]) -> str:
    """字幕标的是外文、内容却是中文时改成 zh。硅谷101 有上传者把中文字幕标成 en-US 的，本地语音识别
    也会把夹着英文术语的中文报成 English；按外文节目整理时提示词要求「保持英文」，模型干脆拒绝整理。"""
    if is_zh_lang(lang) or (lang or "").split("-")[0].lower() in ("ja", "ko", "yue"):
        return lang   # 日文也有汉字，别当成中文
    sample = "".join(t for _, t in paragraphs[:200])
    if re.search(r"[\u3040-\u30ff]", sample):
        return lang
    return "zh" if local_asr.is_mostly_chinese(sample) else lang


def _transcript_lang_from_file(content: str, paragraphs: list[tuple[float, str]], lang_prefs: list[str]) -> str:
    """复用已有文字记录时它的原文语言：YouTube 文件头里写着字幕语言；Substack 的新文件写着
    「转写语言」；老文件两样都没有就看正文——不能直接退回界面偏好的 lang_prefs[0]，
    中文播客会被当成英文：先让模型"保持英语原文"整理中文，再把中文"翻译成中文"。"""
    m = _SUB_SOURCE_RE.search(content) or _TRANSCRIPT_LANG_LINE_RE.search(content)
    if m:
        return correct_chinese_lang(m.group(1), paragraphs)
    sample = "".join(t for _, t in paragraphs[:40])
    if sample and len(_CJK_CHAR_RE.findall(sample)) > len(sample) * 0.2:
        return "zh"
    return lang_prefs[0] if lang_prefs else "en"


def _parse_transcript_body(content: str) -> tuple[list[tuple[float, str]], Optional[list[str]], Optional[str]]:
    """从已经渲染好的 transcripts/xxx.md 文件内容里，把"## 文字记录"部分重新解析回
    (段落, 发言人列表, speaker_mode) ——这样"补生成演讲稿"这类只缺一部分产物的场景，
    可以直接复用已有文字记录，不用重新下载字幕、重新跑一遍发言人推测。
    """
    parts = content.split("## 文字记录", 1)
    if len(parts) < 2:
        return [], None, None
    lines = parts[1].splitlines()
    paragraphs: list[tuple[float, str]] = []
    speakers: list[Optional[str]] = []
    cur_speaker: Optional[str] = None
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        m = _TRANSCRIPT_SPEAKER_HEADER_RE.match(line)
        if m:
            cur_speaker = m.group(1).strip()
            i += 1
            continue
        m2 = _TRANSCRIPT_TS_LINE_RE.match(line)
        if m2:
            secs = 0
            for p in m2.group(1).split(":"):
                secs = secs * 60 + int(p)
            i += 1
            text = lines[i].strip() if i < n else ""
            paragraphs.append((float(secs), text))
            speakers.append(cur_speaker)
            i += 1
            continue
        i += 1
    if not paragraphs:
        # 文章类来源（RSS/公众号，或者 Substack 没有转写只有正文）渲染时不带
        # 时间戳标记行（见 render_transcript_md），这里按空行分段把正文原样读回来，
        # 而不是直接当成"旧格式文件解析不出段落"。Substack 的对话转写没有章节时间时
        # 也走这里：时间戳全是 0 不写时间戳行，但发言人标题还在，不能把 "### 🗣️ 某某"
        # 当成一段正文。
        cur_speaker = None
        plain: list[tuple[float, str]] = []
        plain_speakers: list[Optional[str]] = []
        for block in "\n".join(lines).split("\n\n"):
            block = block.strip()
            if not block:
                continue
            m = _TRANSCRIPT_SPEAKER_HEADER_RE.match(block.splitlines()[0])
            if m:
                cur_speaker = m.group(1).strip()
                rest = "\n".join(block.splitlines()[1:]).strip()
                if not rest:
                    continue
                block = rest
            plain.append((0.0, block.replace("\n", " ")))
            plain_speakers.append(cur_speaker)
        if not plain:
            return [], None, None
        if any(sp is not None for sp in plain_speakers):
            if all(sp is not None and sp == plain_speakers[0] for sp in plain_speakers):
                return plain, [plain_speakers[0]] * len(plain), "single"
            return plain, [sp or "未知发言人" for sp in plain_speakers], "multi"
        return plain, None, None
    if all(s is not None and s == speakers[0] for s in speakers):
        return paragraphs, [speakers[0]] * len(paragraphs), "single"
    if any(s is not None for s in speakers):
        return paragraphs, [s or "未知发言人" for s in speakers], "multi"
    return paragraphs, None, None


TEXT_SOURCE_TYPES = ("rss", "wechat", "article")


# 英文整理稿：speech/<文字记录的文件名>_EN.md（_write_speech_outputs）。按字节限长时给它留位置
SPEECH_EN_ENDING = "_EN"


def transcript_name_bytes(max_name_bytes: Optional[int]) -> Optional[int]:
    """文字记录文件名（含 .md）的字节上限：从 max_name_bytes 里留出英文整理稿多出来的「_EN」，
    这样 transcripts/、speech/、notes/ 里由它派生的名字都不超过 max_name_bytes。None 原样返回。"""
    return None if max_name_bytes is None else max_name_bytes - len(SPEECH_EN_ENDING)


def episode_base_name(content_type: str, entry: dict, title: str, rank: int, *,
                      max_name_bytes: Optional[int] = None) -> str:
    """新的一条的文字记录主名（不带扩展名、不带重名序号）。节目（series）有播出日期时是「日期_标题前 80 字」，
    别的是「编号_标题前 80 字」。max_name_bytes（云端传）：按 UTF-8 截短，保证接上 .md、_EN 以后整个不超过它；
    不传时跟以前一样。"""
    if content_type == "series" and entry.get("publish_date"):
        # 播客/访谈类节目（栏目持续更新，不是某一场大会）用播出时间做文件名前缀，
        # 方便直接从文件名看出期数时间；大会类议题仍按处理顺序编号。
        base = f"{entry['publish_date']}_{sanitize_filename(title, 80)}"
    else:
        base = f"{rank:03d}_{sanitize_filename(title, 80)}"
    if max_name_bytes is None:
        return base
    return fit_bytes(base, transcript_name_bytes(max_name_bytes) - len(".md"))


@dataclass
class _Job:
    """process_job 一次运行里，各处理步骤共用的设置和状态。"""
    summit_title: str
    content_type: str
    out_dir: str
    cache_dir: str
    llm_cache: str
    backend: str
    api_key: str
    model: str
    api_base: str
    max_transcript_chars: int
    lang_prefs: list
    do_speaker_label: bool
    do_speech_script: bool
    speech_lang_mode: str
    role_context: str
    length_instruction: str
    stop_flag: Optional[Callable[[], bool]]
    report: Callable[..., None]
    used_names: set
    finalize_row: Callable[..., None]
    rows: list
    summary_length: str = "medium"
    host_name: str = ""
    allow_asr: bool = False   # 转写批次才允许当场识别；普通处理遇到没有字幕的记成「等转写」（决定 12）
    # 新的一条定文件名时调：(条目 id, 条目, 想用的编号, 编号→不带扩展名的文件名) → (编号, 文字记录的相对路径)。
    # process_job 里是 core/manifest.reserve_row：编号、文件名在磁盘上先占住，跟别的写入方不撞
    reserve_name: Optional[Callable[..., tuple]] = None
    # 调用方给的语音识别配置（asr_backends.ASRConfig）和 YouTube 登录状态来源（CookieSource）。
    # None 就按设置走，跟以前一样
    asr_config: object = None
    cookies: Optional[CookieSource] = None
    # 新文件名的字节上限（云端传，见 process_job）；None 跟以前一样
    max_name_bytes: Optional[int] = None


def _mark_waiting(job: "_Job", row: dict, entry_do_summary: bool, note: str = "") -> dict:
    """没有字幕（或字幕不完整）、这次不识别：这一行记成「等转写」，带上这一条自己的设置，给转写批次用。"""
    row["error"] = core_manifest.WAIT_ERROR + (f"（{note}）" if note else "")
    row[core_manifest.WAIT_KEY] = core_manifest.wait_settings(
        do_summary=entry_do_summary, do_speech_script=job.do_speech_script,
        speech_lang_mode=job.speech_lang_mode, summary_length=job.summary_length,
        lang_prefs=job.lang_prefs, do_speaker_label=job.do_speaker_label)
    return row


def _summarize_entry(job: "_Job", entry: dict, title: str, paragraphs: list[tuple[float, str]],
                     plain_text: str) -> dict:
    """一条的小结。节目（series）用单集格式：篇幅跟时长走、分段带时间戳；大会还是原来的格式。
    开头的片头预告（cold_open）不喂给模型：正文里本来就会再讲一遍，带着它小结会把预告当主要观点。"""
    k = cold_open.detect(paragraphs)
    if k:
        paragraphs = paragraphs[k:]
        plain_text = "\n".join(t for _, t in paragraphs)
    if job.content_type == "series":
        prompt = build_series_episode_prompt(
            role_context=job.role_context, title=title, duration=entry.get("duration"),
            paragraphs=paragraphs, max_chars=job.max_transcript_chars, summary_length=job.summary_length)
        # 长节目的详细版要点 + 分段 + 引语，2000 的默认输出上限装不下
        raw = _cached_summarize(prompt, job.backend, api_key=job.api_key, model=job.model,
                                api_base=job.api_base, max_tokens=8000, timeout=600,
                                cache_dir=job.llm_cache, stop_flag=job.stop_flag)
        summary = parse_series_summary(raw)
        if _cjk_share(plain_text[:5000]) > 0.5:   # 中文节目：模型还是夹了英文的，再换一遍
            fixed = translate_english_stretches(
                summary.get("tldr", "") + "\n" + summary.get("body", ""), job.backend, job.api_key, job.model,
                job.api_base, cache_dir=job.llm_cache, stop_flag=job.stop_flag, by_lines=True)
            summary["tldr"], _, summary["body"] = fixed.partition("\n")
        return summary
    prompt = PER_TOPIC_PROMPT.format(
        role_context=job.role_context, title=title, duration=format_duration(entry.get("duration") or 0),
        length_instruction=job.length_instruction,
        transcript=_cap_transcript(plain_text, job.max_transcript_chars),
    )
    raw = _cached_summarize(prompt, job.backend, api_key=job.api_key, model=job.model, api_base=job.api_base,
                            cache_dir=job.llm_cache, stop_flag=job.stop_flag)
    return parse_topic_summary(raw)


def _entry_plan(entry: dict, existing: Optional[dict], out_dir: str, *, do_summary: bool,
                do_speech_script: bool, skip_existing: bool, speech_lang_mode: str = "bilingual") -> tuple[str, bool, bool, bool]:
    """这一条这次该怎么处理：skip（已完整生成过）/ backfill（文字记录在，只补小结或演讲稿）/
    retry（此前失败过，重新完整处理）/ new。开头的概览统计和逐条处理用同一个判断。
    返回 (kind, 这条要不要小结, 要重试小结, 要补演讲稿)。"""
    have_transcript = bool(
        existing and existing.get("ok") and existing.get("relative_path")
        and os.path.exists(os.path.join(out_dir, existing["relative_path"]))
    )
    have_speech = bool(
        existing and existing.get("speech_relative_path")
        and os.path.exists(os.path.join(out_dir, existing["speech_relative_path"]))
    )
    if speech_lang_mode == "separate":
        have_speech = bool(have_speech and existing.get("speech_lang_mode") == "separate"
                           and existing.get("speech_en_relative_path")
                           and os.path.exists(os.path.join(out_dir, existing["speech_en_relative_path"])))
    have_real_summary = bool(
        existing and existing.get("summary") and not _is_failed_summary(existing["summary"])
    )
    entry_do_summary = do_summary and entry.get("want_summary", True)
    needs_summary_retry = entry_do_summary and have_transcript and not have_real_summary
    # 文章类来源本来就是书面文字，从来不生成演讲稿——不能因为"没有演讲稿"就每次都去补
    needs_speech_backfill = (do_speech_script and have_transcript and not have_speech
                             and entry.get("source_type") not in TEXT_SOURCE_TYPES)
    if skip_existing and have_transcript and not needs_summary_retry and not needs_speech_backfill:
        kind = "skip"
    elif skip_existing and have_transcript and (needs_summary_retry or needs_speech_backfill):
        kind = "backfill"
    elif existing and not existing.get("ok"):
        kind = "retry"
    else:
        kind = "new"
    return kind, entry_do_summary, needs_summary_retry, needs_speech_backfill


_INLINE_HIGHLIGHT_RE = core_notes.MARK_TEXT_RE   # 划线的写法只在 core/annotations.py 定义


def _write_keeping_highlights(path: str, content: str, note_path: str = "") -> None:
    """整篇重渲染整理稿 / 文字记录时，把旧文件里阅读页标的 ==高亮== 标回新内容，
    末尾「我的高亮」一节也原样接回去。措辞变了的高亮标到最像的那句上，并把笔记里
    「我的高亮」记的原文换成新的（和 redo_speech 一样），实在找不到的就只留在笔记里。
    没有旧文件、旧文件里没高亮时就是普通写入。写入走原子替换，同步工具同时碰文件也不会留半截。"""
    old = ""
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                old = f.read()
        except OSError:
            old = ""
    if old:
        highlights = _INLINE_HIGHLIGHT_RE.findall(old)
        moved: dict = {}
        if highlights:
            from . import redo_speech  # 它在模块顶部 import 本模块，这里只能用时再引
            content, moved, _missed = redo_speech.reapply_highlights(content, highlights, old)
            if moved and note_path:
                redo_speech._update_note_highlights(note_path, moved)
        content = core_vault.keep_highlights_section(old, content)
        # 划线上挂的批注、读后感跟着接回去；上面没标上的划线进文末「以前的划线」
        content = core_notes.carry_over(old, content, renamed=moved)[0]
        # 文件里原来写着的发表日期、收录时间不丢（大会议题处理记录里没日期、文件名是编号时只有文件里有）
        content = doctime.keep_time_lines(old, content)
    atomic.write_text(path, content)


def _closest_mark_span(body: str, text: str):
    """措辞变了的旧划线：在新内容里找最像的那句（redo_speech 同一套比对）。"""
    from . import redo_speech  # 它在模块顶部 import 本模块，这里只能用时再引
    return redo_speech._closest_span(body, text)


def _sync_speech_summaries(out_dir: str, row: dict, summary: Optional[dict], url: str) -> None:
    for key in ("speech_relative_path", "speech_en_relative_path"):
        rel = row.get(key)
        if rel and os.path.exists(os.path.join(out_dir, rel)):
            path = os.path.join(out_dir, rel)
            with open(path, encoding="utf-8", errors="replace") as f:
                content = f.read()
            atomic.write_text(path, _replace_summary_section(content, summary, url))


def _write_speech_outputs(out_dir, speech_rel, speech_text, speech_mode_used, entry,
                          summit_title, speaker_mode, speakers, summary, transcript_rel,
                          content_type, lang, note_path, row):
    outputs = [(speech_rel, speech_text, speech_mode_used)]
    if speech_mode_used == "separate":
        en_rel = os.path.splitext(speech_rel)[0] + "_EN.md"
        outputs = [(speech_rel, speech_text["zh"], "zh"),
                   (en_rel, speech_text["en"], "en")]
    for rel, body, mode in outputs:
        md = render_speech_md(
            entry, summit_title, body, speaker_mode, speakers,
            summary=summary, transcript_relative_path=transcript_rel,
            speech_lang_mode=mode, content_type=content_type, sub_lang=lang)
        _write_keeping_highlights(os.path.join(out_dir, rel), md, note_path)
    row["speech_relative_path"] = speech_rel
    if speech_mode_used == "separate":
        row["speech_en_relative_path"] = en_rel
    row["speech_lang_mode"] = speech_mode_used


def _backfill_entry(job: "_Job", i: int, total: int, entry: dict, existing: dict, stable_rank: int,
                    needs_summary_retry: bool, needs_speech_backfill: bool) -> None:
    """文字记录已经有了，这次只补缺的那一步（小结失败重试 / 补生成演讲稿）：复用已有
    文字记录，不重新下载字幕。成功就把这一条重新记进 manifest；失败不影响已有内容。"""
    out_dir, summit_title, content_type = job.out_dir, job.summit_title, job.content_type
    backend, api_key, model, api_base = job.backend, job.api_key, job.model, job.api_base
    cache_dir, _llm_cache, stop_flag, report = job.cache_dir, job.llm_cache, job.stop_flag, job.report
    lang_prefs, max_transcript_chars = job.lang_prefs, job.max_transcript_chars
    do_speaker_label, do_speech_script, speech_lang_mode = job.do_speaker_label, job.do_speech_script, job.speech_lang_mode
    role_context, length_instruction = job.role_context, job.length_instruction
    title, vid = entry["title"], entry["id"]
    finalize_row, rows = job.finalize_row, job.rows
    note_path = os.path.join(out_dir, existing["note_relative_path"]) if existing.get("note_relative_path") else ""
    # 文字记录已经有了，这次只是想补一部分产物（小结失败重试 / 补生成演讲稿）：
    # 复用已有内容，不重新下载字幕，只做真正缺的那一步。
    parts = [p for p, need in (("重试小结", needs_summary_retry), ("补生成演讲稿", needs_speech_backfill)) if need]
    report(log=f"[{i}/{total}] 只{'+'.join(parts)}（复用已有文字记录，跳过重新下载字幕）：{title}",
           stage="speech" if needs_speech_backfill else "summary", current=i, total=total)
    transcript_rel = existing["relative_path"]
    row = dict(existing, entry=entry)
    try:
        with open(os.path.join(out_dir, transcript_rel), encoding="utf-8") as f:
            transcript_content = f.read()
        paragraphs, speakers, speaker_mode = _parse_transcript_body(transcript_content)
        lang = _transcript_lang_from_file(transcript_content, paragraphs, lang_prefs)
        if "上传者提供的字幕" in transcript_content:
            entry["sub_kind"] = "manual"
        elif "下载音频后" in transcript_content and "语音识别" in transcript_content:
            entry["sub_kind"] = "asr"
            _asr_source_from_note(entry, transcript_content)
        if not paragraphs:
            raise SummarizeError("无法从已有文字记录解析出段落（可能是旧格式文件），跳过此议题")
        if (do_speaker_label and needs_speech_backfill and not speaker_mode
                and session_types.is_multi_speaker(entry)):
            # 补整理稿时原稿还没标发言人（当初没勾，或者后来才把节目设成对谈）：先补上，
            # 整理稿才能按发言人分段；原稿也会带着发言人重写
            report(log=f"  正在推测发言人：{title}", stage="speakers", current=i, total=total)
            asr = local_asr.cached(vid, cache_dir) or {}
            try:
                labels = infer_speakers(
                    paragraphs, title, entry.get("description") or asr.get("description") or "",
                    backend, api_key, model, api_base, cache_dir=_llm_cache, stop_flag=stop_flag,
                    show_title=summit_title, host_name=job.host_name,
                )
                if labels:
                    speaker_mode = "multi"
                    speakers = [labels.get(idx, "未知发言人") for idx in range(1, len(paragraphs) + 1)]
            except SummarizeError as e:
                report(log=f"  ⚠️ 发言人推测失败（{e}），整理稿不分发言人")
        if speaker_mode == "multi" and job.host_name:
            # 原稿里主持人的名字可能是语音识别听错的同音字，按节目设置的姓名改过来（原稿也跟着重写）
            try:
                speakers = apply_host_name(speakers, paragraphs, job.host_name, summit_title, backend,
                                           api_key, model, api_base, cache_dir=_llm_cache, stop_flag=stop_flag)
            except SummarizeError as e:
                report(log=f"  ⚠️ 没能认出哪个发言人是主持人（{e}），沿用原来的写法")
        plain_text = "\n".join(t for _, t in paragraphs)
        # 只有小结受 max_transcript_chars 限制；整理稿是分块全量生成的，不算截断
        row["truncated"] = bool(
            max_transcript_chars and len(plain_text) > max_transcript_chars and needs_summary_retry
        )
        if row["truncated"]:
            report(log=f"  ⚠️ 文字记录较长（{len(plain_text)} 字），只读取前 {max_transcript_chars} 字生成小结/演讲稿：{title}")

        summary = existing.get("summary")
        if needs_summary_retry and plain_text.strip():
            try:
                summary = _summarize_entry(job, entry, title, paragraphs, plain_text)
                row["summary"] = summary
            except Stopped:
                raise
            except SummarizeError as e:
                report(log=f"  ⚠️ 小结重试仍然失败（{e}）")

        speech_rel = existing.get("speech_relative_path")
        # 已有演讲稿而本次只重试小结时，不应重新调用 LLM 生成整篇演讲稿；
        # 后面的分支会只替换演讲稿里的“小结”段落。
        make_speech = do_speech_script and plain_text.strip() and needs_speech_backfill
        if make_speech:
            speech_text, speech_mode_used = generate_speech_script(
                entry, paragraphs, speakers, speaker_mode, lang, speech_lang_mode,
                backend, api_key, model, api_base, max_transcript_chars,
                cache_dir=_llm_cache, stop_flag=stop_flag,
            )
            _warn_speech_translation(report, title, speech_text, speech_lang_mode, speech_mode_used)
            speech_rel = os.path.join("speech", os.path.basename(transcript_rel))
            _write_speech_outputs(
                out_dir, speech_rel, speech_text, speech_mode_used, entry, summit_title,
                speaker_mode, speakers, summary, transcript_rel, content_type, lang, note_path, row)
        elif needs_summary_retry and speech_rel:
            # 演讲稿本来就有、这次没打算重新生成，但小结更新了：同步更新演讲稿里的小结部分
            _sync_speech_summaries(out_dir, row, summary, entry.get("url", ""))

        # 小结出现在演讲稿里就不用在文字记录里重复；没有演讲稿时小结留在文字记录里兜底
        new_transcript_content = render_transcript_md(
            entry, summit_title, paragraphs, summary, lang,
            speakers=speakers, speaker_mode=speaker_mode,
            include_summary=not bool(speech_rel), speech_relative_path=speech_rel,
            content_type=content_type,
        )
        _write_keeping_highlights(os.path.join(out_dir, transcript_rel), new_transcript_content, note_path)
        finalize_row(vid, stable_rank, entry, row)
        report(log=f"  ✅ 完成：{title}")
    except Stopped:
        raise
    except Exception as e:  # noqa: BLE001
        # 补生成失败不影响已经有的文字记录/小结，这一条照旧算"已有内容"
        report(log=f"  ⚠️ 处理失败（{e}），已有内容不受影响")
        rows.append(row)


def _process_entry(job: "_Job", i: int, total: int, entry: dict, existing: Optional[dict],
                   stable_rank: int, entry_do_summary: bool) -> dict:
    """完整处理一条：拿文字（字幕 / Substack 转写 / 文章正文）→ 小结 → 发言人 → 演讲稿 →
    写文件。返回要记进 manifest 的这一行；出错记在 row["error"] 里，停止信号往外抛。"""
    out_dir, summit_title, content_type = job.out_dir, job.summit_title, job.content_type
    backend, api_key, model, api_base = job.backend, job.api_key, job.model, job.api_base
    cache_dir, _llm_cache, stop_flag, report = job.cache_dir, job.llm_cache, job.stop_flag, job.report
    lang_prefs, max_transcript_chars = job.lang_prefs, job.max_transcript_chars
    do_speaker_label, do_speech_script, speech_lang_mode = job.do_speaker_label, job.do_speech_script, job.speech_lang_mode
    role_context, length_instruction = job.role_context, job.length_instruction
    title, vid = entry["title"], entry["id"]
    used_names = job.used_names
    is_substack_entry = entry.get("source_type") == "substack"
    is_text_source_entry = entry.get("source_type") in TEXT_SOURCE_TYPES
    _retry_note = ""
    if existing and not existing.get("ok"):
        _retry_note = f"（此前失败过：{existing.get('error') or '未知原因'}，现在重试）"
    _fetch_stage_log = "抓取文字稿" if (is_substack_entry or is_text_source_entry) else "下载字幕"
    report(log=f"[{i}/{total}] {_fetch_stage_log}：{title}{_retry_note}", stage="subtitle", current=i, total=total)
    # 强制重跑同一视频时先继承旧记录；成功后在原路径原位覆写，而不是另起 _2 文件。
    row = dict(existing) if existing else {}
    note_path = os.path.join(out_dir, row["note_relative_path"]) if row.get("note_relative_path") else ""
    row.update(entry=entry, ok=False, error=None)
    row.pop("no_content", None)   # 这次重新处理：上次记的「没有内容」不算数，下面再判
    row.pop(core_manifest.WAIT_KEY, None)   # 上次记的「等转写」同理
    row.setdefault("relative_path", None)
    row.setdefault("speech_relative_path", None)
    row.setdefault("summary", None)
    try:
        description = ""
        source_speakers, source_speaker_mode = None, None
        if is_substack_entry:
            sub = fetch_substack_transcript(entry, cache_dir)
            if not sub:
                row["error"] = "未能在该节目页面里找到完整对话文字稿（可能该节目没有公开转写）"
                report(log=f"  ⚠️ 无转写内容，跳过：{title}")
                return row
            lang = sub["lang"]
            paragraphs = sub["paragraphs"]
            source_speakers, source_speaker_mode = sub["speakers"], sub["speaker_mode"]
            if sub.get("youtube_id"):
                entry["youtube_url"] = f"https://www.youtube.com/watch?v={sub['youtube_id']}"
        elif is_text_source_entry:
            try:
                sub = sources.fetch_source_text(entry, cache_dir)
            except (sources.FetchBlocked, sources.PageGone) as e:
                # 这一条取不到：记下原因接着做下一条，不让整批停在这里
                row["error"] = str(e)
                report(log=f"  ⚠️ {e}，跳过：{title}")
                return row
            if not sub:
                row["error"] = "未能获取到正文内容（可能是付费墙、需要登录，或者只有节目简介没有文字稿）"
                report(log=f"  ⚠️ 无正文内容，跳过：{title}")
                return row
            lang = sub["lang"]
            paragraphs = sub["paragraphs"]
            source_speakers, source_speaker_mode = sub["speakers"], sub["speaker_mode"]
        else:
            sub_status: dict = {}
            # 之前已经做过语音识别的直接用，不再去问 YouTube
            sub = (local_asr.cached(entry["id"], cache_dir)
                   or download_subtitle(entry["id"], cache_dir, lang_prefs, status=sub_status,
                                        **_given(cookies=job.cookies)))
            if not sub and sub_status.get("reason") == "no_subtitles":
                if not job.allow_asr:
                    # 不当场识别：记成等转写，接着做下一条（短视频也一样；刚上传、字幕还没生成的是 captions_pending，不走这里）
                    report(log=f"  ⏳ 没有字幕，记成等转写：{title}")
                    return _mark_waiting(job, row, entry_do_summary)
                sub, asr_problem = transcribe_without_captions(entry, cache_dir, report=report, stop_flag=stop_flag,
                                                               **_given(asr_config=job.asr_config, cookies=job.cookies))
                if not sub:
                    sub_status["asr_problem"] = asr_problem
                    if asr_problem != local_asr.NO_SPEECH:
                        # 识别没成（服务没开、下载音频失败……）：还在等转写，下次转写批次再试
                        report(log=f"  ⚠️ 语音识别没成功（{asr_problem}），还在等转写：{title}")
                        return _mark_waiting(job, row, entry_do_summary, f"上次识别没成功：{asr_problem}")
            if not sub:
                row["error"] = subtitle_error_message(sub_status.get("reason", ""), sub_status.get("upload_date", ""))
                if sub_status.get("asr_problem"):
                    row["error"] += f"；语音识别也没成功：{sub_status['asr_problem']}"
                if sub_status.get("asr_problem") == local_asr.NO_SPEECH and _is_short_duration(entry.get("duration")):
                    # 短视频没有字幕、也没有人声（十几秒的宣传片）：再试多少遍都一样，记下来，检查新单集时不再列出（tracking.find_new）
                    row["no_content"] = True
                    row["error"] = "这个短视频没有字幕，也没有识别出人声；不会再列出来"
                report(log=f"  ⚠️ 没拿到字幕，跳过：{title}（{row['error']}）")
                return row
            lang, vtt_path, description = sub["lang"], sub["path"], sub["description"]
            entry["sub_kind"] = sub.get("kind") or "auto"
            _carry_asr_source(entry, sub)
            title = entry["title"] = original_title(entry.get("title") or "", sub.get("title") or sub_status.get("title") or "")
            stamp_video_publish(entry, sub)
            paragraphs = vtt_to_paragraphs(vtt_path)
            gap = subtitle_coverage_problem(paragraphs, entry.get("duration"))
            if gap and sub.get("kind") != "asr":
                # YouTube 的字幕不完整：换语音识别整段重听一遍（只在转写批次里；普通处理记成等转写）
                report(log=f"  ⚠️ {gap}，字幕不完整：{title}")
                if not job.allow_asr:
                    report(log=f"  ⏳ 字幕不完整，记成等转写：{title}")
                    return _mark_waiting(job, row, entry_do_summary, f"字幕不完整：{gap}")
                asr, asr_problem = transcribe_without_captions(entry, cache_dir, report=report, stop_flag=stop_flag,
                                                             why="YouTube 字幕不完整",
                                                             **_given(asr_config=job.asr_config, cookies=job.cookies))
                if not asr and asr_problem and asr_problem != local_asr.NO_SPEECH:
                    report(log=f"  ⚠️ 语音识别没成功（{asr_problem}），还在等转写：{title}")
                    return _mark_waiting(job, row, entry_do_summary, f"字幕不完整：{gap}；上次识别没成功：{asr_problem}")
                if asr:
                    asr_paragraphs = vtt_to_paragraphs(asr["path"])
                    if not subtitle_coverage_problem(asr_paragraphs, entry.get("duration")):
                        sub, paragraphs, gap = asr, asr_paragraphs, ""
                        lang, description = sub["lang"], sub.get("description") or description
                        entry["sub_kind"] = "asr"
                        _carry_asr_source(entry, sub)
                    else:
                        gap += "；语音识别也不完整"
                elif asr_problem:
                    gap += f"；语音识别也没成功：{asr_problem}"
            if gap:
                row["error"] = f"字幕不完整（{gap}），没有生成小结，下次检查会重试"
                report(log=f"  ⚠️ {row['error']}：{title}")
                return row
            lang = correct_chinese_lang(lang, paragraphs)
        plain_text = "\n".join(t for _, t in paragraphs)
        # 只有小结受 max_transcript_chars 限制；整理稿是分块全量生成的，不算截断
        row["truncated"] = bool(
            max_transcript_chars and len(plain_text) > max_transcript_chars and entry_do_summary
        )
        if row["truncated"]:
            report(log=f"  ⚠️ 文字记录较长（{len(plain_text)} 字），只读取前 {max_transcript_chars} 字生成小结/演讲稿：{title}")

        summary = existing.get("summary") if existing else None
        if entry_do_summary and plain_text.strip():
            report(log=f"  正在生成议题小结：{title}", stage="summary", current=i, total=total)
            try:
                summary = _summarize_entry(job, entry, title, paragraphs, plain_text)
            except Stopped:
                raise
            except SummarizeError as e:
                report(log=f"  ⚠️ 摘要失败（{e}），已保留文字记录")
                summary = {"tldr": "", "body": f"_（摘要生成失败：{e}）_"}

        speakers, speaker_mode = None, None
        single_speaker = (None if is_text_source_entry or session_types.classify(entry) != "talk"
                          else guess_single_speaker(title))
        if source_speakers:
            # 播客站点自己的转写已经标好了真实发言人，比标题解析/AI 推测都更准确，直接采用。
            speakers, speaker_mode = source_speakers, source_speaker_mode
        elif single_speaker:
            speaker_mode = "single"
            speakers = [single_speaker] * len(paragraphs)
        elif (do_speaker_label and paragraphs and not is_text_source_entry
              and session_types.is_multi_speaker(entry)):
            # Only identified dialogue formats qualify; an unnamed solo talk is not a dialogue.
            report(log=f"  正在推测发言人：{title}", stage="speakers", current=i, total=total)
            try:
                labels = infer_speakers(
                    paragraphs, title, description, backend, api_key, model, api_base,
                    cache_dir=_llm_cache, stop_flag=stop_flag, show_title=summit_title,
                    host_name=job.host_name,
                )
                if labels:
                    speaker_mode = "multi"
                    speakers = [labels.get(idx, "未知发言人") for idx in range(1, len(paragraphs) + 1)]
            except Stopped:
                raise
            except SummarizeError as e:
                report(log=f"  ⚠️ 发言人推测失败（{e}），文字记录不受影响")

        speech_text, speech_mode_used, speech_ok = None, speech_lang_mode, False
        # 演讲稿这道工序是把"口语转写"整理成书面表达——文章来源本来就是书面
        # 文字，不需要这道加工，直接展示原文正文即可。
        if do_speech_script and plain_text.strip() and not is_text_source_entry:
            report(log=f"  正在整理{'文稿' if job.content_type == 'series' else '演讲稿'}：{title}", stage="speech", current=i, total=total)
            try:
                speech_text, speech_mode_used = generate_speech_script(
                    entry, paragraphs, speakers, speaker_mode, lang, speech_lang_mode,
                    backend, api_key, model, api_base, max_transcript_chars,
                    cache_dir=_llm_cache, stop_flag=stop_flag,
                )
                speech_ok = True
            except Stopped:
                raise
            except SummarizeError as e:
                report(log=f"  ⚠️ 演讲稿整理失败（{e}），文字记录不受影响")
            if speech_ok:
                _warn_speech_translation(report, title, speech_text, speech_lang_mode, speech_mode_used)
        elif (do_speech_script and plain_text.strip() and is_text_source_entry
              and speech_lang_mode == "bilingual" and not is_zh_lang(lang)):
            # 外文文章不用整理，只逐段配上中文翻译，放进 speech/ 做对照阅读
            report(log=f"  正在翻译正文：{title}", stage="speech", current=i, total=total)
            try:
                speech_text = bilingual_article_text(
                    paragraphs, lang, backend, api_key, model, api_base,
                    cache_dir=_llm_cache, stop_flag=stop_flag)
                speech_ok = bool(speech_text)
            except Stopped:
                raise
            except SummarizeError as e:
                report(log=f"  ⚠️ 正文翻译失败（{e}），原文不受影响")
            if speech_ok:
                _warn_speech_translation(report, title, speech_text, "bilingual", "bilingual")

        # 文件名在模型调用都做完、要写文件前才定：新的一条在磁盘上先占住编号和文件名（job.reserve_name），
        # 占位行只在这里到 finalize_row 之间存在
        if existing and existing.get("relative_path"):
            transcript_rel = existing["relative_path"]
            fname = os.path.splitext(os.path.basename(transcript_rel))[0]
            used_names.add(fname)
        else:
            def name_for(rank: int) -> str:
                return episode_base_name(content_type, entry, title, rank, max_name_bytes=job.max_name_bytes)
            if job.reserve_name is not None:
                stable_rank, transcript_rel = job.reserve_name(vid, entry, stable_rank, name_for)
            else:
                base_name = fname = name_for(stable_rank)
                stem_limit = transcript_name_bytes(job.max_name_bytes)
                stem_limit = None if stem_limit is None else stem_limit - len(".md")
                n = 2
                while fname in used_names:
                    fname = numbered_name(base_name, n, stem_limit)
                    n += 1
                used_names.add(fname)
                transcript_rel = os.path.join("transcripts", fname + ".md")
        speech_rel = (
            existing.get("speech_relative_path")
            if existing and existing.get("speech_relative_path")
            else os.path.join("speech", os.path.basename(transcript_rel))
        )

        # speech 目录是主目录：生成成功时，议题小结放进演讲稿文档，
        # 原始文字记录只保留正文，避免内容重复；speech 生成失败/未开启时，
        # 小结留在文字记录里，不丢失内容。
        has_speech_after = bool(
            speech_ok
            or (existing and existing.get("speech_relative_path")
                and os.path.exists(os.path.join(out_dir, existing["speech_relative_path"])))
        )
        md_path = os.path.join(out_dir, transcript_rel)
        md_content = render_transcript_md(
            entry, summit_title, paragraphs, summary, lang, speakers=speakers, speaker_mode=speaker_mode,
            include_summary=not has_speech_after,
            speech_relative_path=speech_rel if has_speech_after else None,
            content_type=content_type,
        )
        _write_keeping_highlights(md_path, md_content, note_path)

        row.update(ok=True, relative_path=transcript_rel, summary=summary)

        if speech_ok:
            _write_speech_outputs(
                out_dir, speech_rel, speech_text, speech_mode_used, entry, summit_title,
                speaker_mode, speakers, summary, transcript_rel, content_type, lang, note_path, row)
        elif existing and existing.get("speech_relative_path"):
            # 本次没有要求重做演讲稿时，保留旧演讲稿及其 manifest 路径。
            row["speech_relative_path"] = existing["speech_relative_path"]
            if entry_do_summary and summary:
                _sync_speech_summaries(out_dir, row, summary, entry.get("url", ""))

        report(log=f"  ✅ 完成：{title}")
    except Stopped:
        raise
    except Exception as e:  # noqa: BLE001
        row["error"] = str(e)
        report(log=f"  ❌ 处理出错：{title} — {e}")
        traceback.print_exc()
    return row


SERIES_SUMMARY_LIST_LIMIT = 300      # 节目总结最多看最近这么多期的标题+一句话
SERIES_NEW_ITEM_BODY_CHARS = 1500     # 增量更新时，每期新内容带多少要点正文
SERIES_NEW_ITEMS_WITH_BODY = 30       # 一次新增很多期时，只有最新这么多期带正文，其余只带一句话
# 整篇重新生成时最近这么多期也带要点正文：只给标题和一句话的话，期数再多、篇幅放得再宽，
# 模型也只能就着一句话泛泛地写，主线里写不出具体进展和观点
SERIES_FULL_ITEMS_WITH_BODY = 40


# 节目总结的篇幅随节目规模放宽：期数多、跨度长的节目主线多、每条能展开的也多，
# 按小节目的篇幅写会把几年的内容压成几句话。(期数上限, 跨度天数上限) 两个都不超才算这一档。
SERIES_SCALES = [
    (15, 365, {"overview_paras": "2-4", "mainlines": "3-8", "mainline_sentences": "3-6", "span_note": ""}),
    (50, 730, {"overview_paras": "3-5", "mainlines": "5-10", "mainline_sentences": "4-8",
               "span_note": "节目跨度较长时，说明前后关注重心的变化。"}),
    (None, None, {"overview_paras": "4-6", "mainlines": "8-14", "mainline_sentences": "5-10",
                  "span_note": "这个节目期数多、延续时间长：按时间说明关注重心怎么演变（大致分几个阶段，"
                               "各阶段的代表期数）。"}),
]


def series_scale(rows: list[dict]) -> dict:
    """按处理成功的期数和播出日期跨度，选节目总结的篇幅档位；顺带给出"跨度 X"的文字。"""
    ok = [r for r in rows if r.get("ok")]
    dates = sorted(d for d in (row_publish_date(r) for r in ok) if d)
    span_days = 0
    if len(dates) >= 2:
        span_days = (datetime.strptime(dates[-1], "%Y%m%d") - datetime.strptime(dates[0], "%Y%m%d")).days
    for max_count, max_span, scale in SERIES_SCALES:
        if max_count is None or (len(ok) <= max_count and span_days <= max_span):
            break
    if span_days >= 365:
        span_text = f"，跨度约 {span_days / 365:.1f} 年"
    elif span_days >= 60:
        span_text = f"，跨度约 {round(span_days / 30)} 个月"
    else:
        span_text = ""
    return dict(scale, span_text=span_text, total=len(ok))


def _is_new_series_summary(text: Optional[str]) -> bool:
    """新版节目总结（内容总结 + 长期主线）才能增量更新；老版的长文要整篇重写一次。"""
    return bool(text) and "### 长期主线" in text


def row_publish_date(row: dict) -> str:
    """一期的播出日期 YYYYMMDD：条目里记的，或者文件名开头的日期前缀；都没有返回空串。"""
    d = str((row.get("entry") or {}).get("publish_date") or "")
    if re.fullmatch(r"\d{8}", d):
        return d
    m = re.match(r"(\d{8})_", os.path.basename(str(row.get("relative_path") or "")))
    return m.group(1) if m else ""


def fmt_publish_date(d: str) -> str:
    return f"{d[:4]}-{d[4:6]}-{d[6:]}" if re.fullmatch(r"\d{8}", d or "") else ""


def rows_newest_first(rows: list[dict]) -> list[dict]:
    """按播出日期从新到旧；拿不到日期的排在最后（sorted 是稳定的，保持原来的先后）。"""
    return sorted(rows, key=row_publish_date, reverse=True)


TOPIC_PLAN_NOTE = """
这个节目在输出计划里定好了主题。「长期主线」就按下面这些主题来写：主线名逐字照抄、顺序不变、一条不少，
「主题索引」也按这些主题分组。下面列出的期数归在所列主题下；没列到的期数归进最贴近的主题，
实在都不贴近才新增一条主线。主线条数以这里为准，不受上面条数的限制。

{groups}
"""


def topic_plan_note(manifest: dict, full_rows: list[dict]) -> str:
    """输出计划定好的主题，写进节目总结提示词；没有计划返回空串。只列已经处理好的期数。"""
    plan = manifest.get("topic_plan") or []
    by_id = {r["entry"].get("id"): r["entry"]["title"] for r in full_rows if r.get("ok")}
    blocks = []
    for g in plan:
        title = str(g.get("title") or "").strip()
        if not title:
            continue
        titles = [by_id[i] for i in g.get("ids") or [] if i in by_id]
        blocks.append("\n".join([f"主题：{title}"] + [f"- {t}" for t in titles]))
    return TOPIC_PLAN_NOTE.format(groups="\n\n".join(blocks)) if blocks else ""


def _plan_key(name: str) -> str:
    return re.sub(r"\s+", "", name or "")


def _reorder_blocks(body: str, head_re: re.Pattern, titles: list[str]) -> str:
    """body 按 head_re 匹配到的标题行切成块，按 titles 的顺序重排（不在计划里的排在后面，保持原来先后）。"""
    starts = [m.start() for m in head_re.finditer(body)]
    if not starts:
        return body
    lead, blocks = body[:starts[0]], [body[a:b] for a, b in zip(starts, starts[1:] + [len(body)])]
    rank = {_plan_key(t): i for i, t in enumerate(titles)}

    def order(item):
        i, block = item
        name = head_re.match(block).group(1)
        return (rank.get(_plan_key(name), len(titles)), i)
    # 组和组之间一律空一行：原来排在最后、后面没空行的那组挪到前面时，下一组的 **主题** 行会被当成
    # 上一条列表项的续行；区段末尾原有的空白原样留下
    blocks = [b.rstrip("\n") for _, b in sorted(enumerate(blocks), key=order)]
    return lead + "\n\n".join(blocks) + body[len(body.rstrip("\n")):]


def order_by_topic_plan(text: str, topic_groups: dict, titles: list[str]) -> tuple[str, dict]:
    """模型写节目总结时常按「最近活跃程度」重排主线、把主题名里的空格吃掉（「Andy Galpin健身系列」）。
    计划里定好的主题按计划的写法和顺序放回去：长期主线的 #### 小节、主题索引的 **主题** 分组、topic_groups。"""
    canon = {_plan_key(t): t for t in titles}

    def fix(m):
        return m.group(1) + canon.get(_plan_key(m.group(2)), m.group(2)) + m.group(3)
    text = re.sub(r"(?m)^(#### )(.+?)(\s*)$", fix, text)
    text = re.sub(r"(?m)^(\*\*)(.+?)(\*\*\s*)$", fix, text)
    for heading, head_re in (("### 长期主线", re.compile(r"(?m)^#### (.+?)\s*$")),
                             ("### 主题索引", re.compile(r"(?m)^\*\*(.+?)\*\*\s*$"))):
        m = re.search(rf"(?m)^{re.escape(heading)}\s*$", text)
        if not m:
            continue
        end = re.search(r"(?m)^#{1,3} ", text[m.end():])
        stop = m.end() + end.start() if end else len(text)
        text = text[:m.end()] + _reorder_blocks(text[m.end():stop], head_re, titles) + text[stop:]
    renamed = {canon.get(_plan_key(k), k): v for k, v in topic_groups.items()}
    rank = {t: i for i, t in enumerate(titles)}
    ordered = dict(sorted(renamed.items(), key=lambda kv: rank.get(kv[0], len(titles))))
    return text, ordered


def _series_overall_prompt(summit_title: str, manifest: dict, full_rows: list[dict],
                           new_rows: list[dict], previous: Optional[str]) -> str:
    ok_rows = rows_newest_first([r for r in full_rows if r["ok"]])[:SERIES_SUMMARY_LIST_LIMIT]
    # 原来主题索引里已经有的期数即使超出最近 300 期也留在清单里，不然会从索引里慢慢掉出去
    indexed = {i for ids in (manifest.get("topic_groups") or {}).values() for i in ids}
    shown = {r["entry"].get("id") for r in ok_rows}
    ok_rows += [r for r in full_rows if r["ok"] and r["entry"].get("id") in indexed - shown]
    topic_list = "\n".join(
        f"- {r['entry']['title']}" + (f"：{r['summary']['tldr']}" if (r.get("summary") or {}).get("tldr") else "")
        for r in ok_rows)
    if previous and _is_new_series_summary(previous) and new_rows:
        # 原总结里的主题索引是渲染成链接的版本，交给模型时换回"主题：/- 标题"的原始格式
        before, _ = _split_topic_index_section(previous)
        by_id = {r["entry"].get("id"): r["entry"].get("title") or r["entry"].get("id") for r in full_rows}
        index_lines = ["### 主题索引", ""]
        for name, ids in (manifest.get("topic_groups") or {}).items():
            index_lines.append(f"主题：{name}")
            index_lines += [f"- {by_id[i]}" for i in ids if i in by_id]
            index_lines.append("")
        new_items = "\n\n".join(
            f"【{r['entry']['title']}】（{fmt_publish_date(row_publish_date(r)) or '日期不详'}）\n"
            f"{(r.get('summary') or {}).get('tldr', '')}"
            + (f"\n{((r.get('summary') or {}).get('body') or '')[:SERIES_NEW_ITEM_BODY_CHARS]}"
               if i < SERIES_NEW_ITEMS_WITH_BODY else "")
            for i, r in enumerate(rows_newest_first(new_rows)))
        return SERIES_UPDATE_PROMPT.format(
            summit_title=summit_title, count=len(new_rows),
            previous=before + "\n\n" + "\n".join(index_lines), new_items=new_items, topic_list=topic_list,
            **series_scale(full_rows)) + topic_plan_note(manifest, full_rows)
    detailed = [r for r in rows_newest_first([r for r in full_rows if r["ok"]])
                if ((r.get("summary") or {}).get("body") or "").strip()][:SERIES_FULL_ITEMS_WITH_BODY]
    details = ""
    if detailed:
        details = "\n最近各期的要点（节选，写长期主线时用来写具体的进展和观点）：\n\n" + "\n\n".join(
            f"【{r['entry']['title']}】（{fmt_publish_date(row_publish_date(r)) or '日期不详'}）\n"
            f"{((r.get('summary') or {}).get('body') or '')[:SERIES_NEW_ITEM_BODY_CHARS]}"
            for r in detailed) + "\n"
    return SERIES_PROMPT.format(summit_title=summit_title, count=sum(1 for r in full_rows if r["ok"]),
                                topic_list=topic_list, details=details,
                                **series_scale(full_rows)) + topic_plan_note(manifest, full_rows)


def _run_new_rows(manifest_entries: dict, merged_ids: Optional[list], prev_ok_ids: set,
                  done_ids: set, content_type: str) -> list[dict]:
    """这次运行并进总结的新行。节目（series）这次一条都没做成（全失败、全记成等转写）时返回空：
    以前做好但没并进总结的旧行不单独触发一次总结调用，等下次真有新单集再一起并。"""
    if merged_ids is not None:
        merged = set(merged_ids)
        # 开头就做好了的、或者这次做完的；任务期间别处加的、别处改成做好的不算（不是这次任务处理的）
        rows = [r for k, r in manifest_entries.items() if r.get("ok") and k not in merged
                and (k in prev_ok_ids or k in done_ids)]
    else:
        rows = [r for k, r in manifest_entries.items() if r.get("ok") and k not in prev_ok_ids
                and k in done_ids]
    if content_type == "series" and not any(r.get("ok") and k in done_ids for k, r in manifest_entries.items()):
        return []
    return rows


def _refresh_overall_summary(job: "_Job", manifest: dict, full_rows: list[dict], *, do_summary: bool,
                             regenerate_summary: bool, overall_model: str, was_stopped: bool,
                             new_rows: Optional[list[dict]] = None) -> tuple[Optional[str], bool]:
    """按需重新生成大会/节目总结，返回 (总结, 是否已停止)。

    new_rows：这次运行新处理成功的议题/单集。节目（series）已经有新版总结时只把这些并进去；
    一期新的都没有就沿用原总结，不白花一次调用。"""
    out_dir, summit_title, content_type = job.out_dir, job.summit_title, job.content_type
    backend, api_key, model, api_base = job.backend, job.api_key, job.model, job.api_base
    _llm_cache, stop_flag, report = job.llm_cache, job.stop_flag, job.report
    summary_name = "节目总结" if content_type == "series" else "大会总结"   # 只改给用户看的日志
    # 大会总结同理：这次运行如果没勾选生成摘要（比如只是想续跑剩下的议题），
    # 沿用上一次已经生成好的总结，不让 README 因为这次没重新生成而丢内容。
    # regenerate_summary=False 时（导入已经有总结的目录、用户选了"沿用已有总结"）
    # 同样沿用旧总结、不重新调用模型——但如果压根还没有旧总结可沿用，就算选了
    # "不重新生成"也还是要生成一次，不然这个目录会完全没有总结。
    overall_summary = manifest.get("overall_summary")
    # 上一次失败留下的占位文本（"_（大会总结生成失败：...）_"）不算"有总结可沿用"——
    # 不然选了"沿用已有总结"会把失败原因当成正经总结继续用，还提示"已经省了 token"，
    # 用户完全看不出上一次其实失败了。这里一律当成"没有总结"处理：不管
    # regenerate_summary 选没选，只要还没有一份真正生成成功的总结，就还是要重新生成。
    has_real_overall_summary = bool(overall_summary) and not _is_failed_overall_summary(overall_summary)
    # 节目追加了还没并进总结的新单集时，即使选了"沿用已有总结"也要把它们并进去，
    # 不然节目总结会一直停在旧的期数上
    want_new_overall_summary = (
        not was_stopped and do_summary and any(r["ok"] for r in full_rows)
        and (regenerate_summary or not has_real_overall_summary
             or (content_type == "series" and bool(new_rows)))
    )
    if (content_type != "series" and want_new_overall_summary
            and len(full_rows) == 1 and full_rows[0]["ok"]):
        # 只有一个议题（常见于临时链接贴了一个视频）时没有「大会」可总结：硬写的话，模型会把
        # 一个视频编成一场峰会（"与会者普遍认为……"、十几条"趋势与共识"）。这个议题自己的
        # 小结已经有了，这里直接不生成，也不沿用旧的。
        want_new_overall_summary = has_real_overall_summary = False
        overall_summary = None
        core_manifest.update(out_dir, lambda m: m.pop("overall_summary", None), into=manifest)
        report(log="只有一个议题，不生成大会总结（这个议题的小结已经有了）", stage="overall_summary")
    # 输出计划的主题改过（或第一次定）：现有总结不是按这些主题写的，整篇按新主题重写
    plan_titles = [g.get("title") for g in manifest.get("topic_plan") or [] if g.get("title")]
    plan_changed = (content_type == "series" and bool(plan_titles) and do_summary and not was_stopped
                    and any(r["ok"] for r in full_rows) and manifest.get("topic_plan_applied") != plan_titles)
    if plan_changed:
        want_new_overall_summary = True
    if (content_type == "series" and want_new_overall_summary and has_real_overall_summary
            and _is_new_series_summary(overall_summary) and not new_rows and not plan_changed):
        want_new_overall_summary = False
        report(log="这次没有新处理的单集，节目总结保持不变", stage="overall_summary")
    if not want_new_overall_summary and do_summary and has_real_overall_summary and not regenerate_summary:
        report(log=f"已沿用现有的{summary_name}，未重新生成（节省 token）", stage="overall_summary")
    if want_new_overall_summary:
        report(log=f"正在生成{summary_name}……", stage="overall_summary")
        # 生成失败（含返回空内容）时不能拿失败占位符去覆盖已经有的旧总结——那样一次
        # 偶发失败就会把之前好好的总结冲掉。只有压根没有旧总结可退回时才显示失败占位符；
        # 上一次本身就是失败占位符的话，也不当成"有旧总结"保留，避免占位符一直循环。
        previous_summary = overall_summary if has_real_overall_summary else None
        # 模型调用在事务外；调完只写总结相关的这几个顶层键（短事务，决定 3），不带 entries。
        # 停下时什么都不写（原总结本来就在磁盘上）
        top: dict = {}
        try:
            if plan_changed:
                report(log="按输出计划里的主题重写节目总结", stage="overall_summary")
            if content_type == "series":
                prompt = _series_overall_prompt(summit_title, manifest, full_rows, new_rows or [],
                                                None if plan_changed else previous_summary)
            else:
                topic_list = "\n".join(
                    f"- {r['entry']['title']}"
                    + (f"：{r['summary']['tldr']}" if r.get("summary") and r["summary"].get("tldr") else "")
                    for r in full_rows
                    if r["ok"]
                )
                prompt = SUMMIT_PROMPT.format(
                    summit_title=summit_title,
                    count=sum(1 for r in full_rows if r["ok"]),
                    topic_list=topic_list,
                )
            new_summary = _cached_summarize(
                prompt, backend, api_key=api_key, model=(overall_model or model), api_base=api_base,
                cache_dir=_llm_cache, stop_flag=stop_flag,
                # 议题数量多时（比如上百个）大会总结要点+主题索引里得把每个标题至少列两遍，
                # 篇幅很容易超过之前的 12000；20000 留了更多余量，同时仍在 Anthropic SDK
                # 非流式调用允许的单次输出上限内（超过约 21000 会要求改用流式接口）。
                max_tokens=20000, timeout=600,
            )
            overall_summary, topic_groups = _finalize_overall_summary(new_summary, full_rows)
            if content_type == "series" and plan_titles:
                overall_summary, topic_groups = order_by_topic_plan(overall_summary, topic_groups, plan_titles)
            if topic_groups:
                # 解析不出结构化分组时保留上一次已经存好的分组，不因为这次格式没对上就清空。
                top["topic_groups"] = topic_groups
            if content_type == "series":
                # 记下这份总结已经并进了哪些单集：这次停掉/失败没并进去的，下次还算"新的"
                top["summary_merged_ids"] = [r["entry"].get("id") for r in full_rows if r["ok"]]
                if plan_titles:
                    top["topic_plan_applied"] = plan_titles
            top["overall_summary"] = overall_summary
        except Stopped:
            was_stopped = True
            overall_summary = manifest.get("overall_summary")
            report(log=f"收到停止指令，{summary_name}没有重新生成（保留原有的）", stage="stopped")
        except SummarizeError as e:
            report(log=f"⚠️ {summary_name}生成失败：{e}" + ("，已保留原有总结" if previous_summary else ""))
            overall_summary = previous_summary or f"_（{summary_name}生成失败：{e}）_"
            top["overall_summary"] = overall_summary
        if top:
            core_manifest.update(out_dir, lambda m: m.update(top), into=manifest)
    return overall_summary, was_stopped


# 一次下载任务是一批：去文章页补抓全文最多 sources.SUMMARY_FULLTEXT_PER_BATCH 篇（按处理的先后）
@sources.fulltext_batch()
def process_job(
    *,
    summit_title: str,
    source_url: str,
    entries: list[dict],
    output_base_dir: str,
    backend: str,
    api_key: str,
    model: str,
    api_base: str = "",
    overall_model: str = "",
    max_transcript_chars: int = DEFAULT_MAX_TRANSCRIPT_CHARS,
    lang_prefs: list[str],
    do_summary: bool,
    do_overall_summary: Optional[bool] = None,
    regenerate_summary: bool = True,
    do_speaker_label: bool = False,
    do_speech_script: bool = False,
    speech_lang_mode: str = "bilingual",
    skip_existing: bool = True,
    agenda_order_map: Optional[dict[str, float]] = None,
    content_type: str = "summit",
    summary_length: str = "medium",
    index_title: Optional[str] = None,
    stop_flag: Optional[Callable[[], bool]] = None,
    pause_flag: Optional[Callable[[], bool]] = None,
    progress_cb: Optional[ProgressCB] = None,
    collection: Optional[dict] = None,
    host_name: str = "",
    topic_plan: Optional[list[dict]] = None,
    allow_asr: bool = False,
    out_dir: Optional[str] = None,
    asr_config=None,
    cookies: Optional[CookieSource] = None,
    max_name_bytes: Optional[int] = None,
) -> dict:
    """index_title：总结文件一级标题用的名字，默认就是 summit_title。Podcast 订阅
    更新时 summit_title 是文件夹名（清洗过的），标题要沿用原来的节目名。
    allow_asr：没有字幕、字幕不完整时当场识别。只有转写批次（transcribe_batch.py）传真；
    默认不识别，这一行记成「等转写」（core/manifest.WAIT_KEY）。
    out_dir：直接给定文件夹（转写批次按处理记录所在的文件夹跑），不再从标题和分组推。
    asr_config：语音识别配置（asr_backends.ASRConfig），传了就不读设置和钥匙；cookies：YouTube 登录状态来源
    （CookieSource，NO_COOKIES 表示不用）。不传时都按设置走。模型的后端、钥匙、地址本来就是参数。
    max_name_bytes（云端传，个人版不传）：新的一条的文件名按 UTF-8 截短，transcripts/、speech/（含 _EN）、notes/
    里的文件名连重名序号都不超过这么多字节（episode_base_name、core/manifest.reserve_row）。已有的一条沿用原来的
    文件名，不改名。不传时文件名跟以前逐字节相同。"""
    def report(**kw):
        if progress_cb:
            progress_cb(kw)

    role_context = PER_TOPIC_ROLE_CONTEXT.get(content_type, PER_TOPIC_ROLE_CONTEXT["summit"])
    length_instruction = PER_TOPIC_LENGTH_INSTRUCTIONS.get(summary_length, PER_TOPIC_LENGTH_INSTRUCTIONS["medium"])

    if out_dir:
        out_dir = os.path.realpath(out_dir)
    else:
        from .recording_groups import collection_for
        collection = collection_for(output_base_dir, summit_title, entries, collection)
        out_dir = summit_output_path(output_base_dir, summit_title, collection)
    transcripts_dir = os.path.join(out_dir, "transcripts")
    speech_dir = os.path.join(out_dir, "speech")
    cache_dir = os.path.join(out_dir, ".cache", "subtitles")
    _llm_cache = llm_cache_dir(out_dir)
    os.makedirs(transcripts_dir, exist_ok=True)
    if do_speech_script:
        os.makedirs(speech_dir, exist_ok=True)
    os.makedirs(cache_dir, exist_ok=True)

    # 处理进度持久化在输出目录里的 .manifest.json，键是视频 id：
    # - 稳定编号（rank）一旦写过就不再改变，保证文件名在多次续跑之间保持一致；
    # - skip_existing 时，已经成功且产物文件仍在的议题会直接跳过，不重新下载/调用 LLM；
    # - 失败/未处理的议题会保留在 manifest 里，方便只挑失败项重跑；
    # - 大会总结和 README 汇总目录里全部议题（不只是这次运行处理的那些），保证分批多次跑
    #   出来的输出仍然是一份完整的索引，不会因为只跑了一部分就把之前的结果冲掉。
    manifest = _load_manifest(out_dir)
    manifest_entries: dict[str, dict] = manifest["entries"]
    # 任务开头的顶层键：一个短事务，只写这几个键（决定 3），事务后 manifest 是磁盘上最新的
    given_host = (host_name or "").strip()

    def write_top(m: dict) -> str:
        # 记下这次跑用的节目类型和来源链接，供以后"导入已有目录重跑总结"、
        # "按播出时间重命名"这些不经过重新发现流程的操作直接读，不用重新猜。
        m["content_type"] = content_type
        m["source_url"] = source_url
        # 节目的主持人姓名填一次就记住，以后更新新单集时不用再填
        host = given_host or m.get("host_name") or ""
        if host:
            m["host_name"] = host
        # 订阅的输出计划里定好的主题（[{title, ids}]）：节目总结的长期主线和主题索引按它分组
        if topic_plan is not None:
            m["topic_plan"] = [g for g in topic_plan if g.get("title")]
        if collection:
            m["collection"] = collection
        # 上次任务崩了留下的占位行（core/manifest.reserve_row）：同一个文件夹同时只跑一个任务（ACTIVE_OUTPUT_DIRS），
        # 开头碰到的都是旧的，改成普通失败行（编号、文件名留着，下次重做时沿用）
        core_manifest.settle_reserved(m)
        return host

    host_name = core_manifest.update(out_dir, write_top, into=manifest)
    # 旧格式修复、换 id 挪行：各自一个短事务，按磁盘上最新的记录重算再写（_repair_in_transaction）
    if _repair_in_transaction(out_dir, manifest, _bootstrap_manifest_from_disk):
        report(log=f"（已将输出目录里 {len(manifest_entries)} 个已存在的旧产物纳入续跑记录）", stage="bootstrap")

    repaired, reset_count = _repair_in_transaction(out_dir, manifest, _repair_manifest_paths,
                                                   changed=lambda r: r[0])
    if repaired and reset_count:
        report(log=f"⚠️ 发现 {reset_count} 个议题的产物文件已丢失，已重置为待处理，会重新完整生成",
               stage="repair")

    restored_paths = _repair_in_transaction(out_dir, manifest, _prefer_original_manifest_paths)
    if restored_paths:
        report(
            log=f"（已把 {restored_paths} 个续跑产物路径恢复为原始文件名；后续会原位覆写，不再生成 _2 文件）",
            stage="repair",
        )

    moved = _adopt_moved_in_transaction(out_dir, manifest, entries)
    if moved:
        report(log=f"（有 {moved} 条内容在源里换了 id 或链接，已按链接/标题对上原来的记录，不会重复处理）",
               stage="repair")

    # 这次选中、还没做成的单集先记下来，每做完（成功或失败）一条划掉一条（已做成的本来就不记）。任务半路
    # 断了（服务重启、崩溃、手动停止）剩下的还在这份记录里，订阅「检查」据此把它们列回
    # 新单集——不然排在已处理的最新一期后面的那几期会被当成"更早的往期"藏起来。
    queued = [e.get("id") for e in entries
              if e.get("id") and not (manifest_entries.get(e.get("id")) or {}).get("ok")]
    if queued:
        core_manifest.update(out_dir, lambda m: m.__setitem__(
            QUEUED_KEY, list(dict.fromkeys(list(m.get(QUEUED_KEY) or []) + queued))), into=manifest)

    def unqueue(m: dict, vid: str) -> None:
        left = [q for q in m.get(QUEUED_KEY) or [] if q != vid]
        if left:
            m[QUEUED_KEY] = left
        else:
            m.pop(QUEUED_KEY, None)

    # 如果这次带着"按议程重新排序"的完整顺序信息（覆盖的是浏览器里看到的全部议题，
    # 不只是这次勾选处理的），先把已经生成好的旧文件按新顺序重新编号、改名，
    # 再往下处理这次选中的议题——新议题也直接用这批统一算好的编号，不用另外分配。
    rank_map: dict[str, int] = {}
    if agenda_order_map:
        rank_map = _renumber_by_order(out_dir, manifest, agenda_order_map, report)

    used_names = {
        os.path.splitext(os.path.basename(r["relative_path"]))[0]
        for r in manifest_entries.values() if r.get("relative_path")
    }
    # 新条目的编号先按内存里这份顺着排（单独一个写入方时跟以前一样）；真正写进磁盘时（reserve_name、finalize_row）
    # 在事务里核对，别的写入方这期间占了这个编号就改取磁盘上的下一个（core/manifest.reserve_row）
    rank_state = {"next": core_manifest.next_rank(manifest_entries.values(), rank_map.values())}
    fresh_ranks: set[str] = set()                                   # 编号是上面顺着排出来的条目
    reservations: dict[str, core_manifest.Reservation] = {}         # 已经在磁盘上占了编号和文件名、还没写完的
    # 每条开始处理时这一行的样子（深拷贝）：整行重建时据此认出别人这期间改过的键（core/manifest.keep_others）
    bases: dict[str, Optional[dict]] = {}
    done_ids: set[str] = set()   # 这次任务写完（finalize_row）的条目：节目总结、单集笔记只看这些，别处这期间改的行不算

    def reserve_name(vid: str, entry: dict, rank: int, name_for: Callable[[int], str]) -> tuple[int, str]:
        res = core_manifest.reserve_row(out_dir, vid, entry=entry, rank=rank, fixed_rank=vid not in fresh_ranks,
                                        name=name_for, subdir="transcripts", taken=used_names, into=manifest,
                                        **_given(max_name_bytes=transcript_name_bytes(max_name_bytes)))
        reservations[vid] = res
        used_names.add(os.path.splitext(os.path.basename(res.relative_path))[0])
        if vid in fresh_ranks:
            rank_state["next"] = max(rank_state["next"], res.rank + 1)
        return res.rank, res.relative_path

    def release_reservation(vid: str) -> None:
        res = reservations.pop(vid, None)
        if res is not None:
            try:
                core_manifest.release_row(out_dir, res, into=manifest)
            except (OSError, core_manifest.ManifestCorrupt):
                pass   # 放不掉就留着：占位行 ok 是假，下次当成失败项重做

    def finalize_row(vid: str, stable_rank: int, entry: dict, row: dict) -> None:
        """这一条做完（成功或失败）：一个短事务里只写这一行（整行重建）和待做队列里划掉它。
        占位记录等事务写成以后才划掉：事务抛错时 process_job 的 finally 还能放掉占位行。"""
        res = reservations.get(vid)
        base = bases.get(vid)
        new = core_manifest.new_row(
            rank=res.rank if res else stable_rank,
            entry={
                "id": entry.get("id"), "title": entry.get("title"), "url": entry.get("url"),
                "duration": entry.get("duration", 0), "is_raw_session": entry.get("is_raw_session", False),
                "source_type": entry.get("source_type"), "publish_date": entry.get("publish_date"),
                # 发表的时刻、收录的时刻（ISO 带时差，core/doctime.py）：有才写，老记录没有
                **{k: entry[k] for k in ("publish_at", "captured_at", "publish_guessed") if entry.get(k)},
                # 议程上这一场是哪天开的（议程给了日期才有）
                **({"session_date": agenda_session_date(entry)} if agenda_session_date(entry) else {}),
                "session_type": session_types.classify(entry),
                "session_type_override": entry.get("session_type_override"),
                "agenda_meta": entry.get("agenda_meta"),
                # 字幕来源（manual / auto / asr）：之后补生成整理稿、重排目录时要重写原稿开头的来源说明
                "sub_kind": entry.get("sub_kind"),
            },
            ok=row.get("ok", False),
            error=row.get("error"),
            relative_path=row.get("relative_path"),
            speech_relative_path=row.get("speech_relative_path"),
            speech_en_relative_path=row.get("speech_en_relative_path"),
            speech_lang_mode=row.get("speech_lang_mode"),
            summary=row.get("summary"),
            truncated=row.get("truncated", False),
            # 没有内容（不再列出）、等转写：有才写。以前这里不带 no_content，没有人声的短视频每次检查都又列出来
            **{k: row[k] for k in ("no_content", core_manifest.WAIT_KEY) if row.get(k)},
        )
        # 单集笔记的路径不是这一步产生的，重新处理时沿用原来的（改名撞车时它可能不是默认名）
        prev_note = (base or {}).get("note_relative_path")
        if prev_note:
            new["note_relative_path"] = prev_note

        def write(m: dict) -> None:
            disk_rows = m["entries"]
            disk_row = disk_rows.get(vid)
            if vid in fresh_ranks and res is None:
                others = [r for k, r in disk_rows.items() if k != vid and isinstance(r, dict)]
                if isinstance(disk_row, dict) and isinstance(disk_row.get("rank"), int) and disk_row["rank"] > 0:
                    new["rank"] = disk_row["rank"]          # 别人这期间建了这一行：用它的编号
                elif new["rank"] in {r.get("rank") for r in others}:
                    new["rank"] = core_manifest.next_rank(others)
            disk_rows[vid] = core_manifest.keep_others(dict(new), disk_row, base, FINALIZE_ROW_KEYS,
                                                       FINALIZE_ENTRY_KEYS)
            unqueue(m, vid)

        core_manifest.update(out_dir, write, into=manifest)
        reservations.pop(vid, None)
        done_ids.add(vid)
        if vid in fresh_ranks:
            rank_state["next"] = max(rank_state["next"], int(manifest_entries[vid].get("rank") or 0) + 1)
        rows.append(row)

    total = len(entries)
    rows: list[dict] = []
    # 这次运行之前的状态：跑完后据此判断哪些单集是"这次新处理成功的"（节目总结只并这些），
    # 哪些的小结这次变了（对应的单集笔记要重写）
    prev_ok_ids = {k for k, r in manifest_entries.items() if r.get("ok")}
    prev_summaries = {k: json.dumps(r.get("summary"), sort_keys=True, ensure_ascii=False)
                      for k, r in manifest_entries.items()}
    job = _Job(
        summit_title=summit_title, content_type=content_type, out_dir=out_dir, cache_dir=cache_dir,
        llm_cache=_llm_cache, backend=backend, api_key=api_key, model=model, api_base=api_base,
        max_transcript_chars=max_transcript_chars, lang_prefs=lang_prefs,
        do_speaker_label=do_speaker_label, do_speech_script=do_speech_script,
        speech_lang_mode=speech_lang_mode, role_context=role_context,
        length_instruction=length_instruction, stop_flag=stop_flag, report=report,
        used_names=used_names, finalize_row=finalize_row, rows=rows, summary_length=summary_length,
        host_name=host_name, allow_asr=allow_asr, reserve_name=reserve_name,
        asr_config=asr_config, cookies=cookies, max_name_bytes=max_name_bytes,
    )
    was_stopped = False
    stopped_after = total

    # 跑之前先给一句话概览：这次运行里有多少是跳过、只补缺失部分、重试此前失败的、
    # 全新处理——避免把"重试之前失败的议题"误看成"已完成的内容又被重新处理了一遍"。
    counts = {"skip": 0, "backfill": 0, "retry": 0, "new": 0}
    for _e in entries:
        counts[_entry_plan(_e, manifest_entries.get(_e.get("id")), out_dir, do_summary=do_summary,
                           do_speech_script=do_speech_script, skip_existing=skip_existing, speech_lang_mode=speech_lang_mode)[0]] += 1
    skip_count, backfill_count = counts["skip"], counts["backfill"]
    retry_failed_count, new_count = counts["retry"], counts["new"]
    _overview = []
    if skip_count:
        _overview.append(f"{skip_count} 个跳过（已生成过）")
    if backfill_count:
        _overview.append(f"{backfill_count} 个只补缺失部分（小结/演讲稿）")
    if retry_failed_count:
        _overview.append(f"{retry_failed_count} 个重试此前失败的议题")
    if new_count:
        _overview.append(f"{new_count} 个全新处理")
    report(log=f"本次共选中 {total} 个议题：" + "，".join(_overview), stage="overview")

    def wait_if_paused():
        if not (pause_flag and pause_flag()):
            return
        from core import llm_gate
        report(log="⏸️ 已暂停，等待继续……", stage="paused")
        with llm_gate.released(
            stop_flag=stop_flag,
            on_wait=lambda: report(log=f"⏳ {llm_gate.WAIT_MESSAGE}", stage="paused"),
        ):
            while pause_flag and pause_flag():
                time.sleep(0.5)
                if stop_flag and stop_flag():
                    break
        if not (stop_flag and stop_flag()):
            report(log="▶️ 已继续", stage="subtitle")

    for i, entry in enumerate(entries, start=1):
        wait_if_paused()
        if stop_flag and stop_flag():
            was_stopped = True
            stopped_after = i - 1
            report(log=f"收到停止指令，已处理 {i - 1}/{total}", stage="stopped")
            break

        title = entry["title"]
        vid = entry["id"]
        existing = manifest_entries.get(vid)
        # 重做已有的一期：收录时间、发表时刻沿用处理记录里的（重写文档时不变成这次的时间）。
        # 发表日期、议程日期也沿用：会议官网的议题目录（.recordings.json）里没有这两项，
        # 只补小结/演讲稿的那条路不重新问 YouTube，不接过来存回去就成了空的
        old_entry = (existing or {}).get("entry") or {}
        # 接过来的发表日期要是手机上猜的（处理那天，publish_guessed），猜的标记一起接过来，别变成真的发表日期
        if old_entry.get("publish_date") and not entry.get("publish_date"):
            entry["publish_date"] = old_entry["publish_date"]
            if old_entry.get("publish_guessed"):
                entry["publish_guessed"] = old_entry["publish_guessed"]
        if old_entry.get("session_date") and not entry.get("session_date"):
            entry["session_date"] = old_entry["session_date"]
        for key in ("captured_at", "publish_at"):
            old = ((existing or {}).get("entry") or {}).get(key)
            if old and not entry.get(key) and (key != "publish_at"
                                               or entry.get("publish_date") in (None, (existing.get("entry") or {}).get("publish_date"))):
                entry[key] = old
        stable_rank = (
            existing["rank"] if existing and existing.get("rank")
            else rank_map.get(vid) or entry.get("rank") or entry.get("index")
        )
        if not stable_rank:
            stable_rank = rank_state["next"]
            rank_state["next"] += 1
            fresh_ranks.add(vid)
        bases[vid] = copy.deepcopy(existing)

        kind, entry_do_summary, needs_summary_retry, needs_speech_backfill = _entry_plan(
            entry, existing, out_dir, do_summary=do_summary, do_speech_script=do_speech_script,
            skip_existing=skip_existing, speech_lang_mode=speech_lang_mode)

        if kind == "skip":
            metadata = {"session_type_override": entry.get("session_type_override"),
                        "agenda_meta": entry.get("agenda_meta")}
            if any((existing.get("entry") or {}).get(key) != value for key, value in metadata.items()):
                # 只改这一行 entry 里的这几项（短事务）；这一行在磁盘上已经没了就不建回来
                def write_metadata(m: dict) -> None:
                    disk_row = m["entries"].get(vid)
                    if not isinstance(disk_row, dict):
                        return
                    saved_entry = disk_row.setdefault("entry", {})
                    saved_entry.update(metadata, session_type=session_types.classify(entry))
                    if agenda_session_date(entry):
                        saved_entry["session_date"] = agenda_session_date(entry)
                core_manifest.update(out_dir, write_metadata, into=manifest)
                existing = manifest_entries.get(vid) or existing
            report(log=f"[{i}/{total}] ⏭️ 已生成过，跳过：{title}", stage="skip", current=i, total=total)
            rows.append(dict(existing, entry=entry))
            continue

        try:
            if kind == "backfill":
                _backfill_entry(job, i, total, entry, existing, stable_rank,
                                needs_summary_retry, needs_speech_backfill)
            else:
                finalize_row(vid, stable_rank, entry,
                             _process_entry(job, i, total, entry, existing, stable_rank, entry_do_summary))
        except Stopped:
            was_stopped = True
            stopped_after = i - 1
            report(log=f"收到停止指令，已处理 {i - 1}/{total}（正在处理的这一个没有保存）", stage="stopped")
            break
        finally:
            release_reservation(vid)   # 占了编号和文件名却没写完（停下、出错）：放掉；写完的已经不在 reservations 里

    # Also honor a request during the last entry before starting overall summaries or another group.
    if not was_stopped:
        wait_if_paused()

    # 停止信号可能在最后一个议题处理中到达，此时不会再进入下一轮循环检查。
    if not was_stopped and stop_flag and stop_flag():
        was_stopped = True
        stopped_after = len(entries)
        report(log=f"收到停止指令，已处理 {stopped_after}/{total}", stage="stopped")

    # 会议时间（core/summit_dates.py）：会议目录这份没手动填过的按议程日期更新（只存 agenda，老的 sessions 删掉）；
    # 大会下面的专题文件夹（collection）不存会议时间，自动存过的去掉
    if content_type == "summit":
        # 短事务：在磁盘上最新的各行上算，只改 event_dates
        core_manifest.update(out_dir, summit_dates.strip_event_dates if collection else summit_dates.auto_event_dates,
                             into=manifest)

    # README 汇总的是 manifest 里累计的全部议题（可能横跨好几次分批运行），
    # 不只是这次运行处理的那些，这样分批/续跑出来的输出仍然是一份完整索引。
    full_rows = sorted(manifest_entries.values(), key=lambda r: r.get("rank", 0))
    new_rows = _run_new_rows(manifest_entries, manifest.get("summary_merged_ids"), prev_ok_ids, done_ids,
                             content_type)

    if content_type == "series":
        # 先写单集笔记：节目总结里的主题索引要链到笔记上
        # 只看这次任务写完的条目：别处这期间改了小结的，不替它整篇重写单集笔记
        changed_ids = {k for k, r in manifest_entries.items() if k in done_ids
                       and json.dumps(r.get("summary"), sort_keys=True, ensure_ascii=False) != prev_summaries.get(k)}
        if _write_episode_notes_and_save(out_dir, manifest, full_rows, overwrite_ids=changed_ids):
            full_rows = sorted(manifest_entries.values(), key=lambda r: r.get("rank", 0))

    overall_summary, was_stopped = _refresh_overall_summary(
        job, manifest, full_rows,
        do_summary=do_summary if do_overall_summary is None else do_overall_summary,
        regenerate_summary=regenerate_summary,
        overall_model=overall_model, was_stopped=was_stopped, new_rows=new_rows)
    # 总结的事务刷新了内存副本：总览页按磁盘上最新的各行出（总结调用期间别处加的行也在）
    full_rows = sorted(manifest_entries.values(), key=lambda r: r.get("rank", 0))

    logo_relative_path = "../logo.svg" if os.path.exists(os.path.join(output_base_dir, "logo.svg")) else None
    index_path = _refresh_grouped_index(out_dir, manifest, report)
    if index_path is None:
        index_content = render_index_md(
            index_title or summit_title, source_url, overall_summary, full_rows, logo_relative_path,
            content_type=content_type,
        )
        index_path = _write_summary(out_dir, index_content)

    # 等转写的不算失败（不进「重试失败项」），单列出来
    waiting = [r for r in rows if core_manifest.awaiting_transcription(r)]
    failed = [r for r in rows if not r.get("ok") and not core_manifest.awaiting_transcription(r)]
    unprocessed_entries = entries[stopped_after:] if was_stopped else []
    if was_stopped:
        report(log=f"任务已停止，输出目录：{out_dir}", stage="stopped")
    else:
        report(log=f"全部完成，输出目录：{out_dir}", stage="done")
    return {
        "output_dir": out_dir, "index_path": index_path, "rows": rows,
        "full_rows": full_rows, "failed_entries": [r["entry"] for r in failed],
        "waiting_entries": [r["entry"] for r in waiting],
        "stopped": was_stopped, "unprocessed_entries": unprocessed_entries,
    }
