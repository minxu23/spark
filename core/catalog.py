"""
从处理记录认出一个内容文件夹里有什么：唯一的一份认法（docs/认法对比.md 末尾「裁定」的 12 条和「补充裁定」的 6 条）。

电脑上的阅读页（书架、文件夹列表、数量）、标签、搜索的分类都用这一份（B7b-2）；手机（Library.swift）以后换成同一套（B7b-3）。

纯规则在 describe 里：输入是普通数据，不碰磁盘、不联网、不调模型、不看本机时区和时钟、不导入 apps/ 下的东西。
同一份输入以后也要喂给手机的对照测试，所以输入输出都能转成 JSON。
- describe：给文件夹名、位置、处理记录（没有是 None）、文件夹里的文件清单、要用到的文件头，认出种类、条目、散文档、未归档。
- parse_header：一篇文件开头一段 → 文件头（标题、第一个「# 」标题、日期候选）。describe 只在两处用文件头：
  没有日期的文章（补充裁定 1）和散文档的标题、日期（补充裁定 4）。
- header_day：文件头里一个日期的写法 → YYYY-MM-DD。
- file_date：文件名开头的日期（第 5 条）。
- is_short：一条是不是简讯（第 6 条）。
- shelf_count：书架上这个文件夹后面写的数（第 7 条、补充裁定 3）：条目数 + 散文档数。
- place / folders：Spark 下哪些文件夹归这里认、各在什么位置。
- inputs / scan：从磁盘上收齐上面这些输入再调 describe（只读：列目录、看文件在不在；文件头只在 describe 问到时读开头一段）。
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal, Optional, Union

from core import doctime, layout
from core import manifest as core_manifest

# 简讯的时长上限（秒）。apps/summit2md/pipeline.py 的 SHORT_VIDEO_SECONDS、tracking.SHORT_VIDEO_SECONDS、
# 手机 EpisodeRunner.shortSeconds 都必须等于它。这里不导入 apps/，所以单写一份，改的时候几处一起改。
SHORT_VIDEO_SECONDS = 180

# 目录规则在 core/layout（两种布局都认：老布局 节目在 Spark/ 下第一层、订阅在 信息跟进/；
# 新布局 节目在 会议/ 播客/ 下、订阅在 信息/）。
TRACK_DIRNAME = layout.LEGACY_TRACK_DIRNAME   # 老名字，留给还按它拼路径的调用方；认目录用 layout.TRACK_DIRNAMES
TRACK_DIRNAMES = layout.TRACK_DIRNAMES
BRIEF_DIRNAME = layout.BRIEF_DIRNAME   # <信息>/简报：订阅位置，只有散文档；不进标签（同 core/track_translate.BRIEF_DIRNAME）
# Spark 下第一层不归这里认的文件夹：剪藏、论文（core/clips.CLIP_DIRS）、随手记（core/jottings.DIRNAME）。
# tests/test_catalog.py 核对一致。
OTHER_TOP_DIRS = layout.OTHER_TOP_DIRS
HEAD_BYTES = 16384      # 读文件头时最多读这么多字符（同阅读页原来的 _file_info）

# 位置：track 是「信息/」「信息跟进/」下直接的订阅文件夹（含简报）；top 是节目文件夹（新布局 会议/X、播客/Y，
# 老布局 Spark 下第一层的文件夹）；topic 是分组大会下面的专题文件夹（不上书架）。
Place = Literal["track", "top", "topic"]

# 一期里文件的角色，也是「主文件」的先后：小结、整理稿、文字记录、文章、英文整理稿
ROLES = ("note", "speech", "transcript", "article", "speech_en")
# 搜索的分类用的名字（同 core/search_index.KINDS 的写法）：这里认出的条目文件按角色给，别的照旧按路径（kind_of）
ROLE_KINDS = {"note": "单集小结", "speech": "整理稿", "speech_en": "整理稿", "transcript": "文字记录", "article": "信息文章"}
_ROW_KEYS = (("note", "note_relative_path"), ("speech", "speech_relative_path"),
             ("transcript", "relative_path"), ("speech_en", "speech_en_relative_path"))
_SUB_DIRS = (core_manifest.NOTES_DIR, core_manifest.SPEECH_DIR, core_manifest.TRANSCRIPTS_DIR)
_PREFIX_RE = re.compile(r"^(\d{3,8})[ _]")
_INLINE_MD_RE = re.compile(r"\*\*|==|`")
_H1_RE = re.compile(r"^# (.+?)\s*$", re.M)
_ISO_DAY_RE = re.compile(r"([0-9]{4})-([0-9]{1,2})-([0-9]{1,2})(?![0-9])")
_CN_DAY_RE = re.compile(r"([0-9]{4})年([0-9]{1,2})月([0-9]{1,2})日")
# 文件头（--- 之间）里当日期用的键，先后就是优先次序：发表、播出、日期、收录
# （合起阅读页原来的两处：文章取 published 再 clipped，别的文档取 播出 / published / date）
_FRONT_DATE_KEYS = ("published", "播出", "date", "clipped")

# 文件头：parse_header 的结果 {title, heading, dates}。title 是 --- 之间的 title；heading 是正文第一个「# 」；
# dates 是日期候选（原样的字符串），先后就是优先次序。
Header = dict
# describe 拿文件头的办法：{相对路径: 文件头}，或者给相对路径、返回文件头（没有返回 None）的函数
Headers = Union[Mapping[str, Header], Callable[[str], Optional[Header]], None]


@dataclass
class Item:
    """书架上的一条：处理记录里的一行。"""
    id: str                     # 条目 id（entries 的键）
    title: str                  # entry.title；没有就用主文件的文件名（去掉编号前缀，下划线换空格）
    kind: str                   # article（文章）或 episode（单集）
    files: dict[str, str]       # 角色 → 相对路径，只含在的文件；角色见 ROLES
    date: str                   # YYYY-MM-DD，没有是空串
    short: bool                 # 简讯
    rank: int                   # 处理顺序，没有是 0
    url: str = ""               # entry.url（只留 http/https 开头的），没有是空串


@dataclass
class Doc:
    """散文档：顶层没登记的一篇（第 9 条、补充裁定 4）。"""
    path: str                   # 相对这个文件夹
    title: str                  # 文件头的 title；没有用正文第一个「# 」；再没有用文件名（去掉编号前缀）
    date: str                   # 文件名开头的日期；没有用文件头的日期；都没有是空串


@dataclass
class Folder:
    """一个文件夹认出来的样子。"""
    kind: str                   # track / series / summit / other（没有处理记录、又不在信息跟进下）
    visible: bool               # 上不上书架
    items: list[Item] = field(default_factory=list)     # 已经排好：见 describe 的「顺序」
    docs: list[Doc] = field(default_factory=list)       # 顶层的散文档，已经排好：见 describe 的「散文档」
    unfiled: list[str] = field(default_factory=list)    # 未归档：notes/ speech/ transcripts/ 下没登记的（按路径排）


def _nfc(path: str) -> str:
    # 处理记录里的写法和磁盘上列出来的写法可能一个是 NFC、一个是 NFD：比较时统一成 NFC
    return unicodedata.normalize("NFC", path)


def _safe(rel: Any) -> bool:
    if not isinstance(rel, str) or not rel or "\x00" in rel or rel.startswith("/"):
        return False
    parts = rel.split("/")
    return all(p and p not in (".", "..") for p in parts)


def _valid_yyyymmdd(digits: str) -> str:
    if not re.fullmatch(r"[0-9]{8}", digits):
        return ""
    try:
        date(int(digits[:4]), int(digits[4:6]), int(digits[6:]))
    except ValueError:
        return ""
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:]}"


def file_date(path: str) -> str:
    """第 5 条：文件名开头 8 位数字是合法日期、后面是非数字或文件名到头，就是这个日期（YYYY-MM-DD）；否则空串。
    path 可以带目录，只看文件名，去掉 .md 再判断。"""
    name = path.rsplit("/", 1)[-1]
    stem = name[:-3] if name.endswith(".md") else name
    m = re.match(r"([0-9]{8})(?![0-9])", stem)
    return _valid_yyyymmdd(m.group(1)) if m else ""


def header_day(raw: Any) -> str:
    """文件头里的一个日期 → YYYY-MM-DD；认不出是空串。认的写法：开头是 2026-09-24（后面可以带时刻），
    开头是 2026年09月24日（后面可以带时刻），或者整个是 8 位数字。只取写着的那天：不换算时区，不看今天是哪天。"""
    s = str(raw or "").strip().strip("\"'").strip()
    if re.fullmatch(r"[0-9]{8}", s):
        return _valid_yyyymmdd(s)
    m = _ISO_DAY_RE.match(s) or _CN_DAY_RE.match(s)
    if not m:
        return ""
    return _valid_yyyymmdd(f"{int(m.group(1)):04d}{int(m.group(2)):02d}{int(m.group(3)):02d}")


def _front_fields(text: str) -> tuple[dict[str, str], str]:
    # 文件头（开头 ---\n 到下一个 \n---\n）：一行一个「键: 值」，值以 " 开头的按 JSON 去引号（同 core/clips.frontmatter）
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}, text
    out: dict[str, str] = {}
    for line in text[4:end].splitlines():
        k, sep, v = line.partition(":")
        if not sep or not k.strip():
            continue
        v = v.strip()
        if v.startswith('"'):
            try:
                got = json.loads(v)
                v = got if isinstance(got, str) else v
            except ValueError:
                pass
        out[k.strip()] = v
    return out, text[end + 5:]


def parse_header(text: str) -> Header:
    """文件开头一段 → {title, heading, dates}。dates 的先后：文件头里的 published、播出、date、clipped，
    再是没有文件头的旧写法里「- 发布时间：」一类的行、「- 收录时间：」一类的行（core/doctime.PUBLISHED_LINE / CAPTURED_LINE）。
    这是阅读页原来给文章（core/clips.load_clips）和别的文档（_file_info）取日期时认的写法，合在一起。"""
    fields, body = _front_fields(text or "")
    m = _H1_RE.search(body)
    dates = [fields[k] for k in _FRONT_DATE_KEYS if fields.get(k)]
    for line_re in (doctime.PUBLISHED_LINE, doctime.CAPTURED_LINE):
        hit = line_re.search(body)
        if hit:
            dates.append(hit.group(1))
    return {"title": fields.get("title", ""), "heading": m.group(1) if m else "", "dates": dates}


def _lookup(headers: Headers) -> Callable[[str], Optional[Header]]:
    if headers is None:
        return lambda _p: None
    if isinstance(headers, Mapping):
        return headers.get
    return headers


def _header_title(h: Optional[Header]) -> str:
    if not isinstance(h, dict):
        return ""
    for k in ("title", "heading"):
        v = h.get(k)
        v = _INLINE_MD_RE.sub("", v).strip() if isinstance(v, str) else ""
        if v:
            return v
    return ""


def _header_date(h: Optional[Header]) -> str:
    dates = h.get("dates") if isinstance(h, dict) else None
    for raw in dates if isinstance(dates, list) else []:
        d = header_day(raw)
        if d:
            return d
    return ""


def is_short(entry: Any) -> bool:
    """第 6 条：简讯是 entry.short 为真；或者没有 source_type、时长大于 0 且不超过 SHORT_VIDEO_SECONDS（按小数比）。
    不分文件夹种类。和 pipeline.is_short_row 同一条。"""
    if not isinstance(entry, dict):
        return False
    if entry.get("short"):
        return True
    if entry.get("source_type"):
        return False
    raw_dur = entry.get("duration")
    if isinstance(raw_dur, bool):
        return False
    try:
        seconds = float(raw_dur or 0)
    except (TypeError, ValueError):
        return False
    return 0 < seconds <= SHORT_VIDEO_SECONDS


def _is_article_row(row: dict) -> bool:
    # 第 11 条：relative_path 是直接放在文件夹里的 .md，又没有整理稿和小结，就是文章
    rp = row.get("relative_path")
    return (isinstance(rp, str) and rp.endswith(".md") and "/" not in rp
            and not row.get("speech_relative_path") and not row.get("note_relative_path"))


def _title_from(path: str) -> str:
    stem = path.rsplit("/", 1)[-1]
    stem = stem[:-3] if stem.endswith(".md") else stem
    return _PREFIX_RE.sub("", stem).replace("_", " ").strip()


def _newest_first(rows: list, day, then) -> list:
    """补充裁定 2 的排法：按 day 从新到旧；day 一样的按 then 从小到大。
    先按 then 排、再按 day 稳定地倒排，免得把整组倒过来（原来标题成了 Z→A 就是整组倒排的结果）。"""
    out = sorted(rows, key=then)
    out.sort(key=day, reverse=True)
    return out


_EP_KEY_RE = re.compile(r"^(\d{3,8})[ _](.+)$")
_AT_RE = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})[T ]([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:[.,][0-9]+)?)?"
                    r"(Z|z|[+-][0-9]{2}(?::?[0-9]{2})?)$")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _ep_key(path: str) -> tuple[str, str]:
    # 会议、播客里排序用的文件名键（同原来阅读页的 _ep_key）：(编号或日期前缀, 去掉标点、转小写的其余部分)
    name = path.rsplit("/", 1)[-1]
    stem = name[:-3] if name.endswith(".md") else name
    m = _EP_KEY_RE.match(stem)
    prefix, rest = (m.group(1), m.group(2)) if m else ("", stem)
    return prefix, re.sub(r"[^\w]+", "", rest.lower())


def _instant_key(entry: dict) -> tuple[bool, float]:
    """会议、播客同一天排先后用的发表时刻：(有没有时刻, 距 1970-01-01T00:00Z 的秒数)。同原来阅读页取 publish_at 的办法
    （core/doctime 里取条目发表时间的那个函数）：只认带时差的写法；写着的那天和 publish_date 对不上时不算。
    按写着的时差算绝对时刻，不看本机时区；不看今天是哪天（原来会丢掉比今天晚两天以上的时刻，这里不丢）。"""
    m = _AT_RE.match(str(entry.get("publish_at") or "").strip().strip('"').strip())
    if not m:
        return (False, 0.0)
    off = m.group(7)
    if off in ("Z", "z"):
        minutes = 0
    else:
        digits = off[1:].replace(":", "")
        if int(digits[2:] or 0) > 59:
            return (False, 0.0)
        minutes = (int(digits[:2]) * 60 + int(digits[2:] or 0)) * (-1 if off[0] == "-" else 1)
    if abs(minutes) > 14 * 60:
        return (False, 0.0)
    try:
        at = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5)),
                      int(m.group(6) or 0), tzinfo=timezone(timedelta(minutes=minutes)))
    except ValueError:
        return (False, 0.0)
    pd = _valid_yyyymmdd(str(entry.get("publish_date") or ""))
    if (pd and pd != at.date().isoformat()) or at.year < 1990:
        return (False, 0.0)
    return (True, (at - _EPOCH).total_seconds())


def describe(name: str, place: Place, manifest: Optional[dict], files: list[str], headers: Headers = None) -> Folder:
    """认出一个文件夹。name 是文件夹名；manifest 是 .manifest.json 的内容，没有这个文件是 None；
    files 是文件夹里在的文件，相对这个文件夹、用 / 分隔（至少要有顶层的、notes/ speech/ transcripts/ 下的、
    处理记录里写着的那些）。headers 是要用到的文件头（parse_header 的结果）：{相对路径: 文件头}，
    或者给相对路径、返回文件头的函数；不给就当所有文件都没有文件头。只在两处问文件头：
    没有日期的文章（补充裁定 1）和散文档（补充裁定 4）。别的条目只看名字和处理记录。

    种类：place 是 track 就是 track；否则没有处理记录是 other；content_type 是 series 是 series；其余（含没写）是 summit。

    哪些行成为条目：
    - 第 1 条：ok 不是 true 的行不列，文件在也不列。
    - 第 8 条：deleted 为 true 的行不列，ok、文件都不看。
    - 第 2 条：ok 为 true，但写着的文件一个都不在，不列。只有一部分在的照列，files 里只放在的那几个。
    - 第 4 条：speech_en_relative_path 的英文整理稿并进同一条（角色 speech_en）。
    - 第 11 条：只在 track 文件夹里按行分文章和单集：relative_path 是顶层 .md、没有整理稿和小结的是文章（角色 article）；
      其余是单集，relative_path 是文字记录（角色 transcript）。series、summit、other 里每一行都是单集。
    - 同一个文件被前面的行占了，后面的行不再带它。
    - 路径是绝对路径或含 .. 的，当作不在。

    日期：entry.publish_date 是 8 位数字就用它；否则看主文件的文件名（第 5 条，file_date）。
    文章两样都没有时，用文件头的日期（补充裁定 1，同阅读页原来的做法）；单集不看文件头。
    简讯：is_short（第 6 条）。

    顺序：有日期的按日期新到旧，没有日期的排在最后。同一天里按文件夹种类分两种（都跟本机时区无关）：
    - 信息跟进（track，补充裁定 2）：后处理的在前（rank 大的在前），再按标题从 A 到 Z（再按 id）；不看 publish_at。
      没有日期的按主文件的文件名、再按 id。
    - 会议、播客和别的（series、summit、other）：照原来的阅读页（cf5917f 的 _episodes）一点不改：
      有发表时刻（publish_at，带时差、和 publish_date 同一天）的排在只有日期的前面，时刻晚的在前；
      再按 rank 大的在前、标题 Z→A、主文件名的键（_ep_key）大的在前。没有日期的按主文件名的键从小到大。

    未归档（第 3 条）：notes/、speech/、transcripts/ 下直接的 .md，处理记录里任何一行都没写到的。
    「任何一行」包括 ok 不是 true 的行和删掉的行（deleted_path 也算写到）——不然没成功的行的文件会从「未归档」冒出来，
    第 1 条就白定了。未归档只放进 unfiled，不当成条目。

    散文档（第 9 条）：文件夹顶层的 .md，任何一行都没写到（同上，含没成功的、删掉的），
    也不是总览页（<文件夹名>.md、旧的 README.md），点开头的不算。所有种类都列，放进 docs。
    每篇的标题、日期按补充裁定 4：标题取文件头的 title，没有取正文第一个「# 」，再没有取文件名（去掉编号前缀）；
    日期取文件名开头的日期，没有取文件头的日期。排法同条目、只是没有 rank：有日期的新到旧，同一天按标题、再按路径；
    没日期的按路径，排在后面。

    上不上书架只有一条规则，不管有没有处理记录、有没有合格的行：有条目、散文档、未归档任何一样就上；
    只有总览页（或什么都没有）就不上。topic（分组大会的专题文件夹）永远不上，条目照样认出来，给直接打开这个文件夹时用。
    所以第 10 条：没有处理记录或处理记录是空的文件夹，只有总览页的不上；有别的文档就上，数法和别的文件夹一样（shelf_count）。
    有处理记录但没有一行合格、另有散文档的，也上。

    第 12 条：保持现状，不在这里处理。分组大会的一场同时记在大会文件夹（路径是 <专题>/speech/…）
    和专题文件夹两份处理记录里；书架只在大会下列它（专题文件夹 visible 为假），标签页的来源仍写专题名。
    """
    entries = manifest.get("entries") if isinstance(manifest, dict) else None
    rows = entries if isinstance(entries, dict) else {}
    if place == "track":
        kind = "track"
    elif not isinstance(manifest, dict):
        kind = "other" if manifest is None else "summit"
    elif manifest.get("content_type") == "series":
        kind = "series"
    else:
        kind = "summit"

    header = _lookup(headers)
    present = {_nfc(p) for p in files if isinstance(p, str)}
    referenced: set[str] = set()
    claimed: set[str] = set()
    dated: list[Item] = []
    dated_keys: dict[int, tuple] = {}
    undated: list[tuple[tuple, Item]] = []
    for key, row in rows.items():
        if not isinstance(row, dict):
            continue
        for rk in (*core_manifest.PATH_KEYS, "deleted_path"):
            if _safe(row.get(rk)):
                referenced.add(_nfc(row[rk]))
        if row.get("deleted") is True:
            continue
        if row.get("ok") is not True:
            continue
        article = kind == "track" and _is_article_row(row)
        wanted = [("article", row["relative_path"])] if article else \
            [(role, row.get(rk)) for role, rk in _ROW_KEYS]
        got: dict[str, str] = {}
        for role, rel in wanted:
            if _safe(rel) and _nfc(rel) in present and _nfc(rel) not in claimed:
                got[role] = rel
                claimed.add(_nfc(rel))
        if not got:
            continue
        main = next(got[r] for r in ROLES if r in got)
        entry = row.get("entry") if isinstance(row.get("entry"), dict) else {}
        pd = str(entry.get("publish_date") or "")
        day = _valid_yyyymmdd(pd) or file_date(main)
        if not day and article:
            day = _header_date(header(main))
        title = entry.get("title") if isinstance(entry.get("title"), str) else ""
        rank = row.get("rank") if isinstance(row.get("rank"), int) and not isinstance(row.get("rank"), bool) else 0
        url = entry.get("url") if isinstance(entry.get("url"), str) else ""
        item = Item(id=str(key), title=title.strip() or _title_from(main),
                    kind="article" if article else "episode",
                    files={r: got[r] for r in ROLES if r in got}, date=day, short=is_short(entry), rank=rank,
                    url=url if re.match(r"https?://", url) else "")
        if day:
            dated.append(item)
            dated_keys[id(item)] = (day, *_instant_key(entry), rank, title, _ep_key(main))
        else:
            undated.append((_ep_key(main) if kind != "track" else (main.rsplit("/", 1)[-1], item.id), item))
    if kind == "track":
        dated = _newest_first(dated, lambda i: (i.date, i.rank), lambda i: (i.title, i.id))
    else:   # 会议、播客：同一天的先后照原来的阅读页（见 describe 的「顺序」）
        dated.sort(key=lambda i: dated_keys[id(i)], reverse=True)
    undated.sort(key=lambda p: p[0])

    homes = {_nfc(f"{name}.md"), "README.md"}
    docs, unfiled = [], []
    for p in files:
        if not isinstance(p, str) or not p.endswith(".md") or _nfc(p) in referenced:
            continue
        parts = p.split("/")
        if parts[-1].startswith("."):
            continue
        if len(parts) == 1 and _nfc(p) not in homes:
            docs.append(p)
        elif len(parts) == 2 and parts[0] in _SUB_DIRS:
            unfiled.append(p)
    items = dated + [i for _, i in undated]
    loose = []
    for p in sorted(set(docs)):
        h = header(p)
        loose.append(Doc(path=p, title=_header_title(h) or _title_from(p), date=file_date(p) or _header_date(h)))
    loose = (_newest_first([d for d in loose if d.date], lambda d: d.date, lambda d: (d.title, d.path))
             + [d for d in loose if not d.date])
    visible = place != "topic" and bool(items or loose or unfiled)
    return Folder(kind=kind, visible=visible, items=items, docs=loose, unfiled=sorted(set(unfiled)))


def shelf_count(folder: Folder) -> int:
    """第 7 条、补充裁定 3：书架上写的数 = 点进去看到的行数 = 条目数 + 散文档数（用户 2026-11-30 确认）。
    未归档单独一栏，不算进来；只有未归档的文件夹数是 0，但照样上书架（见 describe 的「上不上书架」）。
    数后面的单位（期、个议题、篇）由调用方按文件夹种类写。"""
    return len(folder.items) + len(folder.docs)


def _rel_parts(folder: str, spark_root: str) -> list[str]:
    rel = os.path.relpath(os.path.realpath(folder), os.path.realpath(spark_root)).replace(os.sep, "/")
    return rel.split("/")


def _show_depth(parts: list[str]) -> int:
    """节目文件夹在第几层：会议/、播客/ 下是 2，老位置是 1。"""
    return 2 if parts[0] in layout.CONTAINERS else 1


def _place(folder: str, spark_root: str) -> Place:
    parts = _rel_parts(folder, spark_root)
    if len(parts) == 2 and parts[0] in TRACK_DIRNAMES:
        return "track"
    return "top" if len(parts) == _show_depth(parts) else "topic"


def place(folder: str, spark_root: str) -> Optional[Place]:
    """这个目录归不归这里认；归的话在什么位置，不归是 None。归这里认的：
    节目文件夹（新布局 会议/、播客/ 下直接的文件夹；老布局 Spark 下第一层的文件夹，不含剪藏、论文、随手记、
    信息、信息跟进、会议、播客本身）；信息、信息跟进下直接的文件夹（含简报）；
    节目文件夹下面更深、自己有处理记录的文件夹（分组大会的专题）。
    点开头的、跑出 Spark 的不归。别的目录（notes/ 这样的子目录、没有处理记录的深层目录，比如「旧版产物」）不归。"""
    parts = _rel_parts(folder, spark_root)
    if parts[0] in ("", ".", "..") or any(p.startswith(".") for p in parts) or not os.path.isdir(folder):
        return None
    if parts[0] in TRACK_DIRNAMES:
        return "track" if len(parts) == 2 else None
    if parts[0] in OTHER_TOP_DIRS:
        return None
    depth = _show_depth(parts)
    if len(parts) < depth:
        return None   # 容器本身（会议/、播客/）
    if len(parts) == depth:
        return "top"
    return "topic" if os.path.isfile(core_manifest.path(folder)) else None


def folders(spark_root: str) -> Iterator[tuple[str, Place]]:
    """Spark 下归这里认的文件夹：(相对 Spark 的路径, 位置)，按路径排。规则见 place。只读，只列目录。"""
    out: list[tuple[str, Place]] = []

    def subdirs(d: str) -> list[str]:
        try:
            return sorted(n for n in os.listdir(d) if not n.startswith(".") and os.path.isdir(os.path.join(d, n)))
        except OSError:
            return []

    manifest_name = os.path.basename(core_manifest.path(spark_root))

    def show(rel: str) -> None:
        full = os.path.join(spark_root, *rel.split("/"))
        out.append((rel, "top"))
        for dirpath, dirnames, filenames in os.walk(full):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            if dirpath != full and manifest_name in filenames:
                out.append((os.path.relpath(dirpath, spark_root).replace(os.sep, "/"), "topic"))

    for top in subdirs(spark_root):
        full = os.path.join(spark_root, top)
        if top in TRACK_DIRNAMES:
            out += [(f"{top}/{sub}", "track") for sub in subdirs(full)]
            continue
        if top in OTHER_TOP_DIRS:
            continue
        if top in layout.CONTAINERS:
            for sub in subdirs(full):
                show(f"{top}/{sub}")
            continue
        show(top)
    yield from sorted(out)


def read_head(path: str) -> str:
    """文件开头一段（HEAD_BYTES 个字符以内，按 UTF-8 读，坏字节换掉）；读不出是空串。"""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(HEAD_BYTES)
    except OSError:
        return ""


def inputs(folder: str, spark_root: str, *, broken_ok: bool = False) -> tuple[str, Place, Optional[dict], list[str]]:
    """从磁盘收齐 describe 的前四个输入：(文件夹名, 位置, 处理记录, 文件清单)。只读，不读 .md 的内容。
    收的文件：顶层的文件，notes/ speech/ transcripts/ 下直接的文件，处理记录里写着、真在、而且没有跑出这个文件夹的文件。
    处理记录读不出来时照 core/manifest.load 抛 ManifestCorrupt；broken_ok 为真时当没有处理记录。"""
    data: Optional[dict] = None
    if os.path.exists(core_manifest.path(folder)):
        try:
            data = core_manifest.load(folder)
        except core_manifest.ManifestCorrupt:
            if not broken_ok:
                raise
    root = os.path.realpath(folder)
    found: set[str] = set()

    def listed(sub: str) -> None:
        d = os.path.join(folder, sub) if sub else folder
        try:
            names = os.listdir(d)
        except OSError:
            return
        for n in names:
            p = os.path.realpath(os.path.join(d, n))
            if (p == root or p.startswith(root + os.sep)) and os.path.isfile(p):
                found.add(f"{sub}/{n}" if sub else n)

    listed("")
    for sub in _SUB_DIRS:
        listed(sub)
    for row in ((data or {}).get("entries") or {}).values():
        if not isinstance(row, dict):
            continue
        for rk in core_manifest.PATH_KEYS:
            rel = row.get(rk)
            if not _safe(rel):
                continue
            p = os.path.realpath(os.path.join(folder, rel))
            if (p == root or p.startswith(root + os.sep)) and os.path.isfile(p):
                found.add(rel)
    return os.path.basename(os.path.normpath(folder)), _place(folder, spark_root), data, sorted(found)


def scan(folder: str, spark_root: str, *, head: Callable[[str], str] = read_head, broken_ok: bool = False) -> Folder:
    """从磁盘认一个文件夹：spark_root 是笔记库里的 Spark 目录，用来判断位置。只读。
    文件清单见 inputs。文件头只在 describe 问到时才读（没有日期的文章、散文档）：head 给绝对路径、返回文件开头一段，
    调用方可以换成带缓存的。处理记录读不出来时抛 ManifestCorrupt（broken_ok 为真时当没有处理记录）。"""
    name, where, data, files = inputs(folder, spark_root, broken_ok=broken_ok)
    return describe(name, where, data, files, lambda rel: parse_header(head(os.path.join(folder, rel))))
