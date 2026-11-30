"""
从处理记录认出一个内容文件夹里有什么：唯一的一份认法（docs/认法对比.md 末尾「裁定」的 12 条）。

现在阅读页、标签、搜索、手机各有一份认法，互相不一致。这个模块写下用户裁定后的那一份，
以后四处都换成它（这一批还没有换，见 docs/处理记录格式.md「怎么从处理记录认出内容」）。

纯规则在 describe 里：输入是普通数据，不碰磁盘、不读文件内容、不联网、不调模型、不导入 apps/ 下的东西。
同一份输入以后也要喂给手机（Library.swift）的对照测试，所以输入输出都能转成 JSON。
- describe：给文件夹名、位置、处理记录（没有是 None）、文件夹里的文件清单，认出种类、条目、散文档、未归档。
- file_date：文件名开头的日期（第 5 条）。
- is_short：一条是不是简讯（第 6 条）。
- shelf_count：书架上这个文件夹后面写的数（第 7 条）：条目数 + 散文档数。
- scan：从磁盘上收齐上面这些输入再调 describe（只读：列目录、看文件在不在，不读文件内容）。
"""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal, Optional

from core import doctime
from core import manifest as core_manifest

# 简讯的时长上限（秒）。apps/summit2md/pipeline.py 的 SHORT_VIDEO_SECONDS、tracking.SHORT_VIDEO_SECONDS、
# 手机 EpisodeRunner.shortSeconds 都必须等于它。这里不导入 apps/，所以单写一份，改的时候几处一起改。
SHORT_VIDEO_SECONDS = 180

TRACK_DIRNAME = "信息跟进"

# 位置：track 是「信息跟进/」下直接的订阅文件夹（含简报）；top 是 Spark 下第一层的文件夹；
# topic 是分组大会下面的专题文件夹（不上书架）。
Place = Literal["track", "top", "topic"]

# 一期里文件的角色，也是「主文件」的先后：小结、整理稿、文字记录、文章、英文整理稿
ROLES = ("note", "speech", "transcript", "article", "speech_en")
_ROW_KEYS = (("note", "note_relative_path"), ("speech", "speech_relative_path"),
             ("transcript", "relative_path"), ("speech_en", "speech_en_relative_path"))
_SUB_DIRS = (core_manifest.NOTES_DIR, core_manifest.SPEECH_DIR, core_manifest.TRANSCRIPTS_DIR)
_PREFIX_RE = re.compile(r"^(\d{3,8})[ _]")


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


@dataclass
class Folder:
    """一个文件夹认出来的样子。"""
    kind: str                   # track / series / summit / other（没有处理记录、又不在信息跟进下）
    visible: bool               # 上不上书架
    items: list[Item] = field(default_factory=list)     # 已经排好：有日期的新的在前，没日期的按主文件名
    docs: list[str] = field(default_factory=list)       # 顶层的散文档（相对路径，按名字排）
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
    # 第 11 条：relative_path 是直接放在文件夹里的 .md，又没有整理稿和小结，就是文章（同阅读页 _is_article_row）
    rp = row.get("relative_path")
    return (isinstance(rp, str) and rp.endswith(".md") and "/" not in rp
            and not row.get("speech_relative_path") and not row.get("note_relative_path"))


def _title_from(path: str) -> str:
    stem = path.rsplit("/", 1)[-1]
    stem = stem[:-3] if stem.endswith(".md") else stem
    return _PREFIX_RE.sub("", stem).replace("_", " ").strip()


def _publish_ts(entry: dict) -> float:
    when = doctime.entry_published(entry)
    return when.timestamp() if isinstance(when, datetime) else 0.0


def describe(name: str, place: Place, manifest: Optional[dict], files: list[str]) -> Folder:
    """认出一个文件夹。name 是文件夹名；manifest 是 .manifest.json 的内容，没有这个文件是 None；
    files 是文件夹里在的文件，相对这个文件夹、用 / 分隔（至少要有顶层的、notes/ speech/ transcripts/ 下的、
    处理记录里写着的那些）。只看名字和处理记录，不读文件内容。

    种类：place 是 track 就是 track；否则没有处理记录是 other；content_type 是 series 是 series；其余（含没写）是 summit。

    哪些行成为条目：
    - 第 1 条：ok 不是 true 的行不列，文件在也不列。
    - 第 8 条：deleted 为 true 的行不列，ok、文件都不看。
    - 第 2 条：ok 为 true，但写着的文件一个都不在，不列。只有一部分在的照列，files 里只放在的那几个（同阅读页现在的做法）。
    - 第 4 条：speech_en_relative_path 的英文整理稿并进同一条（角色 speech_en）。
    - 第 11 条：只在 track 文件夹里按行分文章和单集：relative_path 是顶层 .md、没有整理稿和小结的是文章（角色 article）；
      其余是单集，relative_path 是文字记录（角色 transcript）。series、summit、other 里每一行都是单集。
    - 同一个文件被前面的行占了，后面的行不再带它（同阅读页）。
    - 路径是绝对路径或含 .. 的，当作不在。

    日期：entry.publish_date 是 8 位数字就用它；否则看主文件的文件名（第 5 条，file_date）。
    简讯：is_short（第 6 条）。

    未归档（第 3 条）：notes/、speech/、transcripts/ 下直接的 .md，处理记录里任何一行都没写到的。
    「任何一行」包括 ok 不是 true 的行和删掉的行（deleted_path 也算写到）——不然没成功的行的文件会从「未归档」冒出来，
    第 1 条就白定了。未归档只放进 unfiled，不当成条目。

    散文档（第 9 条）：文件夹顶层的 .md，任何一行都没写到（同上，含没成功的、删掉的），
    也不是总览页（<文件夹名>.md、旧的 README.md），点开头的不算。所有种类都列，放进 docs。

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

    present = {_nfc(p) for p in files if isinstance(p, str)}
    referenced: set[str] = set()
    claimed: set[str] = set()
    dated: list[tuple[tuple, Item]] = []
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
        title = entry.get("title") if isinstance(entry.get("title"), str) else ""
        rank = row.get("rank") if isinstance(row.get("rank"), int) and not isinstance(row.get("rank"), bool) else 0
        item = Item(id=str(key), title=title.strip() or _title_from(main),
                    kind="article" if article else "episode",
                    files={r: got[r] for r in ROLES if r in got}, date=day, short=is_short(entry), rank=rank)
        if day:
            at = _publish_ts(entry)
            dated.append(((day, at > 0, at, rank, item.title, item.id), item))
        else:
            undated.append(((main.rsplit("/", 1)[-1], item.id), item))
    dated.sort(key=lambda p: p[0], reverse=True)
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
    items = [i for _, i in dated] + [i for _, i in undated]
    visible = place != "topic" and bool(items or docs or unfiled)
    return Folder(kind=kind, visible=visible, items=items, docs=sorted(set(docs)), unfiled=sorted(set(unfiled)))


def shelf_count(folder: Folder) -> int:
    """第 7 条：书架上写的数 = 点进去看到的行数 = 条目数 + 散文档数（用户 2026-11-30 确认）。
    未归档单独一栏，不算进来；只有未归档的文件夹数是 0，但照样上书架（见 describe 的「上不上书架」）。"""
    return len(folder.items) + len(folder.docs)


def _place(folder: str, spark_root: str) -> Place:
    rel = os.path.relpath(os.path.realpath(folder), os.path.realpath(spark_root)).replace(os.sep, "/")
    parts = rel.split("/")
    if len(parts) == 2 and parts[0] == TRACK_DIRNAME:
        return "track"
    return "top" if len(parts) == 1 else "topic"


def scan(folder: str, spark_root: str) -> Folder:
    """从磁盘认一个文件夹：spark_root 是笔记库里的 Spark 目录，用来判断位置。只读。
    收的文件：顶层的文件，notes/ speech/ transcripts/ 下直接的文件，处理记录里写着、真在、而且没有跑出这个文件夹的文件。
    处理记录读不出来时照 core/manifest.load 抛 ManifestCorrupt，由调用方决定怎么办。"""
    data: Optional[dict] = None
    if os.path.exists(core_manifest.path(folder)):
        data = core_manifest.load(folder)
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
    return describe(os.path.basename(os.path.normpath(folder)), _place(folder, spark_root), data, sorted(found))
