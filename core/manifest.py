"""
处理记录（每个节目 / 会议 / 信息订阅文件夹里的 .manifest.json）：格式的定义，和唯一的读、写入口。

这个文件夹里处理过哪些条目、每条对应哪些文件、小结是什么，都记在这里。电脑上的流水线、阅读页、标签、
复盘、同步，还有手机（apps/mobile-ios/Spark/Library.swift 等）都读它；格式的说明见 docs/处理记录格式.md。

这个模块只管格式和读写：不调模型、不联网、不导入 apps/ 下的东西。
- load：读。文件不在是空记录；读不出来抛 ManifestCorrupt（当成空记录的话，已经处理过的会全部重做一遍）。
- save：写。拿着这个文件夹的锁，接上磁盘上手动填的会议时间和删除标记（deleted 行），再原子写。
- manifest_lock：读改写一份处理记录时拿着。同一进程里的线程用 RLock，不同进程（补日期的工具）用 Spark 设置目录
  （core/settings.settings_path() 所在目录，一般是 ~/.spark）下 locks/ 里的 flock 文件——不放进笔记库，免得被同步到手机；
  不放系统临时目录，Mac App、终端、沙盒里的终端拿到的临时目录可能不一样，系统还会清掉旧文件。
- problems：检查一份记录哪里不合定义。只报告，不修改。
- new_row、next_rank：建一行、算下一条的编号。电脑上新建的行都走这两个。
- wait_settings、awaiting_transcription：「等转写」的行（WAIT_KEY）怎么记、怎么认。
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import threading
import time
import unicodedata
from typing import Any, Iterable, Iterator, Optional, TypedDict

from core import atomic

NAME = ".manifest.json"

# 节目 / 会议文件夹里放单集文件的三个子目录（信息订阅的文章直接放在订阅文件夹里，不分子目录）
NOTES_DIR = "notes"                # 单集小结
SPEECH_DIR = "speech"              # 整理稿
TRANSCRIPTS_DIR = "transcripts"    # 文字记录


# ---------------------------------------------------------------- 格式

class Summary(TypedDict, total=False):
    """一条内容的小结。"""
    tldr: str               # 一句话
    body: str               # 正文（Markdown 列表）
    guests: list[str]       # 嘉宾（播客）
    topics: list[str]       # 归到的主题
    tags: list[str]


class Entry(TypedDict, total=False):
    """条目本身：从来源（播放列表、RSS、网页）取到的信息。只有 id 一定有。"""
    id: str                         # 来源给的 id（YouTube 视频 id、RSS 的 guid 等）；也是 entries 里的键
    title: str
    url: str
    duration: int                   # 秒；文章是 0
    is_raw_session: bool            # 整场直播的原始录像（不是剪好的单场）
    source_type: Optional[str]      # rss / substack / wechat / article …；YouTube 视频是 None 或没有
    publish_date: Optional[str]     # 发表那天，YYYYMMDD（写的那台电脑的本地日期）
    publish_at: str                 # 发表的时刻，ISO 带时差（core/doctime.py）；老记录没有
    captured_at: str                # 收录的时刻，ISO 带时差；老记录没有
    publish_guessed: bool           # 发表日期是猜的（手机上按处理那天记的）
    session_date: str               # 会议：议程上这一场是哪天开的，YYYY-MM-DD（会场当地日期）
    session_type: str               # 会议：这一场的类型（apps/summit2md/session_types.py）
    session_type_override: Optional[str]
    agenda_meta: Optional[dict]     # 会议：官网议程上这一场的信息
    sub_kind: Optional[str]         # 字幕来源：manual / auto / asr
    categories: list[str]           # 信息：网站列表页给的分类
    body_url: str                   # 信息：正文实际取自哪一页（原文页只是封面或跳转页时）
    short: bool                     # 播客：频道里的短视频（简讯）
    collection: dict                # 会议：整理会议目录后写入，这条属于哪个大会的哪个专题 {conference_title, group_title, source_url, group_folder}
    agenda_track_id: str            # 会议：整理会议目录后写入，官网议程里所属分组的 id（recording_organizer 从目录条目整份拷入）
    speakers: Any                   # 会议：官网目录给的演讲人，只在整理会议目录拷入的行里见到；类型含义未核实
    slides: Any                     # 会议：官网目录给的幻灯片链接，只在整理会议目录拷入的行里见到；含义未核实
    index: int                      # 会议：官网目录里的序号，只在整理会议目录拷入的行里见到；含义未核实
    stage: str                      # 会议：舞台（timeline_content 来源），只在整理会议目录拷入的行里见到；含义未核实
    time: str                       # 会议：场次时间的原文（timeline_content 来源），只在整理会议目录拷入的行里见到；含义未核实
    agenda_title: str               # 会议：官网议程上这一场的标题；真实笔记库里有（Agentic AI Summit 2026 及其专题文件夹）；写入处含义未核实，agenda_meta 里也有同名项
    want_summary: bool              # 播客、信息：为假就不生成小结（tracking.find_new 给短视频标假）；整份条目存进记录时带进来
    summary_group_folder: str       # 会议：recording_batch 写的分组文件夹名；是否会存进处理记录含义未核实


class Row(TypedDict, total=False):
    """entries 里的一行：一条内容处理成了什么。"""
    rank: int                               # 处理顺序，从 1 起；会议和旧节目的文件名用它做编号前缀
    entry: Entry
    ok: bool                                # 处理成了、文件在
    error: Optional[str]                    # 没成的原因
    relative_path: Optional[str]            # 节目 / 会议：文字记录；信息：文章本身。相对这个文件夹
    speech_relative_path: Optional[str]     # 整理稿
    speech_en_relative_path: Optional[str]  # 英文整理稿（中英分开两份时）
    speech_lang_mode: Optional[str]         # 整理稿的语言方式：bilingual / original / separate …
    note_relative_path: str                 # 单集小结（notes/ 下）
    summary: Optional[Summary]
    truncated: bool                         # 原文太长，小结只看了前面一部分
    updated_at: str                         # 这一行最后一次写的时刻，本地时间，不带时差
    last_error: str                         # 信息：以前成功过、后来再处理失败的原因（原记录不动）
    blocked_count: int                      # 信息：被网站拦了几次
    speech_checked_complete: float  # 播客：人工核对过整理稿完整时记下的覆盖率，以后不再算截断（apps/summit2md/redo_speech.py）
    no_content: bool                        # 没有可处理的内容，以后不再列出来
    awaiting_transcription: dict            # 没有字幕、等转写批次：这一条的设置（WAIT_SETTING_KEYS），这时 ok 是假
    deleted: bool                           # 信息：文章被删掉了（移进了废纸篓）；这时 ok 是假、no_content 是真（core/feed_ledger.py）
    deleted_path: str                       # 信息：删掉的文章原来的 relative_path，放回原处时挪回去


class Manifest(TypedDict, total=False):
    """一个文件夹的处理记录。只有 entries 一定有。"""
    entries: dict[str, Row]                 # 条目 id → 行
    content_type: str                       # summit（会议）/ series（播客）；信息订阅、老记录没有
    source_url: str                         # 播放列表 / 频道 / 订阅源的链接
    host_name: str                          # 播客主持人
    overall_summary: str                    # 节目 / 会议总结的正文
    summary_merged_ids: list[str]           # 总结里已经并进去的条目
    topic_groups: dict[str, list[str]]      # 主题 → 条目 id
    custom_topic_labels: Any
    topic_plan: list[dict]                  # 输出计划里的主题（apps/summit2md/output_plan.py）
    topic_plan_applied: Any
    event_dates: dict                       # 会议时间 {start, end, source}（core/summit_dates.py）
    collection: dict                        # 这个文件夹是某个大会目录下的一个专题
    queued_ids: list[str]                   # 选中了还没做完的条目


TOP_KEYS = frozenset(Manifest.__annotations__)
ROW_KEYS = frozenset(Row.__annotations__)
ENTRY_KEYS = frozenset(Entry.__annotations__)
PATH_KEYS = ("relative_path", "speech_relative_path", "speech_en_relative_path", "note_relative_path")


# ---------------------------------------------------------------- 等转写（docs/电脑端演进方案.md 决定 12）

WAIT_KEY = "awaiting_transcription"
WAIT_ERROR = "没有字幕，等转写"
# 等转写的行上记的这一条自己的设置；主持人、主题计划、分组、内容类型在顶层，模型和钥匙用转写批次开始时的设置
WAIT_SETTING_KEYS = ("do_summary", "do_speech_script", "speech_lang_mode", "summary_length",
                     "lang_prefs", "do_speaker_label")


def wait_settings(*, do_summary: bool, do_speech_script: bool, speech_lang_mode: str,
                  summary_length: str, lang_prefs: Iterable[str], do_speaker_label: bool) -> dict:
    """等转写的行上 WAIT_KEY 的值。字段顺序固定。"""
    return {"do_summary": bool(do_summary), "do_speech_script": bool(do_speech_script),
            "speech_lang_mode": speech_lang_mode or "", "summary_length": summary_length or "",
            "lang_prefs": [str(p) for p in lang_prefs], "do_speaker_label": bool(do_speaker_label)}


def awaiting_transcription(row: object) -> bool:
    """这一行在等转写：ok 不是真，且带着 WAIT_KEY（对象）。"""
    return isinstance(row, dict) and row.get("ok") is not True and isinstance(row.get(WAIT_KEY), dict)


# ---------------------------------------------------------------- 建行

class _Absent:
    """new_row 的默认值：这一项不写进行里。和传 None（写成 null）分开。"""

    def __repr__(self) -> str:
        return "ABSENT"


ABSENT: Any = _Absent()


def next_rank(rows: Iterable[dict], reserved: Iterable[int] = ()) -> int:
    """下一条的编号：rows 里最大的 rank（没有这一项的当 0）和 reserved 里最大的，再加一；都没有时是 1。
    rank 写成 None 的行照原样让 max 抛 TypeError，这里不兜。"""
    return max([r.get("rank", 0) for r in rows] + list(reserved), default=0) + 1


def new_row(*, rank: Any, entry: Any, ok: Any,
            error: Any = ABSENT, relative_path: Any = ABSENT, speech_relative_path: Any = ABSENT,
            speech_en_relative_path: Any = ABSENT, speech_lang_mode: Any = ABSENT,
            summary: Any = ABSENT, truncated: Any = ABSENT, **extra: Any) -> Row:
    """建一行。字段顺序固定：rank、entry、ok、error、relative_path、speech_relative_path、
    speech_en_relative_path、speech_lang_mode、summary、truncated、updated_at，再接 extra（按传入的顺序）。
    没传的项（默认 ABSENT）不写；传 None 就写成 null。entry 原样放进去，不拷贝、不筛字段。
    updated_at 是现在的本地时间，不带时差。"""
    row: dict = {"rank": rank, "entry": entry, "ok": ok}
    for key, value in (("error", error), ("relative_path", relative_path),
                       ("speech_relative_path", speech_relative_path),
                       ("speech_en_relative_path", speech_en_relative_path),
                       ("speech_lang_mode", speech_lang_mode), ("summary", summary), ("truncated", truncated)):
        if value is not ABSENT:
            row[key] = value
    row["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    row.update(extra)
    return row  # type: ignore[return-value]


class ManifestCorrupt(RuntimeError):
    pass


def path(folder: str) -> str:
    return os.path.join(folder, NAME)


# ---------------------------------------------------------------- 锁

class _PathLock:
    def __init__(self) -> None:
        self.rlock = threading.RLock()
        self.depth = 0
        self.fd: Optional[int] = None


_LOCKS: dict[str, _PathLock] = {}
_LOCKS_GUARD = threading.Lock()


def lock_dir() -> str:
    """锁文件放在 Spark 设置目录下的 locks/（跟 settings.json 一起；测试里设置文件指到临时目录，锁也跟着去）。"""
    from core import settings as core_settings
    return os.path.join(os.path.dirname(core_settings.settings_path()), "locks")


def lock_key(folder: str) -> str:
    """同一个文件夹不管怎么写路径都是同一把锁：真实路径，NFC 规范化，大小写折叠（macOS 文件系统不分大小写）。"""
    return unicodedata.normalize("NFC", os.path.realpath(folder)).casefold()


def _lock_file(key: str) -> str:
    folder = lock_dir()
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, hashlib.sha1(key.encode("utf-8")).hexdigest() + ".lock")


@contextlib.contextmanager
def manifest_lock(folder: str) -> Iterator[None]:
    """读改写一个文件夹的 .manifest.json 时拿着：同一线程可以嵌套。"""
    key = lock_key(folder)
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(key, _PathLock())
    with lock.rlock:
        if lock.depth == 0:
            fd = os.open(_lock_file(key), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError:
                os.close(fd)
                raise
            lock.fd = fd
        lock.depth += 1
        try:
            yield
        finally:
            lock.depth -= 1
            if lock.depth == 0 and lock.fd is not None:
                try:
                    fcntl.flock(lock.fd, fcntl.LOCK_UN)
                finally:
                    os.close(lock.fd)
                    lock.fd = None


# ---------------------------------------------------------------- 读

def load(folder: str) -> dict:
    """读这个文件夹的处理记录（跨多次运行持久化），用于续跑/跳过已完成/重试失败项。

    文件不存在 = 还没处理过，返回空记录；文件存在但读不出来就报错——当成空记录的
    话，下一次运行会把已经生成过的全部内容重新处理一遍，还会冲掉已有的总结。
    """
    p = path(folder)
    if not os.path.exists(p):
        return {"entries": {}}
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise ManifestCorrupt(
            f"处理记录文件读不出来：{p}（{e}）。为了不把已处理的内容当成新的重新生成，"
            f"已停止；可以从备份恢复这个文件，或者确认不需要后删掉它再重试。"
        ) from e
    if not (isinstance(data, dict) and isinstance(data.get("entries"), dict)):
        raise ManifestCorrupt(f"处理记录文件格式不对：{p}。可以从备份恢复，或者确认不需要后删掉它再重试。")
    return data


# ---------------------------------------------------------------- 写

def _disk_event_dates(p: str) -> tuple[bool, object]:
    """(读到了没有, 磁盘上的 event_dates 原样)。文件不在、读不出来返回 (False, None)。"""
    try:
        with open(p, "rb") as f:
            raw = f.read()
    except OSError:
        return False, None
    if b"event_dates" not in raw:
        return True, None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False, None
    return True, (data.get("event_dates") if isinstance(data, dict) else None)


def _is_manual(value: object) -> bool:
    return isinstance(value, dict) and value.get("source") == "manual"


def adopt_disk_event_dates(folder: str, manifest: dict) -> None:
    """存之前（拿着锁）：手动填的会议时间以磁盘上的为准，改进内存里这份（以后再存也一致）。"""
    ok, disk = _disk_event_dates(path(folder))
    if not ok:
        return
    mem = manifest.get("event_dates")
    if _is_manual(disk):
        if mem != disk:
            manifest["event_dates"] = disk
    elif _is_manual(mem):
        if disk is None:
            manifest.pop("event_dates", None)
        else:
            manifest["event_dates"] = disk


def adopt_disk_deleted(folder: str, manifest: dict) -> None:
    """存之前（拿着锁）：信息文章的删除标记（行里的 deleted，只由 core/feed_ledger 写）以磁盘上的为准，改进内存里这份。
    - 磁盘上标着删掉的行：整行用磁盘上的。内存里这一行已经挪到了新 id 下（源里换了 id，pipeline.adopt_moved_entries）的，
      按文件名（deleted_path）认出来，删除标记跟到新 id 那行上（entry 的 id、url 用内存里的），旧 id 不再加回来；
    - 内存里标着删掉、磁盘上已经恢复（放回原处）的：用磁盘上的。
    批量任务手里是开始时读的旧副本，不这样的话存的时候会把刚删掉的一篇整行盖回 ok。磁盘上读不出来时按内存写。"""
    try:
        with open(path(folder), "rb") as f:
            raw = f.read()
    except OSError:
        return
    entries = manifest.get("entries")
    if not isinstance(entries, dict):
        return
    mem_deleted = [eid for eid, row in entries.items() if isinstance(row, dict) and row.get("deleted") is True]
    if b'"deleted"' not in raw and not mem_deleted:
        return
    try:
        disk = json.loads(raw.decode("utf-8")).get("entries")
    except (UnicodeDecodeError, ValueError, AttributeError):
        return
    if not isinstance(disk, dict):
        return
    for eid, row in disk.items():
        if not (isinstance(row, dict) and row.get("deleted") is True):
            continue
        if eid in entries:
            entries[eid] = row
            continue
        name = row.get("deleted_path")
        moved = next((k for k, r in entries.items() if name and isinstance(r, dict)
                      and name in (r.get("relative_path"), r.get("deleted_path"))), None)
        if moved is None:
            entries[eid] = row
            continue
        mem_entry = entries[moved].get("entry") if isinstance(entries[moved].get("entry"), dict) else {}
        merged = dict(row)
        merged["entry"] = dict(row.get("entry") or {}, **{k: mem_entry[k] for k in ("id", "url") if k in mem_entry})
        entries[moved] = merged
    for eid in mem_deleted:
        row = disk.get(eid)
        if isinstance(row, dict) and row.get("deleted") is not True:
            entries[eid] = row


def save(folder: str, manifest: dict, *, ledger: bool = False) -> None:
    """存处理记录（流水线、整理会议目录都走这里）：拿着锁，先接上磁盘上手动填的会议时间和删除标记，再原子写。
    有意这样：内存里是 manual、磁盘上没有（或已不是 manual）的，丢掉内存里的，用磁盘上的——那是任务开始时读的旧副本，
    磁盘上的才是阅读页上最新改的。手动填的会议时间只由 core/summit_dates.set_manual 写，这里永远不会写进新的 manual。
    删除标记同理（adopt_disk_deleted）。ledger=True 只由 core/feed_ledger 传：它就是改删除标记的那一方，
    手里是拿着锁刚读的，不再接磁盘上的。"""
    with manifest_lock(folder):
        adopt_disk_event_dates(folder, manifest)
        if not ledger:
            adopt_disk_deleted(folder, manifest)
        atomic.write_json(path(folder), manifest, indent=2)


# ---------------------------------------------------------------- 检查

def _kind(value: object) -> str:
    return type(value).__name__


def problems(manifest: object, folder: Optional[str] = None) -> list[str]:
    """这份处理记录哪里不合上面的定义：每处一句话。只报告，不修改。
    给了 folder 就顺带看 ok 的行里写着的文件在不在（只看在不在，不读内容）。"""
    if not isinstance(manifest, dict):
        return [f"整份记录不是对象，是 {_kind(manifest)}"]
    out: list[str] = []
    for key in sorted(set(manifest) - TOP_KEYS):
        out.append(f"顶层有定义里没有的字段：{key}")
    rows = manifest.get("entries")
    if not isinstance(rows, dict):
        return out + [f"entries 不是对象，是 {_kind(rows)}"]
    for key, row in rows.items():
        where = f"条目 {key}"
        if not isinstance(row, dict):
            out.append(f"{where}：这一行不是对象，是 {_kind(row)}")
            continue
        for name in sorted(set(row) - ROW_KEYS):
            out.append(f"{where}：行里有定义里没有的字段：{name}")
        entry = row.get("entry")
        if not isinstance(entry, dict):
            out.append(f"{where}：entry 不是对象，是 {_kind(entry)}")
        else:
            for name in sorted(set(entry) - ENTRY_KEYS):
                out.append(f"{where}：entry 里有定义里没有的字段：{name}")
            if entry.get("id") != key:
                out.append(f"{where}：entry.id 是 {entry.get('id')!r}，跟键对不上")
            day = entry.get("publish_date")
            if day is not None and not (isinstance(day, str) and len(day) == 8 and day.isdigit()):
                out.append(f"{where}：publish_date 不是 YYYYMMDD：{day!r}")
        if not isinstance(row.get("ok"), bool):
            out.append(f"{where}：ok 不是真假值：{row.get('ok')!r}")
        if not isinstance(row.get("rank"), int) or isinstance(row.get("rank"), bool):
            out.append(f"{where}：rank 不是整数：{row.get('rank')!r}")
        summary = row.get("summary")
        if summary is not None and not isinstance(summary, dict):
            out.append(f"{where}：summary 不是对象，是 {_kind(summary)}")
        files = 0
        for name in PATH_KEYS:
            rel = row.get(name)
            if rel is None:
                continue
            if not isinstance(rel, str) or not rel or os.path.isabs(rel) or ".." in rel.split("/"):
                out.append(f"{where}：{name} 不是文件夹里的相对路径：{rel!r}")
                continue
            files += 1
            if folder and row.get("ok") is True and not os.path.isfile(os.path.join(folder, rel)):
                out.append(f"{where}：{name} 写着的文件不在：{rel}")
        if row.get("ok") is True and not files:
            out.append(f"{where}：ok 是真，但一个文件都没记")
    return out
