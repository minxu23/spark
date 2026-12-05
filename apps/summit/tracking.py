"""「信息跟进」：多个订阅源的新内容 → 逐条小结笔记 → 一份跨订阅的本批简报。

跟会议/播客那条 process_job 流程的区别：
- 检查新内容只做轻量的列表请求（RSS 一个请求、sitemap 只列链接），不抓正文；
- 每条内容一篇笔记，跟剪藏同一种写法（文件头、摘要在上、正文在下，core/clip_compose.render），放在订阅自己的文件夹里；
- 没有"累计总结"：每次运行只针对这一批勾选的内容出一份简报，按主题归并，
  放在 Spark/报告/简报/ 下（旧库是 信息/简报/），每个要点都链接回对应的单条笔记。

已处理过哪些条目仍然记在每个订阅文件夹的 .manifest.json 里（跟 process_job
同一种格式），这样检查新内容、续跑、失败重试都只看这一份记录。
"""

from __future__ import annotations

import copy
import os
import re
import socket
import time
import urllib.parse
from datetime import datetime, timedelta
from typing import Callable, Optional

from core import annotations as core_notes
from core import atomic
from core import clip_compose
from core import clips
from core import doctime
from core import feed_ledger
from core import feed_migrate
from core import filenames
from core import manifest as core_manifest
from core import output_layout
from core import sources
from core import track_translate

from . import pipeline
from core import subscriptions_store as store

ProgressCB = Callable[[dict], None]

YOUTUBE_LANG_PREFS = ["en", "zh-Hans", "zh-Hant", "zh"]
BRIEF_ITEM_BODY_CHARS = 600

TRACK_ITEM_PROMPT = """你是资讯编辑。下面是一篇资讯/博客文章或一期节目的正文（来自网页抓取或语音转写，可能夹杂少量噪音）。只根据正文归纳，不要补充正文里没有的信息。

来源：{source_name}
标题：{title}

请用中文输出，严格按以下格式（不要输出多余的开场白或解释）：

TLDR: <一句话核心结论，不超过40字，不要markdown>
{length_instruction}

正文：
\"\"\"
{text}
\"\"\"
"""

BRIEF_PROMPT = """你是资讯主编，要写一份信息简报。以下是本批从 {source_count} 个信息源收集到的 {count} 条新内容，每条带编号、来源、标题和小结。

用中文写，要求：
- 第一行写 `主题：……`，是个短语，不是句子：中文不超过 12 个字（一个英文名算 2 个字），只说这批最主要的一两件事，比如 `主题：Claude 安全能力与生物风险`（会用在文件名里，不带标点和编号）；
- 接着是 `## 要点速览`，3-5 条，每条一句话；
- 然后按主题归并（不是按来源罗列）：不同来源说的是同一件事就合在一起写。每个主题一个 `### 小标题`，下面用 2-4 句话说清发生了什么、为什么值得关注；
- 引用具体内容时在句末用方括号标编号，比如 [3] 或 [2][7]，只能用下面列出的编号；
- 每条内容只归进最相关的一个主题，实在归不进去的放到最后的 `### 其它`；
- 不要编造列表里没有的信息，不要写开场白和结束语。

本批内容：
{items}
"""


# ---------------------------------------------------------------------------
# 检查新内容
# ---------------------------------------------------------------------------

def list_entries(sub: dict, recent: int = 0, *, cookies: Optional["pipeline.CookieSource"] = None) -> dict:
    """按订阅记下的来源类型直接走对应的抓取方式——不用每次都把 Substack→RSS→
    sitemap 整条探测链重走一遍，sitemap 源也只列链接不抓正文。
    recent>0：YouTube 频道只取最新的这么多期（pipeline._fetch_youtube_playlist）。
    cookies：YouTube 登录状态从哪来（pipeline.CookieSource，NO_COOKIES 表示不用）；不传时按设置，跟以前一样。"""
    url = sub["url"]
    source_type = sub.get("source_type")
    if source_type == "rss" and not sources.is_apple_podcast_url(url):
        return sources.fetch_rss_playlist(url)
    if source_type == "article":
        return sources.fetch_sitemap_playlist(url, fetch_bodies=False)
    return pipeline.fetch_playlist(url, recent=recent, **pipeline._given(cookies=cookies))


# Podcast 检查新单集时 YouTube 频道先只翻最新的这么多期
PODCAST_RECENT = 100


def podcast_entries(sub: dict, *, cookies: Optional["pipeline.CookieSource"] = None) -> dict:
    """Podcast 订阅检查/更新用的单集列表：YouTube 频道先只取最新 PODCAST_RECENT 期。
    这一段里一期处理过的都没有时（好久没更新、频道又发得勤），判断不了哪些比已处理的
    新，再把整个频道翻一遍。cookies 同 list_entries；不传时调用写法跟以前一样。"""
    given = pipeline._given(cookies=cookies)
    got = list_entries(sub, recent=PODCAST_RECENT, **given)
    if got.get("capped"):
        done = _manifest_entries(sub["folder"])
        if not any((done.get(e.get("id")) or {}).get("ok") for e in got.get("entries") or []):
            got = list_entries(sub, **given)
    return got


def _manifest_entries(folder: str) -> dict:
    return core_manifest.load(folder)["entries"]


def _queued_ids(folder: str) -> list:
    return list(core_manifest.load(folder).get(pipeline.QUEUED_KEY) or [])


_DATE_PREFIX_RE = re.compile(r"^(\d{8})_")


def _processed_date(row: dict, feed_entry: Optional[dict]) -> str:
    """处理过的单集是哪天播出的：清单里记的原始条目、源里这一条、或者产物文件名
    开头的 YYYYMMDD_（节目的文件按播出日期命名）。都没有就返回空串。"""
    saved = row.get("entry") if isinstance(row.get("entry"), dict) else None
    if saved and saved.get("publish_guessed"):
        return ""   # 手机上源里没给日期、记的是处理那天：不能当成播出日期去比
    for e in (saved, feed_entry):
        if e and re.fullmatch(r"\d{8}", str(e.get("publish_date") or "")):
            return e["publish_date"]
    m = _DATE_PREFIX_RE.match(os.path.basename(str(row.get("relative_path") or "")))
    return m.group(1) if m else ""


def _day_before(yyyymmdd: str) -> str:
    try:
        return (datetime.strptime(yyyymmdd, "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")
    except ValueError:
        return yyyymmdd


def list_is_newest_first(url: str) -> bool:
    """YouTube 频道页（@xxx、/videos、/streams……，不是播放列表）列出来的视频
    一定是从新到旧——处理过的几期文件名里没有日期（老版本按编号命名）时，
    靠这个判断哪头是新的。播放列表的顺序由作者定，不能这么假设。"""
    try:
        link = pipeline.parse_youtube_url(url or "")
    except pipeline.NotYouTubeLink:
        return False
    return bool(link and link.channel_path)


def newer_than_processed(entries: list[dict], done: dict, *, newest_first: bool = False) -> Optional[set]:
    """Podcast 订阅只跟"比已处理的最新一期还新"的单集：返回这些条目的 id；
    判断不了（一期都没处理过、或者没法知道哪边是新的）时返回 None，表示不筛。

    源里的条目有播出日期时直接比日期；YouTube 播放列表/频道只给得出顺序、给不出
    日期，就用处理过的那几期（文件名里有日期）推断列表是从新到旧还是从旧到新，
    再取比最新那一期更靠"新"那一头的。"""
    processed = []   # (源里的位置, 播出日期)
    instants = {}    # 源里的位置 -> 处理过的那一期的发表时刻
    for i, e in enumerate(entries):
        row = done.get(e.get("id"))
        if row and row.get("ok"):
            processed.append((i, _processed_date(row, e)))
            at = doctime.parse(((row.get("entry") or {}) if isinstance(row.get("entry"), dict) else {}).get("publish_at")
                               or e.get("publish_at"))
            if isinstance(at, datetime):
                instants[i] = at
    dated = [(i, d) for i, d in processed if d]
    if not dated:
        if not (processed and newest_first):
            return None
        # 处理过的都没日期，但知道列表是新在前：排在最前面的那一期就是处理过的最新一期
        newest_idx, newest_date = min(i for i, _ in processed), ""
        direction = -1
    else:
        newest_idx, newest_date = max(dated, key=lambda x: x[1])
        # 列表方向：处理过的里面挑两期日期不同的，看日期大的排在前面还是后面
        direction = -1 if newest_first else 0   # -1：越靠前越新；1：越靠后越新；0：不知道
        oldest_idx, oldest_date = min(dated, key=lambda x: x[1])
        if oldest_date != newest_date:
            direction = -1 if newest_idx < oldest_idx else 1

    keep = set()
    for i, e in enumerate(entries):
        row = done.get(e.get("id"))
        if row and row.get("ok"):
            continue   # 已经处理过的本来就不是新单集
        d = str(e.get("publish_date") or "")
        e_at = doctime.parse(e.get("publish_at"))
        if newest_date and isinstance(e_at, datetime) and newest_idx in instants:
            # 两边都知道发表时刻：直接比时刻
            if e_at >= instants[newest_idx]:
                keep.add(e.get("id"))
        elif newest_date and re.fullmatch(r"\d{8}", d):
            # 只比日期时留一天的余量：日期从 UTC 那天改成本机那天、手机在别的时区写的，都可能差一天；
            # 多留的不会重复处理（按 id、链接去重）
            if d >= _day_before(newest_date):
                keep.add(e.get("id"))
        elif direction == 0:
            return None   # 没日期又不知道方向：宁可不筛，别把真正的新单集藏起来
        elif (direction < 0 and i < newest_idx) or (direction > 0 and i > newest_idx):
            keep.add(e.get("id"))
    return keep


def collapse_reuploads(entries: list[dict], done: dict, ignored: set) -> list[dict]:
    """频道把同一个视频传了两遍时只留一条。两条的视频 id 不同，处理记录认不出来。

    只折叠列表里挨着、标题和时长都一样的 YouTube 视频：大会里同名不同内容的视频
    时长不同，也不一定挨着。留哪条：处理成功过的 > 被忽略的 > 处理失败过的 > 靠前的，
    所以一条处理过或忽略过，另一条也不会再列出来。"""
    def key(e):
        title = re.sub(r"\s+", " ", str(e.get("title") or "")).strip().casefold()
        duration = str(e.get("duration") or "")
        if not title or duration in ("", "0") or e.get("source_type"):
            return None
        return title, duration

    def rank(e):
        rec = done.get(e.get("id")) or {}
        return 0 if rec.get("ok") else 1 if e.get("id") in ignored else 2 if rec else 3

    out: list[dict] = []
    for e in entries:
        k = key(e)
        if out and k is not None and key(out[-1]) == k:
            if rank(e) < rank(out[-1]):
                out[-1] = e
            continue
        out.append(e)
    return out


# 频道里的 Shorts、预告片：一两分钟，当简讯处理——只写整理稿，不写小结（没什么可总结的），
# 书架上收在节目最下面的「简讯」一组。手机上 EpisodeRunner.shortSeconds 同一条
SHORT_VIDEO_SECONDS = pipeline.SHORT_VIDEO_SECONDS


def is_short_video(e: dict) -> bool:
    """YouTube 的 Shorts 或不到 3 分钟的短视频。时长不知道（0 或没有）的不算，免得把正常单集藏掉。"""
    if e.get("source_type"):
        return False   # 只管 YouTube（别的来源这里会写明 source_type）
    if "/shorts/" in str(e.get("url") or ""):
        return True
    try:
        seconds = float(e.get("duration") or 0)
    except (TypeError, ValueError):
        return False
    return 0 < seconds <= SHORT_VIDEO_SECONDS


UNFINISHED_NOTE = "任务半路停了，这一期没做完"


def waiting_entries(sub: dict, entries: list[dict]) -> list[dict]:
    """列表里在等转写的条目（docs/电脑端演进方案.md 决定 12）：find_new 不列它们，这里单列。"""
    done = dict(_manifest_entries(sub["folder"]))
    for new_id, old_id in pipeline.match_moved_entries(done, entries).items():
        done[new_id] = done[old_id]
    ignored = set(sub.get("ignored_ids") or [])
    return [e for e in entries if e.get("id") and e.get("id") not in ignored
            and core_manifest.awaiting_transcription(done.get(e.get("id")))]


def find_new(sub: dict, entries: list[dict], *, only_newer: bool = False) -> list[dict]:
    """还没成功处理过、也没被忽略的条目。处理失败过的仍算新内容（下次可以重试），
    会带上上一次的失败原因。

    only_newer=True（Podcast 订阅）：只要比已处理的最新一期还新的——节目以前处理过
    一部分，更早的那些从没处理过的往期不算"新单集"（处理失败过的仍然算）。"""
    done = dict(_manifest_entries(sub["folder"]))
    # 上次任务选中了、半路断掉没做完的（见 pipeline.process_job）：不管排在哪都算新单集
    queued = {q for q in _queued_ids(sub["folder"]) if not (done.get(q) or {}).get("ok")}
    # 源里换了 id/链接的老内容（站点迁移、guid 改格式）：按链接/标题对上原来的记录，
    # 别当成新内容列出来。这里只是检查，不改 manifest，真正处理时把记录挪过去（process_job；信息跟进是 run_batch）
    for new_id, old_id in pipeline.match_moved_entries(done, entries).items():
        done[new_id] = done[old_id]
    ignored = set(sub.get("ignored_ids") or [])
    if sub.get("kind") == "podcast":
        # 短视频：订阅设了跳过就不列；不然标上 short、不要小结（pipeline._entry_plan 认 want_summary），
        # 记进处理记录后书架按 short 分组
        if sub.get("skip_shorts"):
            entries = [e for e in entries if not is_short_video(e)]
        else:
            entries = [dict(e, short=True, want_summary=False) if is_short_video(e) else e for e in entries]
        entries = collapse_reuploads(entries, done, ignored)
    if only_newer:
        newer = newer_than_processed(entries, done, newest_first=list_is_newest_first(sub.get("url", "")))
        if newer is not None:
            # 以前处理过但失败了的照样列出来（那是想要、没做成的，可以重试），
            # 只藏"从来没碰过的更早往期"
            entries = [e for e in entries if e.get("id") in newer or e.get("id") in done or e.get("id") in queued]
    new = []
    for e in entries:
        eid = e.get("id")
        if not eid or eid in ignored:
            continue
        rec = done.get(eid)
        if rec and (rec.get("ok") or rec.get("no_content")):
            # no_content：再试也一样的，不再列出。没有字幕也没有人声的短视频（pipeline.process_job 记的）；
            # Medium 的会员文章、一直拦截自动抓取的网站上的文章、网站上已经没有的文章（process_item 记的）
            continue
        if core_manifest.awaiting_transcription(rec):
            continue   # 等转写：不算新内容，也不算失败（waiting_entries 单列）
        item = dict(e)
        if rec and rec.get("error"):
            item["last_error"] = rec["error"]
        elif eid in queued:
            item["last_error"] = UNFINISHED_NOTE
        new.append(item)
    new.sort(key=lambda e: e.get("publish_date") or "", reverse=True)
    if sub.get("kind") == "track":
        # 信息订阅的积压（2026-12-04 用户定）：第一次检查只收最新 FIRST_CHECK_LIMIT 篇，记下界线 backlog_cutoff
        # （check 里写进订阅）；以后比界线早、又从没碰过的旧文章不算新内容。处理过、失败过、半路断掉的照常列。
        # 界线那天的：第一次检查时挡掉的那几条（backlog_skip）不列，别的照列——同一天发很多篇、sitemap 的 lastmod 全一样时，
        # 第二次检查不会把积压又列出来；界线那天后来才出现的文章也不会被藏住
        cutoff = sub.get("backlog_cutoff")
        if cutoff:
            skip = set(sub.get("backlog_skip") or [])
            new = [e for e in new if e["id"] in done or e["id"] in queued or not e.get("publish_date")
                   or e["publish_date"] > cutoff or (e["publish_date"] == cutoff and e["id"] not in skip)]
        elif not done and not queued:
            new = new[:FIRST_CHECK_LIMIT]
    return new


FIRST_CHECK_LIMIT = 10


BACKLOG_SKIP_MAX = 2000   # 界线那天挡掉的条目最多记这么多个（订阅列表里存得下；再多的源本来就少见）


def first_check_cutoff(sub: dict, entries: list[dict], today: Optional[str] = None) -> Optional[tuple[str, list[str]]]:
    """该给这条信息订阅记下的积压界线：(界线 YYYYMMDD, 界线那天挡掉的条目 id)。还没记过、文件夹里一条都没处理过
    （也没有半路断掉的）时才算：按发表日期从新到旧（同一天按源里的先后）取前 FIRST_CHECK_LIMIT 条，界线是其中最早那天，
    但不晚于今天（日期写错、活动日历把日子排在将来时，不能把以后真的新文章藏起来）。界线那天、不在这几条里的记下来，
    以后不列；界线那天后来才出现的照列。用不着记时返回 None。"""
    if sub.get("kind") != "track" or sub.get("backlog_cutoff"):
        return None
    if _manifest_entries(sub["folder"]) or _queued_ids(sub["folder"]):
        return None
    dated = [e for e in entries if e.get("publish_date") and e.get("id")]
    if not dated:
        return None
    ranked = sorted(dated, key=lambda e: e["publish_date"], reverse=True)   # sorted 是稳定的
    top = ranked[:FIRST_CHECK_LIMIT]
    today = today or time.strftime("%Y%m%d")
    cutoff = min(top[-1]["publish_date"], today)
    kept = {e["id"] for e in top}
    # 界线被压到今天（前几篇日期都在将来）时，今天的那些不是被「最新 10 篇」挡掉的，照列，不进 skip
    skip = [] if cutoff < top[-1]["publish_date"] else \
        [e["id"] for e in ranked if e["publish_date"] == cutoff and e["id"] not in kept]
    return cutoff, skip[:BACKLOG_SKIP_MAX]


# 打开/刷新页面就会把订阅全查一遍；YouTube 一个列表要几十秒，几分钟内再打开页面
# 就用刚抓到的列表（哪些处理过、忽略过每次照样现比，处理完马上不再算新的）。
# 「重新检查」「检查」按钮带 fresh，一定重新抓。
LIST_CACHE_SECONDS = 600
_list_cache: dict[tuple, tuple[float, dict, list]] = {}


def _backfill_categories(sub: dict, entries: list[dict],
                         folder_busy: Optional[Callable[[str], object]] = None, *,
                         manifest_locks_dir: Optional[str] = None) -> None:
    """以前处理过、记录里还没有 categories 的条目：列表里这一条带着分类（列表页链到的）就补进处理记录。
    只补列表里有的，不为补分类去抓文章页。folder_busy(文件夹) 为真（这个文件夹正有任务在跑）时不写：
    任务手里那份处理记录是开始时读的，存的时候会整份盖掉这里补的，等下次检查再补。
    写的时候在短事务里重新读一遍再改（core/manifest.update），不会盖掉别人刚存的。
    manifest_locks_dir：处理记录的锁目录（core/manifest.manifest_lock），不传跟以前一样。"""
    cats = {e["id"]: e["categories"] for e in entries if e.get("id") and e.get("categories")}
    if not cats:
        return
    folder = sub["folder"]

    def missing(rows: dict) -> list[str]:
        return [eid for eid in cats if isinstance(rows.get(eid), dict) and rows[eid].get("ok")
                and isinstance(rows[eid].get("entry"), dict) and "categories" not in rows[eid]["entry"]]

    if not missing(_manifest_entries(folder)) or (folder_busy and folder_busy(folder)):
        return
    def fill(manifest: dict) -> None:
        for eid in missing(manifest["entries"]):
            manifest["entries"][eid]["entry"]["categories"] = list(cats[eid])

    try:
        # 短事务：拿锁重读、只补缺的分类；没有要补的不写，没有处理记录不新建
        if manifest_locks_dir is None:
            core_manifest.update(folder, fill, create=False)
        else:
            core_manifest.update(folder, fill, create=False, locks_dir=manifest_locks_dir)
    except OSError:
        pass   # 写不进去：不影响这次检查，下次再补


def check(sub: dict, fresh: bool = False, folder_busy: Optional[Callable[[str], object]] = None, *,
          subscriptions: Optional[store.Location] = None, manifest_locks_dir: Optional[str] = None,
          cookies: Optional["pipeline.CookieSource"] = None) -> dict:
    """探测一条订阅有没有新内容——只调免费的列表请求，不碰模型。失败不抛出去。
    源指向内网地址时照常检查，提醒放在 warnings 里（订阅管理展开那一栏显示）。
    列表里带分类的条目顺手补进以前的处理记录（_backfill_categories；folder_busy 见那里）。
    subscriptions：订阅列表在哪（core/subscriptions_store.Location），记「上次检查时间」写到那里；
    manifest_locks_dir：补分类时处理记录的锁目录。两个都不传跟以前一样（个人版的调用方都不传）。
    只传一个抛 ValueError：只传一个时另一半会落回全局位置。
    cookies：列 YouTube 节目时的登录状态来源（pipeline.CookieSource）；不传时按设置，跟以前一样。"""
    if (subscriptions is None) != (manifest_locks_dir is None):
        raise ValueError("subscriptions 和 manifest_locks_dir 要么都传，要么都不传")
    only_newer = sub.get("kind") == "podcast"
    key = (sub.get("id"), sub.get("url"), sub.get("source_type"), only_newer)
    try:
        hit = None if fresh else _list_cache.get(key)
        if hit and time.time() - hit[0] < LIST_CACHE_SECONDS:
            got, warn_messages = hit[1], hit[2]
        else:
            given = pipeline._given(cookies=cookies)
            with sources.collect_fetch_warnings() as warns:
                got = podcast_entries(sub, **given) if only_newer else list_entries(sub, **given)
            warn_messages = list(warns.messages)
            _list_cache[key] = (time.time(), got, warn_messages)
        entries = got.get("entries") or []
        if manifest_locks_dir is None:
            _backfill_categories(sub, entries, folder_busy)
        else:
            _backfill_categories(sub, entries, folder_busy, manifest_locks_dir=manifest_locks_dir)
        got_cut = first_check_cutoff(sub, entries)
        if got_cut:
            # 第一次检查：记下积压界线，这次和以后都按它筛（find_new），比它早的旧文章不再列出来
            loc = {} if subscriptions is None else {"location": subscriptions}
            patch = {"backlog_cutoff": got_cut[0], "backlog_skip": got_cut[1]}
            store.update(sub["id"], patch, **loc)
            sub = dict(sub, **patch)
        new = find_new(sub, entries, only_newer=only_newer)
        waiting = waiting_entries(sub, entries)
        # 比已处理的更早、也没处理过的往期：不列出来，但告诉页面有多少
        older = len(find_new(sub, entries)) - len(new) if only_newer else 0
        if subscriptions is None:
            store.touch_checked(sub["id"])
        else:
            store.touch_checked(sub["id"], location=subscriptions)
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        if pipeline.is_youtube_bot_check(msg):
            msg = pipeline.YOUTUBE_BOT_CHECK_MESSAGE   # yt-dlp 原文是一大段英文，换成说人话的
        elif pipeline.is_youtube_cookie_error(msg):
            msg = pipeline.YOUTUBE_COOKIE_ERROR_MESSAGE
        return {"id": sub["id"], "error": msg, "new_count": 0, "new_entries": [], "total": 0}
    return {
        "id": sub["id"],
        "error": None,
        "warnings": warn_messages,
        "new_count": len(new),
        "new_entries": [
            {"id": e["id"], "title": e.get("title"), "publish_date": e.get("publish_date"),
             "url": e.get("url"), "last_error": e.get("last_error")}
            for e in new
        ],
        "total": len(entries),
        # 等转写的：不算新内容、不算失败，单列一类（转写批次处理它们）
        "waiting_count": len(waiting),
        "waiting_entries": [{"id": e["id"], "title": e.get("title"), "publish_date": e.get("publish_date"),
                             "url": e.get("url")} for e in waiting],
        "older_count": older,
        "capped": bool(got.get("capped")),   # 只看了最新的一段：total、older_count 是下限
        # 播放列表里没有标题的条目（pipeline.is_untitled_entry）列表里就没有：不算新内容、不记成已处理、
        # 不当失败报，下次检查有了标题就照常列出来。跳过了几个在订阅展开那一栏说一句
        **({"skipped_untitled_note": pipeline.untitled_skip_note(got["skipped_untitled"])}
           if got.get("skipped_untitled") else {}),
    }


# ---------------------------------------------------------------------------
# 单条处理
# ---------------------------------------------------------------------------

class WaitTranscription(Exception):
    """YouTube 条目没有字幕、这次不识别：process_item 把这一行记成「等转写」。"""


class TranscriptionFailed(Exception):
    """转写批次里识别没成功；参数是原因（local_asr.NO_SPEECH 时短视频记成没有内容）。"""


# download_subtitle 的 status["reason"] 里表示「被 YouTube 拦了」的那几种（跟这一条视频本身无关）
YOUTUBE_BLOCKED_REASONS = ("bot_check", "rate_limited")
# 被拦的那一行的错误前缀：处理记录里这样开头的就是「等补取」（不算失败次数，下次检查照常列出来）
PENDING_FETCH_PREFIX = "等补取"


class YouTubeBlocked(Exception):
    """取字幕时被 YouTube 拦了（要求验证不是机器人、限流）；参数是 download_subtitle 的 reason。
    只在调用方给了 cookies 时抛（云端），process_item 把这一行记成「等补取」；
    个人版不传 cookies，走原来的路（记成取不到字幕的失败）。"""


def _fetch_paragraphs(entry: dict, cache_dir: str, allow_asr: bool = False, *, asr_config=None,
                      cookies: Optional["pipeline.CookieSource"] = None) -> Optional[list[str]]:
    """allow_asr：没有字幕时当场识别，只有转写批次传真；不传时没有字幕抛 WaitTranscription。
    asr_config（asr_backends.ASRConfig）、cookies（pipeline.CookieSource）：调用方给的识别配置和 YouTube 登录状态来源，
    传了就不读设置和钥匙；不传时按设置走，调用写法跟以前一样。给了 cookies 时被 YouTube 拦了抛 YouTubeBlocked。"""
    st = entry.get("source_type")
    if st in ("rss", "wechat", "article"):
        got = sources.fetch_source_text(entry, cache_dir)
        return [t for _, t in got["paragraphs"]] if got else None
    if st == "substack":
        got = pipeline.fetch_substack_transcript(entry, cache_dir)
        return [t for _, t in got["paragraphs"]] if got else None
    status: dict = {}
    got = (pipeline.local_asr.cached(entry["id"], cache_dir)
           or pipeline.download_subtitle(entry["id"], cache_dir, YOUTUBE_LANG_PREFS, status=status,
                                         **pipeline._given(cookies=cookies)))
    if not got and cookies is not None and status.get("reason") in YOUTUBE_BLOCKED_REASONS:
        # 调用方给了登录状态来源（云端，不用 cookie）：被 YouTube 拦了单独报出来，调用方记成「等补取」
        raise YouTubeBlocked(status["reason"])
    if not got and status.get("reason") == "no_subtitles":
        if not allow_asr:
            raise WaitTranscription()
        got, problem = pipeline.transcribe_without_captions(
            entry, cache_dir, **pipeline._given(asr_config=asr_config, cookies=cookies))
        if not got:
            raise TranscriptionFailed(problem)
    if not got:
        return None
    pipeline.stamp_video_publish(entry, got)   # 有发布时刻记时刻，没有记 upload_date 那天
    return [t for _, t in pipeline.vtt_to_paragraphs(got["path"])]


def categories_field(entry: dict, previous: Optional[dict] = None) -> dict:
    """处理记录里跟着记的分类（列表页、文章页上取到的，core/sources.list_page_label）：有才写。
    previous：这条原来的记录，里面已有的分类不丢。"""
    cats = sources.merge_categories(entry.get("categories"), ((previous or {}).get("entry") or {}).get("categories"))
    return {"categories": cats} if cats else {}


def time_fields(entry: dict) -> dict:
    """处理记录里跟着记的发表时刻、收录时刻（ISO 带时差，core/doctime.py）：有才写。"""
    return {k: entry[k] for k in ("publish_at", "captured_at") if entry.get(k)}


def _unique_relpath(folder: str, fname: str, taken: set[str], *, max_name_bytes: Optional[int] = None) -> str:
    """fname 跟 taken（别的行记着的文件）或磁盘上已有的文件重了就加 _2、_3。
    max_name_bytes（云端传）：接上「_n」以后整个文件名也不超过这么多字节（截短主名，不切开字符）；不传时跟以前一样。"""
    stem, ext = os.path.splitext(fname)
    limit = None if max_name_bytes is None else max_name_bytes - len(ext.encode("utf-8"))
    candidate, n = fname, 2
    while candidate in taken or os.path.exists(os.path.join(folder, candidate)):
        candidate = filenames.numbered(stem, n, limit) + ext
        n += 1
    return candidate


def render_note(entry: dict, source_name: str, summary: dict, paragraphs: list[str],
                body: Optional[str] = None) -> str:
    """旧写法（「## 小结」「## 原文」）。process_item 已经不用它写了（改成剪藏写法），留着给旧写法的对照和测试，
    等批次 12 移除旧路径时一起删。body：「## 原文」一节的正文（外文文章译过以后是对照稿，见 core/track_translate.py）；
    不给就是 paragraphs 一段一行、段间空一行。"""
    lines = [f"# {entry.get('title') or 'Untitled'}", ""]
    lines.append(f"- 来源：{source_name}")
    lines += pipeline.entry_time_lines(entry)   # 发表时间、收录时间（core/doctime.py）
    if entry.get("url"):
        lines.append(f"- 原文链接：{entry['url']}")
    if entry.get("body_url"):   # 原文页只是封面或跳转页，正文是从这一页取的（core/sources._fetch_article_pages）
        lines.append(f"- 正文取自：{entry['body_url']}")
    lines += ["", "## 小结", ""]
    if summary.get("tldr"):
        lines += [f"**{summary['tldr']}**", ""]
    lines += [summary.get("body") or "", "", "## 原文", ""]
    if body is None:
        lines += [p + "\n" for p in paragraphs]
    else:
        lines.append(body)
    return "\n".join(lines).rstrip() + "\n"


def save_item(folder: str, entry: dict, summary: dict, rel: str, content: str, images: Optional[dict] = None) -> str:
    """手机上写好的一条：笔记存进订阅文件夹、记进 manifest，跟 process_item 写的一样，电脑以后就不会再处理这条。
    这条已经处理过就什么都不动。返回给人看的一句话。"""
    os.makedirs(folder, exist_ok=True)

    # 读处理记录、写文件、记一行在同一个短事务里（core/manifest.update，拿着处理记录的锁）：跟电脑上删除
    # （remote_tasks._delete_file 拿着这把锁移文件、标记）排开，不会出现文件进了废纸篓、这一行却记成 ok。
    # 写的是一个小文件，可以在事务里写
    def record(manifest: dict) -> tuple[str, Optional[str]]:
        records = manifest["entries"]
        done = records.get(entry["id"])
        if done and done.get("ok"):
            return f"已经有了：`{done.get('relative_path')}`", None
        if done and done.get("deleted") is True:   # 电脑上删掉了（core/feed_ledger）：不再建回来
            return f"这条在电脑上删掉了（移进了废纸篓），没再建：`{done.get('deleted_path')}`", None
        got = _unique_relpath(folder, rel, {r.get("relative_path") for r in records.values() if r.get("relative_path")})
        atomic.write_text(os.path.join(folder, got), content)
        _wrote("new")
        records[entry["id"]] = core_manifest.new_row(
            rank=(done or {}).get("rank") or core_manifest.next_rank(records.values()),
            entry={"id": entry["id"], "title": entry.get("title"), "url": entry.get("url"), "duration": 0,
                   "is_raw_session": False, "source_type": entry.get("source_type"),
                   "publish_date": entry.get("publish_date"), **time_fields(entry), **categories_field(entry, done)},
            ok=True, error=None, relative_path=got, speech_relative_path=None,
            summary=summary, truncated=False,
        )
        return "", got

    note, got = core_manifest.update(folder, record)
    if got is None:
        return note
    if images:   # 手机带来的图片原地址（{文件名: 地址}）记进来源表。下图不在这里：调用方拿着同步锁，
        # 由 core/remote_tasks.save_track_item 交给放开锁以后再下的那一套（images_later / _images_after_save）
        from core import clips
        try:
            clips.add_image_sources(folder, images)
        except (OSError, clips.JournalError):   # 只是记账：没记上的图以后退回打开原文找
            pass
    return f"存进了笔记库：`{os.path.basename(folder)}/{got}`"


IMAGE_BUDGET_SECONDS = 60     # 一篇文章下图最多花这么久（单张图自己还有 20 秒超时）
IMAGE_HOST_FAILS = 2          # 同一个主机连着下不成这么多张：这篇后面它的图不下了


def download_article_images(folder: str, images: dict, *, stop_flag: Optional[Callable[[], bool]] = None,
                            budget: float = IMAGE_BUDGET_SECONDS) -> tuple[int, int]:
    """收文章时把图片下到 <订阅文件夹>/attachments/（2026-12-04 用户定：收的时候就下，Obsidian 里直接能看）。
    images：{本地名（16 位十六进制.扩展名，或 attachments/<名>）: 原地址}。一张一张走 clips.download_images
    （防内网地址、每张 8MB、已有的不重下）。每张之前看一次 stop_flag 和这篇的总时限 budget；同一主机连着
    IMAGE_HOST_FAILS 张没下成就跳过它后面的图。没下的、下不成的不影响文章：来源表里有地址，打开时 clips.ensure_images 再补。
    返回 (下好的, 没下的)。名字不合规矩、不是网页地址的不下也不算。"""
    from core import clips
    todo = {}
    for name, url in images.items():
        key = name if name.startswith("attachments/") else f"attachments/{name}"
        if clips._RE_IMAGE_NAME.match(key) and isinstance(url, str) and url.startswith(("http://", "https://")):
            todo[key] = url
    ok = bad = 0
    deadline = time.monotonic() + budget
    host_fails: dict[str, int] = {}
    for key, url in todo.items():
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        if (stop_flag and stop_flag()) or time.monotonic() >= deadline or host_fails.get(host, 0) >= IMAGE_HOST_FAILS:
            bad += 1
            continue
        try:
            got, failed = clips.download_images({key: url}, folder)
        except OSError:
            got, failed = 0, 1
        ok += got
        bad += failed
        host_fails[host] = host_fails.get(host, 0) + 1 if failed else 0
    return ok, bad


EPISODE_WAITING_NOTE = "这一期在电脑上等转写，转写完会同步到手机"


def _wrote(kind: str) -> None:
    """手机交来的一条真的写进了笔记库：记给 core/remote_tasks.vault_kinds（调用方按它发「笔记库变了」）。
    已经有了、电脑上删掉了、在等转写都不写，也不记，就不发通知。"""
    from core import remote_tasks
    remote_tasks.wrote(kind)


def _free_relpath(rel: str, taken: set) -> str:
    """rel 跟 taken（别的行记着的文件）重了就加 _2、_3。只看记录，不看磁盘上有没有这个文件。"""
    stem, ext = os.path.splitext(rel)
    candidate, n = rel, 2
    while candidate in taken:
        candidate = f"{stem}_{n}{ext}"
        n += 1
    return candidate


def save_episode(folder: str, entry: dict, summary: dict, paragraphs: list[tuple[float, str]], lang: str,
                 speech: Optional[dict] = None, speakers: Optional[list[str]] = None,
                 speaker_mode: Optional[str] = None) -> str:
    """手机上写好的一期节目：用电脑自己的模板写文字记录、单集笔记和整理稿（speech：{text, mode}，
    旧版 App 不带），记进 manifest。这期已经处理过就不动，除非电脑上还没有整理稿、手机带来了。
    这期在电脑上等转写（core/manifest.awaiting_transcription）也不动，返回 EPISODE_WAITING_NOTE。
    speakers、speaker_mode：手机推测的发言人（每段一个，single / multi），旧版 App 不带；
    文字记录按发言人分段、文件头写发言人那一行，跟电脑自己推测的写法一样。
    文件名（发表日期_标题）跟别的行记着的文字记录重了（同一天同名的两期）就加 _2、_3，不盖掉别的一期。
    读记录、写这一期的几个文件、记一行在同一个短事务里（core/manifest.update）；只写这一期的文件，不调模型。"""
    os.makedirs(folder, exist_ok=True)
    eid = entry["id"]

    def record(manifest: dict) -> str:
        records = manifest["entries"]
        done = records.get(eid)
        if core_manifest.awaiting_transcription(done):
            # 电脑上在等转写（没有字幕或字幕不完整）：不拿手机这一版换掉等转写的行和设置；转写批次做完会同步到手机
            return EPISODE_WAITING_NOTE
        if done and done.get("ok"):
            if speech and not done.get("speech_relative_path") and done.get("relative_path"):
                _save_episode_speech(folder, manifest, done, speech, lang)
                _wrote("edit")   # 已有的一期补上整理稿
                return f"补上了整理稿：`{os.path.basename(folder)}/{done['speech_relative_path']}`"
            return f"已经有了：`{done.get('relative_path')}`"
        title = entry.get("title") or eid
        rel = f"transcripts/{entry['publish_date']}_{pipeline.sanitize_filename(title, 80)}.md"
        if not (done and done.get("relative_path") == rel):
            rel = _free_relpath(rel, {r.get("relative_path") for k, r in records.items()
                                      if k != eid and isinstance(r, dict) and r.get("relative_path")})
        os.makedirs(os.path.join(folder, "transcripts"), exist_ok=True)
        _wrote("new")
        atomic.write_text(os.path.join(folder, rel), pipeline.render_transcript_md(
            entry, os.path.basename(folder), paragraphs, summary, lang, speakers=speakers, speaker_mode=speaker_mode,
            include_summary=False, content_type="series"))
        row = core_manifest.new_row(rank=(done or {}).get("rank") or core_manifest.next_rank(records.values()),
                                    entry=entry, ok=True, error=None, relative_path=rel, speech_relative_path=None,
                                    speech_en_relative_path=None, summary=summary, truncated=False)
        records[eid] = row
        manifest.setdefault("content_type", "series")
        if speech:
            _save_episode_speech(folder, manifest, row, speech, lang, speakers, speaker_mode)
        else:
            pipeline.write_episode_notes(folder, [row], manifest=manifest)
        return f"存进了笔记库：`{os.path.basename(folder)}/{rel}`"

    return core_manifest.update(folder, record)


def _save_episode_speech(folder: str, manifest: dict, row: dict, speech: dict, lang: str,
                         speakers: Optional[list[str]] = None, speaker_mode: Optional[str] = None) -> None:
    """手机写的整理稿正文套上电脑的模板，笔记跟着带上整理稿的链接。在 save_episode 的事务里调，存由事务做。"""
    rel = "speech/" + os.path.basename(row["relative_path"])
    os.makedirs(os.path.join(folder, "speech"), exist_ok=True)
    pipeline._write_speech_outputs(
        folder, rel, speech["text"], speech["mode"], row["entry"], os.path.basename(folder), speaker_mode, speakers,
        row.get("summary"), row["relative_path"], "series", lang, "", row)
    pipeline.write_episode_notes(folder, [row], overwrite_ids={row["entry"]["id"]}, manifest=manifest)


class _Stop(Exception):
    pass


class _NetDown(Exception):
    pass


# 连着这么多次失败，再探一下网络；探下来确实不通就停下整批
NET_FAIL_STREAK = 3
# 暂停中隔多久再看一次「续跑了没、停止了没」（测试会调小）
PAUSE_POLL_SECONDS = 0.5
_NET_PROBE_HOSTS = ("www.apple.com", "www.cloudflare.com")


def _network_down() -> bool:
    """两个探测域名都解析不出来才算网络不通；有一个能解析就当网络是通的。"""
    for host in _NET_PROBE_HOSTS:
        try:
            socket.getaddrinfo(host, 443)
            return False
        except OSError:
            continue
    return True


def _translate_ask(llm: dict, folder: str, stop_flag: Optional[Callable[[], bool]]):
    """翻译用的模型：跟这篇写小结的同一个后端和模型，结果一样走缓存（重跑同一篇不用再译）。"""
    def ask(prompt, max_tokens=8000, timeout=300, images=None):
        return pipeline._cached_summarize(
            prompt, llm["backend"], api_key=llm["api_key"], model=llm["model"], api_base=llm["api_base"],
            max_tokens=max_tokens, timeout=timeout, cache_dir=pipeline.llm_cache_dir(folder), stop_flag=stop_flag)
    return ask


def _original_body(entry: dict, paragraphs: list[str], old_text: str, *, llm: dict, folder: str,
                   stop_flag: Optional[Callable[[], bool]], progress: Optional[Callable[[int, int], None]]
                   ) -> tuple[str, str]:
    """「## 原文」一节写什么，和要提醒的一句话（没有就空）。
    外文文章（同剪藏的判断：不少于 200 字、汉字不到一成）逐段配上中文译文；重做的一篇先接上旧文件里没变的段落
    和它们的译文、划线（track_translate.carry_paragraphs），只译剩下的。翻译失败、中途停止都不算这一条失败：
    没译成的段落留原文，提醒里说有几段没译成。"""
    body = track_translate.carry_paragraphs(old_text, paragraphs)
    if not track_translate.wants_source(entry) or not track_translate.needs_translation("\n\n".join(paragraphs)):
        return body, ""
    if not clip_compose.untranslated(body):
        return body, ""   # 旧文件里全都译过了
    try:
        body, missed = track_translate.translate(body, _translate_ask(llm, folder, stop_flag),
                                                 progress or (lambda n, total: None), stop_flag)
    except Exception as e:  # noqa: BLE001  翻译出了意外：照常存原文
        return body, f"没翻译：{e}"
    if not missed:
        return body, ""
    return body, f"有 {missed} 段没译成" + ("（中途停止）" if stop_flag and stop_flag() else "")


# 被网站拦截、或者文章页不存在（404），到第几次就不再列进新内容。被拦截的每一次里面 sources 已经隔几秒重试过一遍
BLOCKED_GIVE_UP = 2
BLOCKED_ERROR_PREFIX = "网站拦截了自动抓取"   # sources.FetchBlocked 的说法；加这个功能之前记下的失败靠它认
MEMBER_ONLY_NOTE = sources.MEMBER_ONLY_NOTE
PAID_ONLY_NOTE = sources.PAID_ONLY_NOTE
PAID_SKIP_KEY = "paid_skip"   # 条目上的标记（run_batch 设，不写进处理记录）：这个订阅付费文章多，付费的不收
# Medium 预告这一批没轮到补抓全文（每批名额 sources.SUMMARY_FULLTEXT_PER_BATCH）：这次不处理，下次检查时再列出来
FULLTEXT_DEFERRED_NOTE = "这一批补抓全文的名额已用完，这一篇下一批再取"


class _PageUnreachable(Exception):
    """Medium 预告去文章页时网络出错、超时、HTTP 5xx 这类：跟被拦截、打不开一起计数。"""


# Medium 会员文章的认法在 core/sources（阅读页的重新抓取也用）；这里留原来的名字
_medium_entry = sources.medium_entry
_medium_teaser_only = sources.medium_teaser_only


def _seconds(value) -> int:
    try:
        return max(0, int(float(value or 0)))
    except (TypeError, ValueError):
        return 0


def _track_wait_settings(summary_length: str) -> dict:
    """信息跟进的等转写行上记的设置：只有小结篇幅是这一批自己的，其余是信息跟进固定的做法。"""
    return core_manifest.wait_settings(do_summary=True, do_speech_script=False, speech_lang_mode="",
                                       summary_length=summary_length, lang_prefs=YOUTUBE_LANG_PREFS,
                                       do_speaker_label=False)


# process_item 记一行时整行重建、自己说了算的键（core/manifest.keep_others）：后写的算数。
# 别的键（note_relative_path、speech_checked_complete、entry.categories……）别人这期间改了就留下
RECORD_ROW_KEYS = frozenset({
    "rank", "entry", "ok", "error", "relative_path", "speech_relative_path", "speech_en_relative_path",
    "speech_lang_mode", "summary", "truncated", "updated_at", "blocked_count", "no_content", "last_error",
    core_manifest.WAIT_KEY})
RECORD_ENTRY_KEYS = frozenset({
    "id", "title", "url", "duration", "is_raw_session", "source_type", "publish_date", "publish_at",
    "captured_at", "body_url"})


def process_item(sub: dict, entry: dict, *, llm: dict, summary_length: str, max_chars: int,
                 stop_flag: Optional[Callable[[], bool]] = None,
                 translate_progress: Optional[Callable[[int, int], None]] = None,
                 existing_tags: Optional[list[str]] = None, allow_asr: bool = False,
                 asr_config=None, cookies: Optional["pipeline.CookieSource"] = None,
                 manifest_locks_dir: Optional[str] = None, max_name_bytes: Optional[int] = None) -> dict:
    """处理一条：抓正文 → 摘要 → 外文的逐段翻译 → 写成剪藏写法的一篇 → 记进 manifest。返回
    {ok, error, relative_path, summary, title, translate_note}。translate_note：翻译没做全时的提醒，没有就空。
    文字来源同剪藏：Markdown 正文（图片已是最终写法、不下载，原地址记进来源表）、剪藏的摘要写法和标签；
    视频（字幕）的小结提示词和字照旧，也写成剪藏写法。已有的一条沿用原来的文件名，旧写法的先换成剪藏写法再接笔记。
    existing_tags：给模型看的已有标签（run_batch 每个订阅算一次传进来）；不给就这里现算（folder_tags）。
    allow_asr：YouTube 条目没有字幕时当场识别，只有转写批次传真。不传时这一行记成「等转写」
    （core/manifest.WAIT_KEY，记上 summary_length），不调模型。
    asr_config、cookies：同 _fetch_paragraphs；给了 cookies 时被 YouTube 拦的一条记成「等补取」（返回带 pending_fetch）。
    manifest_locks_dir：处理记录（和图片来源表）的锁目录，即 core/manifest.manifest_lock 的 locks_dir。
    三个都不传时跟以前一样（个人版的调用方都不传）。
    max_name_bytes（云端传）：新笔记的文件名（连 .md 和重名的「_2」）按 UTF-8 不超过这么多字节
    （core/filenames.fit_file_name、_unique_relpath）。已有的一条沿用原来的文件名。不传时跟以前一样。"""
    folder = sub["folder"]
    lock_kw = {} if manifest_locks_dir is None else {"locks_dir": manifest_locks_dir}
    os.makedirs(folder, exist_ok=True)
    cache_dir = os.path.join(folder, ".cache", "sources")
    manifest = core_manifest.load(folder)
    records = manifest["entries"]
    eid = entry["id"]
    # 开头读到的这一行（深拷贝）：记一行时据此认出别人这期间改过的键（core/manifest.keep_others）
    base = copy.deepcopy(records.get(eid))

    def write_row(m: dict, ok: bool, error: Optional[str], rel: Optional[str], summary: Optional[dict],
                  duration: int = 0, **extra) -> dict:
        """在事务里（m 是锁内刚读的记录）只写这一行。"""
        rows = m["entries"]
        previous = rows.get(eid) or {}
        if not ok and previous.get("ok"):
            # 这条以前成功过（手动再勾一次时这次抓取/小结失败）：原笔记还在，不能把记录
            # 改成失败、路径清空——那样原笔记成孤儿，下次成功还会另起一个 _2.md
            previous["last_error"] = error
            previous["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            return {"ok": False, "error": error, "relative_path": previous.get("relative_path"),
                    "summary": previous.get("summary"), "title": entry.get("title")}
        new = core_manifest.new_row(
            rank=core_manifest.next_rank(rows.values())
            if eid not in rows else rows[eid].get("rank", 0),
            entry={
                "id": eid, "title": entry.get("title"), "url": entry.get("url"),
                "duration": duration, "is_raw_session": False,
                "source_type": entry.get("source_type"), "publish_date": entry.get("publish_date"),
                **time_fields(entry), **categories_field(entry, previous),
                **({"body_url": entry["body_url"]} if entry.get("body_url") else {}),
            },
            ok=ok, error=error, relative_path=rel, speech_relative_path=None,
            summary=summary, truncated=False,
            **extra,   # blocked_count、no_content：只在被拦截时带；成功或别的失败重写这一行，自然清掉
        )
        rows[eid] = core_manifest.keep_others(new, rows.get(eid), base, RECORD_ROW_KEYS, RECORD_ENTRY_KEYS)
        return {"ok": ok, "error": error, "relative_path": rel, "summary": summary,
                "title": entry.get("title")}

    def record(ok: bool, error: Optional[str], rel: Optional[str], summary: Optional[dict],
               duration: int = 0, **extra) -> dict:
        """短事务：拿锁、重读、只写这一行、存；内存里这份跟着刷新成最新的。"""
        return core_manifest.update(
            folder, lambda m: write_row(m, ok, error, rel, summary, duration, **extra), into=manifest, **lock_kw)

    text_source = track_translate.wants_source(entry)   # 文字来源写成剪藏写法；视频（字幕）的小结照旧，文件也是剪藏写法
    got = None
    paid = bool(text_source and sources.substack_paid_teaser(entry))
    if paid and entry.get(PAID_SKIP_KEY):
        # Substack 付费文章多的订阅（run_batch 按 sources.paid_mostly 标上，2026-12-05 定：整个订阅不收付费的）：
        # 不去文章页、不调模型、不写笔记文件。以前存成过的原记录不动
        if (records.get(eid) or {}).get("ok"):
            return record(False, PAID_ONLY_NOTE, None, None)
        return record(False, PAID_ONLY_NOTE, None, None, no_content=True)
    if paid:
        # 付费的只占一部分：收下。正文用订阅源里的公开部分（文章页上也只有这些），去掉结尾的「Read more」段，
        # 不去文章页、不占补全文名额；文件头写 paid: true（折叠规则的 paid 条件按它认）
        entry = dict(entry, rss_content_html=sources.strip_paid_tail(entry.get("rss_content_html") or "", entry.get("url") or ""))   # 副本：不改传进来的条目
    try:
        if text_source:
            # Medium 的预告去文章页没取到（被拦截、页面不在、网络出错、超时）：当抓取失败，走下面的失败计数，
            # 连续 BLOCKED_GIVE_UP 次才不再列出；不算会员墙（2026-12-01 定）。只有取到了页面、正文仍是预告，才记成会员文章
            try:
                got = _fetch_article(entry, cache_dir, **({"no_fetch": True} if paid else {}))
            except sources.urllib.error.URLError as e:
                if not _medium_teaser_only(entry):
                    raise
                why = f"HTTP {e.code}" if isinstance(e, sources.urllib.error.HTTPError) else (getattr(e, "reason", None) or e)
                raise _PageUnreachable(why) from e
            # 按块分（块里的字不动、代码块不从中间分开）：后面 carry_paragraphs 用空行接回去，跟转换出来的一字不差
            paragraphs = clip_compose.markdown_blocks(got["markdown"]) if got else None
        else:
            paragraphs = _fetch_paragraphs(entry, cache_dir, allow_asr=allow_asr,
                                           **pipeline._given(asr_config=asr_config, cookies=cookies))
    except YouTubeBlocked as e:
        # 云端：被 YouTube 拦了。不算失败次数（不带 blocked_count、no_content），下次检查照常列出来；这里不重试
        why = pipeline.subtitle_error_message(str(e))
        return dict(record(False, f"{PENDING_FETCH_PREFIX}：{why}", None, None,
                           duration=_seconds(entry.get("duration"))), pending_fetch=True)
    except WaitTranscription:
        # 没有字幕：记成等转写（时长照列表里的记，转写批次靠它算「共 X 小时」），接着做下一条
        return dict(record(False, core_manifest.WAIT_ERROR, None, None, duration=_seconds(entry.get("duration")),
                           **{core_manifest.WAIT_KEY: _track_wait_settings(summary_length)}), waiting=True)
    except TranscriptionFailed as e:
        problem = str(e)
        if problem == pipeline.local_asr.NO_SPEECH and is_short_video(entry):
            return record(False, "这个短视频没有字幕，也没有识别出人声；不会再列出来", None, None, no_content=True)
        if problem == pipeline.local_asr.NO_SPEECH:
            return record(False, "没有字幕，语音识别也没识别出内容", None, None)
        return dict(record(False, f"{core_manifest.WAIT_ERROR}（上次识别没成功：{problem}）", None, None,
                           duration=_seconds(entry.get("duration")),
                           **{core_manifest.WAIT_KEY: _track_wait_settings(summary_length)}), waiting=True)
    except (sources.FetchBlocked, sources.PageGone, _PageUnreachable) as e:
        unreachable = isinstance(e, _PageUnreachable)
        message = f"原文链接取不到（{e}），下次再试" if unreachable else str(e)
        before = records.get(eid) or {}
        if before.get("ok"):
            return record(False, message, None, None)   # 以前存成过笔记：原记录不动，也就谈不上「不再列出」
        gone = isinstance(e, sources.PageGone)
        # 被拦截、文章页不存在、（Medium 预告）网络出错合在一起数：都是「这一页现在取不到」。
        # Medium 只有一句简介的也一样数（2026-12-01 定：页面没取到，不算确认是会员墙）
        blocked = int(before.get("blocked_count") or 0) or (
            1 if str(before.get("error") or "").startswith(BLOCKED_ERROR_PREFIX) else 0)
        blocked += 1
        if blocked >= BLOCKED_GIVE_UP:
            why = (f"原文链接连续 {blocked} 次打不开（HTTP {e.code}）" if gone
                   else f"原文链接连续 {blocked} 次取不到（{e}）" if unreachable
                   else f"网站连续 {blocked} 次拦截了自动抓取")
            return record(False, f"{why}，不再列进新内容", None, None, blocked_count=blocked, no_content=True)
        return record(False, message, None, None, blocked_count=blocked)   # 下次检查时再列出来，可以重试
    except Exception as e:  # noqa: BLE001
        return record(False, f"抓取正文失败：{e}", None, None)
    if not paragraphs and paid:
        # 收下的付费文章，公开部分太短（订阅源里取不出正文）：去文章页也只有这些，不再列出来。以前存成过的原记录不动
        if (records.get(eid) or {}).get("ok"):
            return record(False, PAID_ONLY_NOTE, None, None)
        return record(False, PAID_ONLY_NOTE, None, None, no_content=True)
    if not paragraphs:
        return record(False, "没有抓到正文（可能是付费墙、需要登录，或者只有简介）", None, None)
    if text_source and got and got.get(sources.FULLTEXT_SKIPPED_KEY) and _medium_teaser_only(entry):
        # 这批补抓名额用完、没去文章页：不拿预告存笔记，也不算失败次数；记成失败（不带 no_content），下一批再列出来
        before = records.get(eid) or {}
        keep = {"blocked_count": before["blocked_count"]} if before.get("blocked_count") else {}
        return record(False, FULLTEXT_DEFERRED_NOTE, None, None, **keep)
    # 会员墙的认法：文章页取到了（没出错，见上），抠出的正文仍是 feed 里的预告（_rss_excerpt_result）
    if (text_source and got and _medium_teaser_only(entry)
            and sources._rss_excerpt_result(entry, got.get("paragraphs") or [])):
        before = records.get(eid) or {}
        if before.get("ok"):
            return record(False, MEMBER_ONLY_NOTE, None, None)
        return record(False, MEMBER_ONLY_NOTE, None, None, no_content=True)

    existing = records.get(eid) or {}
    if not entry.get("captured_at") and (existing.get("entry") or {}).get("captured_at"):
        entry["captured_at"] = existing["entry"]["captured_at"]   # 重做的一条：收录时间不变
    article = _article(sub, entry, got["markdown"] if got else "\n\n".join(paragraphs))
    if paid:
        article["paid"] = True
    rel = existing.get("relative_path")   # 已有的一条沿用原来的文件名（简报按相对路径链接，绝不改名）
    old = _old_text(folder, rel, sub, existing) if rel else ""
    if old is None:
        # 旧写法、转不成剪藏写法（CRLF、认不出的小节、核对没过）：文件一字不动，不调模型，这一条算失败
        return record(False, OLD_UNCONVERTIBLE, None, None)
    # 重做已有的一条、文件里原来有摘要的：照旧调模型，不把以前写好的摘要换成第一段
    short = text_source and (
        (not (old and clips.frontmatter(old).get("tldr")) and is_short_article(article["markdown"]))
        # 正文太短（不到 clip_compose.SUMMARY_MIN_CHARS，有图片的不算）、只是订阅源预告：同剪藏，不写摘要（2026-12-05）
        or bool(clip_compose.summary_skip(article["markdown"], feed=True)))
    if short:
        summary = shown = None   # 很短的文章不调模型写摘要（2026-12-04 用户定）：翻译做完后取第一段当一句话概括
    elif text_source:
        # 摘要同剪藏（clip_compose.summarize：剪藏的提示词、标签，长文写导读）。没写成整条算失败：简报要用摘要
        try:
            tags = existing_tags if existing_tags is not None else folder_tags(folder)
            full = clip_compose.summarize(article, tags, _translate_ask(llm, folder, stop_flag))
        except pipeline.Stopped:
            raise
        except (pipeline.SummarizeError, clip_compose.SummaryError) as e:
            return record(False, f"小结生成失败：{e}", None, None)
        summary = {"tldr": full["tldr"], "body": full["body"]}   # 处理记录里照旧只存这两项（简报、复盘、旧版手机在读）
        shown = dict(summary, tags=full["tags"])
    else:
        # 视频：提示词、小结的字跟以前一样（TRACK_ITEM_PROMPT），不出标签
        text = "\n".join(paragraphs)
        length_instruction = pipeline.PER_TOPIC_LENGTH_INSTRUCTIONS.get(
            summary_length, pipeline.PER_TOPIC_LENGTH_INSTRUCTIONS["medium"])
        prompt = TRACK_ITEM_PROMPT.format(
            source_name=sub.get("name") or "",
            title=entry.get("title") or "",
            length_instruction=length_instruction,
            text=pipeline._cap_transcript(text, max_chars),
        )
        try:
            raw = pipeline._cached_summarize(
                prompt, llm["backend"], api_key=llm["api_key"], model=llm["model"], api_base=llm["api_base"],
                cache_dir=pipeline.llm_cache_dir(folder), stop_flag=stop_flag,
            )
        except pipeline.Stopped:
            raise
        except pipeline.SummarizeError as e:
            return record(False, f"小结生成失败：{e}", None, None)
        summary = pipeline.parse_topic_summary(raw)
        shown = summary

    clipped = _clipped(entry, old)
    if not article["published"] and old:   # 这次没取到发表时间：文件里原来写着的不丢
        fm = clips.frontmatter(old)
        article["published"], article["publishedAt"] = fm.get("published") or "", fm.get("published_at") or ""
    body, translate_note = _original_body(entry, paragraphs, old, llm=llm, folder=folder, stop_flag=stop_flag,
                                          progress=translate_progress)
    article["markdown"] = body
    if short:
        summary = {"tldr": short_article_tldr(body, article.get("title") or ""), "body": ""}
        shown = dict(summary, from_body=True)   # 没有 tags 这一项：不写标签行；from_body：不写「摘要」一节
    content = clip_compose.render(article, clips.frontmatter(old).get("note") or "", shown, clipped)
    if old:
        # 重做已有的一条：文件里原来写着的发表日期、收录时间不丢；划线、批注、读后感、星标接回去
        # （原文没变的段落上的划线已经跟着段落接上了，carry_over 只补别处的，找不到的放进文末「以前的划线」）；
        # 星标、置顶、稍后再读按原来的先后放回文件头最后
        content = doctime.keep_time_lines(old, content)
        content = core_notes.carry_over(old, content)[0]
        from core import clip_capture   # 用到时再导入：它连着阅读页那一套
        content = clip_capture._keep_flags(old, content)
    # 定文件名、写文件、记处理记录在一个短事务里（拿着处理记录的锁）：
    # - 处理这条的时候在阅读页上删掉了它（core/feed_ledger.mark_deleted），就不再写回来（删除也拿着这把锁移文件、标记，两边排开）；
    # - 新文件名对着锁内刚读的各行取，别的写入方这期间加的行占的名字不会撞上
    name = filenames.fit_file_name(clip_compose.file_name(article["title"], clip_compose.name_day(article, clipped)),
                                   max_name_bytes)

    def write_done(m: dict) -> Optional[dict]:
        if feed_ledger.is_deleted(folder, eid):
            return None
        target = rel or _unique_relpath(folder, name, {r.get("relative_path") for r in m["entries"].values()
                                                        if isinstance(r, dict) and r.get("relative_path")},
                                        max_name_bytes=max_name_bytes)
        atomic.write_text(os.path.join(folder, target), content)
        return write_row(m, True, None, target, summary)

    done = core_manifest.update(folder, write_done, into=manifest, **lock_kw)
    if done is None:
        return {"ok": False, "error": feed_ledger.DELETED_NOTE, "relative_path": None, "summary": None,
                "title": entry.get("title")}
    res = dict(done, translate_note=translate_note)
    if got and got.get("images"):
        # 原地址记进这个订阅的来源表（图丢了按表重下，core/clips.ensure_images），再当场把图下好。
        # 云端（传了 manifest_locks_dir）照旧只记表、打开时才下：公共目录不替每篇文章存图
        try:
            clips.add_image_sources(folder, {k.split("/", 1)[1]: v for k, v in got["images"].items()
                                             if k.startswith("attachments/")}, **lock_kw)
        except (OSError, clips.JournalError):   # 只是记账：没记上的图以后退回打开原文找
            pass
        if manifest_locks_dir is None and done.get("ok"):
            download_article_images(folder, got["images"], stop_flag=stop_flag)
    return res


# 很短的文章（2026-12-04 用户定）：不调模型写摘要、不打标签，一句话概括取正文第一段（外文取它的中文译文）。
# 字数的算法挪到了 core/clip_compose.is_short_article（信息文章的 needs_summary 也认它）；这里留 tracking 自己的门槛，测试会单独改
SHORT_ARTICLE_CHARS_DEFAULT = clip_compose.SHORT_ARTICLE_CHARS
SHORT_ARTICLE_CHARS = SHORT_ARTICLE_CHARS_DEFAULT
SHORT_CJK_WEIGHT = clip_compose.SHORT_CJK_WEIGHT
SHORT_TLDR_MAX = 120
_CJK_CHAR_RE = clip_compose.SHORT_CJK_RE
_plain_text = clip_compose.short_plain_text


def is_short_article(markdown: str) -> bool:
    """原文（还没有译文）很短：中日韩文字按 SHORT_CJK_WEIGHT 折算后不到 SHORT_ARTICLE_CHARS。没有字的不算短（另有抓不到正文的处理）。"""
    return clip_compose.is_short_article(markdown, SHORT_ARTICLE_CHARS)


_ABBREV_RE = re.compile(r"(?:\b(?:e\.g|i\.e|etc|vs|mr|mrs|ms|dr|prof|inc|ltd|no|fig|st)|\b[A-Za-z])$", re.IGNORECASE)


def _first_sentence(t: str) -> str:
    """截到第一句：中文的句号、问号、叹号后面直接截；英文的要后面跟空白或结尾，并且前面不是缩写（e.g.、Dr.、单个字母）。
    找不到就截到 SHORT_TLDR_MAX 字加「…」。"""
    for m in re.finditer(r"[。！？]|[.!?](?=\s|$)", t):
        end = m.end()
        if end < 10:
            continue
        if end > SHORT_TLDR_MAX:
            break
        if m.group(0) == "." and _ABBREV_RE.search(t[:m.start()]):
            continue
        return t[:end]
    return t[:SHORT_TLDR_MAX].rstrip() + "…"


def _tldr_text(block: str) -> str:
    """一块的纯文字：去掉引用符号、列表符号（列表只取第一项）、图片、链接地址、加粗斜体和行内代码的符号。"""
    lines = [re.sub(r"^>\s?", "", x) for x in block.split("\n")]
    if lines and re.match(r"^\s*(?:[-*+]|\d{1,3}[.)])\s", lines[0]):
        lines = [lines[0]]
    t = " ".join(re.sub(r"^\s*(?:[-*+]|\d{1,3}[.)])\s+", "", x) for x in lines)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", t)
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"\*\*|__|`", "", t)
    t = re.sub(r"(?<!\w)[*_](?=\S)|(?<=\S)[*_](?!\w)", "", t)
    return re.sub(r"\s+", " ", t).strip()


def short_article_tldr(body: str, title: str = "") -> str:
    """一句话概括：正文第一段文字。外文段后面跟着中文译文（「> 」块）时取译文；第一段是列表时取第一项。
    跳过图片、代码、表格、小标题、日期署名行（连同它的译文）。截到第一句或 SHORT_TLDR_MAX 字。正文里一段字都没有时用标题。"""
    from core import sources
    blocks = [b.strip() for b in clip_compose.markdown_blocks(body or "") if b.strip()]
    i = 0
    while i < len(blocks):
        b = blocks[i]
        nxt = blocks[i + 1] if i + 1 < len(blocks) else ""
        has_tr = nxt.startswith(">") and _CJK_CHAR_RE.search(nxt) and not _CJK_CHAR_RE.search(b)
        skip = (b.startswith(("```", "|", "#", ">", "[阅读原文]")) or not _tldr_text(b)
                or sources._is_meta_line(b) or sources._DATE_ONLY_RE.match(_tldr_text(b)))
        if skip:
            i += 2 if has_tr and not b.startswith(">") else 1
            continue
        t = _tldr_text(nxt) if has_tr else _tldr_text(b)
        if t:
            return t if len(t) <= SHORT_TLDR_MAX else _first_sentence(t)
        i += 1
    t = re.sub(r"\s+", " ", title or "").strip()
    return t if len(t) <= SHORT_TLDR_MAX else _first_sentence(t)


def _fetch_article(entry: dict, cache_dir: str, *, no_fetch: bool = False) -> Optional[dict]:
    """文字来源的正文（Markdown，图片已是最终写法），{markdown, images, …}；抓不到 None。
    Substack 的是对话文字稿，没有图片，段落一段一块。"""
    if entry.get("source_type") == "substack":
        got = pipeline.fetch_substack_transcript(entry, cache_dir)
        return {"markdown": "\n\n".join(t for _, t in got["paragraphs"]), "images": {}} if got else None
    # Medium 预告：去文章页出的错往外抛，由 process_item 计数（不退回预告、不当没有正文）
    return sources.fetch_source_article(entry, cache_dir, strict_fetch=_medium_teaser_only(entry), no_fetch=no_fetch)


def folder_tags(folder: str) -> list[str]:
    """写摘要时给模型看的已有标签：剪藏的标签并上这个订阅文件夹里各篇文件头的标签。
    folder：订阅文件夹的绝对路径（<笔记库>/Spark/信息跟进/<订阅>）。读不出来当没有（只是给模型参考）。"""
    spark = os.path.dirname(os.path.dirname(folder))
    root, spark_name = os.path.split(spark)
    out: set = set()
    for rel_dir in (f"{spark_name}/{os.path.basename(clips.CLIPS_DIR)}",
                    f"{spark_name}/{os.path.basename(os.path.dirname(folder))}/{os.path.basename(folder)}"):
        try:
            out.update(t for c in clips.load_clips(root, rel_dir) for t in c["tags"])
        except Exception:  # noqa: BLE001
            continue
    return sorted(out)


def _article(sub: dict, entry: dict, markdown: str) -> dict:
    """clip_compose 用的 article：来源是订阅名，发表时间取条目的（手机上猜的日期不算）。"""
    when = None if entry.get("publish_guessed") else doctime.entry_published(entry)
    return {"url": entry.get("url") or "", "title": entry.get("title") or "Untitled", "source": sub.get("name") or "",
            "published": doctime.day(when).isoformat() if when else "",
            "publishedAt": doctime.iso(when) if isinstance(when, datetime) else "",
            "markdown": markdown, "titleGuessed": False, "imagesOnly": False,
            **({"bodyUrl": entry["body_url"]} if entry.get("body_url") else {})}


OLD_UNCONVERTIBLE = "这篇是旧写法、转不了，没有重做"


def _old_text(folder: str, rel: str, sub: dict, row: dict) -> Optional[str]:
    """重做一条时文件里现在的内容；没有文件返回空串。不是剪藏写法的（旧写法「## 小结」「## 原文」）先换成剪藏写法
    （core/feed_migrate.convert），笔记照剪藏的接法接回去。换不了的（CRLF、认不出的小节）、换出来核对没过的
    （feed_migrate.check）返回 None：调用方不重做，文件一字不动，读的人自己加的小节不会丢。"""
    try:
        with open(os.path.join(folder, rel), encoding="utf-8", newline="") as f:   # 不换行尾：CRLF 的认得出来
            old = f.read()
    except OSError:
        return ""
    if feed_migrate.is_new_format(old) and "\r" not in old:
        return old
    new, notes = feed_migrate.convert(old, source_name=sub.get("name") or "", row=row)
    # 原文里多出「## 」小节（旧写法自己不写，多半是读的人加的）：转过去会算进正文、重做时被新正文换掉，也不重做
    if (new == old or not feed_migrate.is_new_format(new) or feed_migrate.check(old, new)
            or any(kind == feed_migrate.ODD_HEADINGS for kind, _ in notes)):
        return None
    return new


def _clipped(entry: dict, old: str):
    """收录的那一刻：条目里记着的（重做的沿用处理记录里的），没有就用文件头里的，再没有就是现在（记回条目，跟着存进处理记录）。"""
    v = doctime.parse(entry.get("captured_at"))
    if isinstance(v, datetime):
        return v
    fm = clips.frontmatter(old) if old else {}
    v = doctime.parse(fm.get("clipped_at")) or doctime.parse(fm.get("clipped"))
    if v is not None:
        return v
    v = doctime.now()
    entry["captured_at"] = doctime.iso(v)
    return v


# ---------------------------------------------------------------------------
# 本批简报
# ---------------------------------------------------------------------------

_CITE_RE = re.compile(r"\[(\d{1,3})\]")


def _md_link(target: str) -> str:
    # 路径里经常有空格（订阅名、文章标题），用尖括号包起来 Obsidian 和 CommonMark 都认
    return f"<{target}>"


def brief_stamp(now: time.struct_time) -> str:
    """简报里「生成时间」的写法：「2026年10月30日 21:16」，同复盘（core/review.zh_stamp）。
    手机靠它给同一天的几份简报排先后（Doc.generatedTime），以前写成「2026-10-30 21:16」的它也认。"""
    return f"{now.tm_year}年{now.tm_mon}月{now.tm_mday}日 {now.tm_hour:02d}:{now.tm_min:02d}"


def render_brief(items: list[dict], brief_body: str, brief_dir: str, generated_at: str, topic: str = "") -> str:
    """items: [{n, title, source_name, publish_date, note_path(绝对路径)}]"""
    by_n = {it["n"]: it for it in items}

    def cite(m: re.Match) -> str:
        it = by_n.get(int(m.group(1)))
        if not it:
            return m.group(0)
        rel = os.path.relpath(it["note_path"], brief_dir)
        return f"[\\[{it['n']}\\]]({_md_link(rel)})"

    source_count = len({it["source_name"] for it in items})
    # 有主题时标题只写主题，生成时间放到正文第一行；没有主题才用时间当标题
    lines = [f"# 信息简报：{topic}" if topic else f"# 信息简报 · {generated_at}", "",
             f"生成时间：{generated_at}。本批 {len(items)} 条新内容，来自 {source_count} 个信息源。", ""]
    lines.append(_CITE_RE.sub(cite, brief_body.strip()))
    lines += ["", "## 本批内容", ""]
    for it in items:
        rel = os.path.relpath(it["note_path"], brief_dir)
        date = pipeline.format_publish_date(it["publish_date"]) if it.get("publish_date") else ""
        meta = " · ".join(x for x in (it["source_name"], date) if x)
        lines.append(f"{it['n']}. [{it['title']}]({_md_link(rel)}) — {meta}")
    return "\n".join(lines).rstrip() + "\n"


def _brief_items_text(items: list[dict]) -> str:
    blocks = []
    for it in items:
        body = (it["summary"].get("body") or "")[:BRIEF_ITEM_BODY_CHARS]
        blocks.append(
            f"[{it['n']}] 来源：{it['source_name']}｜标题：{it['title']}\n"
            f"小结：{it['summary'].get('tldr') or ''}\n{body}"
        )
    return "\n\n".join(blocks)


_TOPIC_LINE_RE = re.compile(r"^\s*\**\s*主题\s*[:：]\s*(.+?)\s*\**\s*$")
BRIEF_TOPIC_MAX = 24


def split_brief_topic(body: str) -> tuple[str, str]:
    """模型在简报第一行写的「主题：……」拿出来放进文件名，正文里去掉这一行。没写就返回空主题。
    文件名里不能用的字符（/ \\ : * ? " < > |）、换行去掉，太长的截到 BRIEF_TOPIC_MAX 个字。"""
    lines = body.strip().split("\n")
    m = _TOPIC_LINE_RE.match(lines[0]) if lines else None
    if not m:
        return "", body
    topic = re.sub(r'[/\\:*?"<>|\s]+', " ", m.group(1)).strip(" 。，、；.,;-·")
    if len(topic) > BRIEF_TOPIC_MAX:
        # 太长：在限度内最后一个空格、顿号、「与」「和」处截断，别把英文词或词语截一半
        cut = max(topic.rfind(c, 0, BRIEF_TOPIC_MAX + 1) for c in (" ", "、", "与", "和", "，"))
        topic = topic[:cut] if cut >= BRIEF_TOPIC_MAX // 2 else topic[:BRIEF_TOPIC_MAX]
    return topic.rstrip(" 。，、；.,;-·与和"), "\n".join(lines[1:]).strip()


def _write_brief(brief_dir: str, stamp: str, content: str, topic: str = "") -> str:
    """文件名：「20261030 信息简报：这批的主题.md」（全角冒号，文件名里能用；生成时刻写在正文里），没有主题就不带后半截。
    同一天两批简报主题撞了也不会互相覆盖：用独占方式创建文件，名字被占了就加序号。"""
    base = f"{stamp} 信息简报" + (f"：{topic}" if topic else "")
    n = 1
    while True:
        name = f"{base}.md" if n == 1 else f"{base} ({n}).md"
        path = os.path.join(brief_dir, name)
        try:
            with open(path, "x", encoding="utf-8") as f:
                f.write(content)
            return path
        except FileExistsError:
            n += 1


def newest_items(items: list[dict], limit: int) -> list[dict]:
    """发表时间最近的 limit 条，留下的保持原来的先后。按处理后的 publish_date（YYYYMMDD，文章页上取到的）比，
    没有发表日期的排最后；日期一样的，原来排在前面的先留。"""
    order = sorted(range(len(items)), key=lambda i: (str(items[i].get("publish_date") or ""), -i), reverse=True)
    keep = set(order[:limit])
    return [it for i, it in enumerate(items) if i in keep]


def _adopt_moved(folder: str, entries: list[dict], locks_dir: Optional[str] = None) -> dict[str, str]:
    """源里文章的 id 变了（有的订阅源给的链接带排位参数，文章在列表里挪个位置链接就变）：处理之前把
    旧记录挪到新 id 下。不挪的话 process_item 会按新 id 另记一条，同一篇越攒越多，
    「上次为什么失败」「被拦截了几次」也都接不上。
    返回 {旧 id: 新 id}：勾选时拿到的是旧 id 的，调用方换成新的再处理。
    locks_dir：处理记录的锁目录；不传跟以前一样。"""
    try:
        if not pipeline.match_moved_entries(_manifest_entries(folder), entries):
            return {}
        def adopt(manifest: dict) -> dict[str, str]:
            moves = pipeline.match_moved_entries(manifest["entries"], entries)
            pipeline.adopt_moved_entries(manifest, entries)
            return {old: new for new, old in moves.items()}

        if locks_dir is None:
            return core_manifest.update(folder, adopt, create=False)
        return core_manifest.update(folder, adopt, create=False, locks_dir=locks_dir)
    except (core_manifest.ManifestCorrupt, OSError):
        # 处理记录读不出来、锁或者写文件出错：这里不管，不让整批停下；下面逐条处理时各自报错
        return {}


def run_batch(
    selections: list[tuple[dict, list[str]]],
    *,
    output_dir: str,
    llm: dict,
    summary_length: str = "medium",
    max_chars: int = pipeline.DEFAULT_MAX_TRANSCRIPT_CHARS,
    brief_model: str = "",
    make_brief: bool = True,
    brief_limit: int = 0,
    stop_flag: Optional[Callable[[], bool]] = None,
    progress_cb: Optional[ProgressCB] = None,
    pause_flag: Optional[Callable[[], bool]] = None,
    pause_closed_cb: Optional[Callable[[], None]] = None,
    allow_asr: bool = False,
    asr_config=None,
    cookies: Optional["pipeline.CookieSource"] = None,
    manifest_locks_dir: Optional[str] = None,
    max_name_bytes: Optional[int] = None,
    after_sub: Optional[Callable[..., object]] = None,
) -> dict:
    """selections: [(订阅, [要处理的条目 id])]。逐条处理，最后出一份本批简报
    （brief_model 非空时简报单独用这个模型）。
    make_brief=False（新内容页的「抓取」）：只逐条存笔记，不出简报——不调模型合成、不写简报文件，
    日志里也不提简报。默认出简报，老的调用方（「抓取并生成简报」、找内容页、手机交来的检查订阅）照旧。
    brief_limit>0：处理成功的条目比它多时，简报只用发表时间最近的这么多篇（几千条放不进一次模型调用）；
    笔记照样每条都存。
    pause_flag()：为真时在条目之间停下等（取列表前、每条开始前、出简报前），不打断正在处理的那一条。
    等的时候让出 Ollama 闸门（同会议任务的 wait_if_paused），停止能打断等待。
    pause_closed_cb()：过了最后一个暂停点（条目循环结束、出简报前的检查做完；不出简报时就是循环结束）后调一次。
    此后再点暂停不会生效：调用方在这里关掉暂停入口、清掉已经点下的暂停。
    allow_asr、asr_config、cookies、manifest_locks_dir：交给 list_entries、_adopt_moved、process_item（见 process_item）。
    都不传时调用写法跟以前一样（个人版的调用方都不传）。给了 cookies 时结果多一项 pending_fetch：
    被 YouTube 拦了、记成「等补取」的条目，不算失败。
    max_name_bytes：交给 process_item（新笔记文件名的字节上限，云端传）；不传时跟以前一样。
    after_sub(sub, new_count, llm=, stop_flag=, log=)：一个订阅的条目处理完、这一批给它写入了新文章（new_count>0）时调一次
    （个人版传 core/series_fold.after_batch：认出定期发布的系列并折叠）。点了停止、断网跳出时不调；它出错只记一行，不算失败。"""
    item_kw = pipeline._given(asr_config=asr_config, cookies=cookies, manifest_locks_dir=manifest_locks_dir,
                              max_name_bytes=max_name_bytes)
    if allow_asr:
        item_kw["allow_asr"] = True

    def report(**kw):
        if progress_cb:
            progress_cb(kw)

    def stopped() -> bool:
        return bool(stop_flag and stop_flag())

    def wait_if_paused() -> bool:
        """暂停了就在这里等到续跑或停止。真的等过返回 True。"""
        if not (pause_flag and pause_flag()) or stopped():
            return False
        from core import llm_gate
        report(log="⏸️ 已暂停，等待继续……", stage="paused")
        with llm_gate.released(
            stop_flag=stop_flag,
            on_wait=lambda: report(log=f"⏳ {llm_gate.WAIT_MESSAGE}", stage="paused"),
        ):
            while pause_flag() and not stopped():
                time.sleep(PAUSE_POLL_SECONDS)
        if not stopped():
            report(log="▶️ 已继续")
        return True

    total = sum(len(ids) for _, ids in selections)
    done_items: list[dict] = []
    failed: list[dict] = []
    waiting: list[dict] = []   # 没有字幕、记成等转写的（不算失败，转写批次处理）
    pending_fetch: list[dict] = []   # 被 YouTube 拦了、记成等补取的（只有给了 cookies 时才有；不算失败）
    warnings: list[str] = []   # 存成了、但没做全的（翻译有段落没译成）：不算失败
    i = 0
    was_stopped = False
    network_down = False
    streak = 0   # 连续失败的次数：获取列表失败、条目处理失败各算一次；处理成功一条就清零

    def fail_streak() -> None:
        nonlocal streak
        streak += 1
        if streak >= NET_FAIL_STREAK and _network_down():
            raise _NetDown

    try:
        for sub, ids in selections:
            wait_if_paused()
            if stopped():
                raise _Stop
            name = sub.get("name") or ""
            report(log=f"获取「{name}」的条目列表……", stage="list", current=i, total=total)
            try:
                listed = list_entries(sub, **pipeline._given(cookies=cookies))
                by_id = {e["id"]: e for e in (listed.get("entries") or []) if e.get("id")}
            except Exception as e:  # noqa: BLE001
                # 一个源取不到列表，只记一条（勾了几条写在 count 里），不按条目各记一行
                failed.append({"sub_name": name, "id": "", "title": "", "error": f"获取列表失败：{e}",
                               "kind": "list", "count": len(ids)})
                i += len(ids)
                report(log=f"  ⚠️ 获取列表失败：{e}", current=i, total=total)
                fail_streak()
                continue
            renamed = (_adopt_moved(sub["folder"], list(by_id.values())) if manifest_locks_dir is None
                       else _adopt_moved(sub["folder"], list(by_id.values()), manifest_locks_dir))
            tags = folder_tags(sub["folder"])   # 给模型看的已有标签：每个订阅算一次
            # 付费文章多的订阅（这次拿到的条目里最新 20 条有一半以上是付费的）整个不收付费的；只占一部分的收下
            if sources.paid_mostly(list(by_id.values())):
                for e in by_id.values():
                    e[PAID_SKIP_KEY] = True
            sub_done = len(done_items)
            # 补抓全文的名额按订阅分：一个订阅这一批最多去文章页补抓 SUMMARY_FULLTEXT_PER_BATCH 篇（按处理的先后）
            with sources.fulltext_batch():
                for eid in ids:
                    wait_if_paused()   # 条目之间：上一条已经存好
                    if stopped():
                        raise _Stop
                    i += 1
                    eid = renamed.get(eid, eid)   # 勾选之后源里这一篇换了 id：按新的处理
                    entry = by_id.get(eid)
                    if not entry:
                        # 重试以前失败的条目时，源的列表可能已经翻页把它挤掉了；manifest 里记着它的链接，照样能抓
                        saved = (_manifest_entries(sub["folder"]).get(eid) or {}).get("entry") or {}
                        entry = saved if saved.get("url") else None
                    if not entry:
                        failed.append({"sub_name": name, "id": eid, "title": saved.get("title") or eid,
                                       "error": "这一条已经不在源的列表里了"})
                        report(log=f"[{i}/{total}] ⚠️ 已不在「{name}」的列表里，跳过", current=i, total=total)
                        continue
                    report(log=f"[{i}/{total}] {name}：{entry.get('title')}", stage="item", current=i, total=total)

                    def translating(n: int, of: int) -> None:
                        report(log=f"  翻译 {n}/{of}", stage="translate")
                    try:
                        res = process_item(sub, entry, llm=llm, summary_length=summary_length,
                                           max_chars=max_chars, stop_flag=stop_flag, translate_progress=translating,
                                           existing_tags=tags, **item_kw)
                    except pipeline.Stopped:
                        raise
                    except Exception as e:  # noqa: BLE001
                        # 这个订阅的 manifest 坏了、笔记写不进去之类：只算这一条失败，
                        # 不能让整批（连同已经处理完的条目）都没有简报
                        res = {"ok": False, "error": f"处理失败：{e}"}
                    if res["ok"] and res.get("translate_note"):
                        title = res["title"] or entry.get("title") or ""
                        warnings.append(f"{name}：{title}：{res['translate_note']}")
                        report(log=f"  ⚠️ 翻译：{res['translate_note']}，文章已保存，没译的段落留原文")
                    if res.get("pending_fetch"):
                        pending_fetch.append({"sub_name": name, "id": eid, "title": entry.get("title")})
                        report(log=f"  ⏳ {res['error']}")
                    elif res.get("waiting"):
                        waiting.append({"sub_name": name, "id": eid, "title": entry.get("title")})
                        report(log=f"  ⏳ {res['error']}")
                    elif res["ok"]:
                        streak = 0
                        done_items.append({
                            "title": res["title"] or entry.get("title") or "", "source_name": name,
                            "publish_date": entry.get("publish_date"), "summary": res["summary"],
                            "note_path": os.path.join(sub["folder"], res["relative_path"]),
                        })
                    else:
                        failed.append({"sub_name": name, "id": eid, "title": entry.get("title"), "error": res["error"]})
                        report(log=f"  ⚠️ {res['error']}")
                        fail_streak()
            if after_sub and len(done_items) > sub_done and not stopped():
                try:
                    after_sub(sub, len(done_items) - sub_done, llm=llm, stop_flag=stop_flag,
                              log=lambda m: report(log=m))
                except Exception as e:  # noqa: BLE001
                    report(log=f"  ⚠️ 认系列出错：{e}")
    except _NetDown:
        was_stopped = True
        network_down = True
        report(log="网络不通，已停下；已处理完的条目都已保存，没处理的下次检查还会出现")
    except (_Stop, pipeline.Stopped):
        was_stopped = True
        report(log="收到停止指令，已停止；已处理完的条目都已保存，没处理的下次检查还会出现")

    # 最后一条处理中点的暂停：出简报前也停下等（同会议任务在总的总结前等一次）
    if not was_stopped and done_items and make_brief and wait_if_paused() and stopped():
        was_stopped = True
        report(log="收到停止指令，已停止；已处理完的条目都已保存，没处理的下次检查还会出现")

    if pause_closed_cb:
        pause_closed_cb()   # 最后一个暂停点已过：此后的暂停不会生效

    result = {"processed": len(done_items), "failed": failed, "waiting": waiting, "stopped": was_stopped, "network_down": network_down, "warnings": warnings,
              "brief_path": None, "brief_markdown": None, "brief_error": None}
    if cookies is not None:
        result["pending_fetch"] = pending_fetch   # 只在给了 cookies 时多这一项：个人版的结果跟以前一模一样
    if not done_items:
        return result
    if not make_brief:
        if not was_stopped:
            report(log=f"抓取完成：{len(done_items)} 条已存成笔记", stage="done", current=total, total=total)
        return result
    if was_stopped:
        report(log="本次没有生成简报（中途停止）；已处理的条目已经保存")
        return result

    if brief_limit and len(done_items) > brief_limit:
        report(log=f"处理成功 {len(done_items)} 条，简报只用发表时间最近的 {brief_limit} 篇")
        done_items = newest_items(done_items, brief_limit)
    for n, it in enumerate(done_items, start=1):
        it["n"] = n
    # 简报目录（core/output_layout.brief_dir_in）：报告迁移过（有 报告/.layout 标记）放 报告/简报；
    # 没迁移照旧放在库里在用的信息目录下：分层布局 信息/简报，老布局 信息跟进/简报（core/layout.track_dirname）
    brief_dir = output_layout.brief_dir_in(output_dir)
    os.makedirs(brief_dir, exist_ok=True)
    report(log=f"正在生成本批简报（{len(done_items)} 条）……", stage="brief", current=total, total=total)
    prompt = BRIEF_PROMPT.format(
        source_count=len({it["source_name"] for it in done_items}),
        count=len(done_items),
        items=_brief_items_text(done_items),
    )
    try:
        body = pipeline._cached_summarize(
            prompt, llm["backend"], api_key=llm["api_key"], model=brief_model or llm["model"], api_base=llm["api_base"],
            max_tokens=8000, timeout=600, cache_dir=pipeline.llm_cache_dir(brief_dir), stop_flag=stop_flag,
        )
    except pipeline.Stopped:
        result["stopped"] = True
        report(log="收到停止指令，简报没有生成；已处理的条目已经保存")
        return result
    except pipeline.SummarizeError as e:
        result["brief_error"] = str(e)
        body = f"_（简报生成失败：{e}。下面仍列出本批已处理的内容。）_"
        report(log=f"  ⚠️ 简报生成失败：{e}")

    topic, body = split_brief_topic(body)
    now = time.localtime()
    content = render_brief(done_items, body, brief_dir, brief_stamp(now), topic=topic)
    path = _write_brief(brief_dir, time.strftime("%Y%m%d", now), content, topic)
    result["brief_path"] = path
    result["brief_markdown"] = content
    report(log=f"简报已保存：{path}", stage="done", current=total, total=total)
    return result
