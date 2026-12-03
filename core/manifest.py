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
- update：短事务。拿锁、重读、改、存，再把结果拷回调用方手里那份。写入方只改自己的键，不再交出旧副本。
- reserve_row、release_row：新行先占编号和文件名（占位行），做完由写入方整行写上，停下或出错时放掉。
- keep_others：整行重建时，别人在这期间改过的、自己不管的键留下。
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
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Iterator, Optional, TypedDict

from core import atomic, filenames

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
    session_type: str               # 会议：这一场的类型（apps/summit/session_types.py）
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
    speech_checked_complete: float  # 播客：人工核对过整理稿完整时记下的覆盖率，以后不再算截断（apps/summit/redo_speech.py）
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
    topic_plan: list[dict]                  # 输出计划里的主题（apps/summit/output_plan.py）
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
        # 拿着时用的锁目录（core/paths.same_dir_key 的写法）；嵌套的里层传了锁目录时跟它比
        self.held_dir: Optional[str] = None


_LOCKS: dict[str, _PathLock] = {}
_LOCKS_GUARD = threading.Lock()
# 文件夹（lock_key）-> (用过的锁目录, 是不是调用方显式传的)。同一个文件夹换了锁目录，而其中一次是显式传的：
# 报 paths.LockDirConflict（两个目录就是两把锁）。只有默认锁目录变了（测试里换设置文件）照旧，跟以前一样。
_LOCK_DIRS: dict[str, tuple[str, bool]] = {}


def lock_dir() -> str:
    """锁文件放在 Spark 设置目录下的 locks/（跟 settings.json 一起；测试里设置文件指到临时目录，锁也跟着去）。"""
    from core import settings as core_settings
    return os.path.join(os.path.dirname(core_settings.settings_path()), "locks")


def lock_key(folder: str) -> str:
    """同一个文件夹不管怎么写路径都是同一把锁：真实路径，NFC 规范化，大小写折叠（macOS 文件系统不分大小写）。"""
    return unicodedata.normalize("NFC", os.path.realpath(folder)).casefold()


def _lock_file(key: str, locks_dir: Optional[str] = None) -> str:
    folder = lock_dir() if locks_dir is None else locks_dir
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, hashlib.sha1(key.encode("utf-8")).hexdigest() + ".lock")


def _claim_lock_dir(key: str, folder: str, explicit: bool) -> str:
    """记下这个文件夹用的锁目录；跟以前用过的不同、且有一次是显式传的，就报错。返回目录的比较键。"""
    from core import paths
    dkey = paths.same_dir_key(folder)
    with _LOCKS_GUARD:
        prev = _LOCK_DIRS.get(key)
        if prev is not None and prev[0] != dkey and (explicit or prev[1]):
            raise paths.LockDirConflict(
                f"同一个文件夹的处理记录不能用两个锁目录：{folder}（之前用的是 {prev[0]}）")
        _LOCK_DIRS[key] = (dkey, explicit or (prev is not None and prev[0] == dkey and prev[1]))
    return dkey


def _locked(folder: str, locks_dir: Optional[str]):
    """拿处理记录的锁。不传锁目录时调用写法跟以前一样（manifest_lock(folder)，测试里有换成单参数替身的）。"""
    if locks_dir is None:
        return manifest_lock(folder)
    return manifest_lock(folder, locks_dir=locks_dir)


@contextlib.contextmanager
def manifest_lock(folder: str, *, locks_dir: Optional[str] = None) -> Iterator[None]:
    """读改写一个文件夹的 .manifest.json 时拿着：同一线程可以嵌套。
    locks_dir：锁文件放在哪个目录（云端传自己的数据目录）。不传就是 lock_dir()（设置文件旁边的 locks/），跟以前一样。
    同一个文件夹在一个进程里只能用一个锁目录（_claim_lock_dir）。嵌套时里层沿用外层那把：
    里层不传就直接沿用；传了而跟外层不同就报 paths.LockDirConflict。"""
    key = lock_key(folder)
    explicit = None
    if locks_dir is not None:
        from core import paths
        explicit = paths.explicit_lock_dir(locks_dir)
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(key, _PathLock())
    with lock.rlock:
        if lock.depth == 0:
            target = lock_dir() if explicit is None else explicit
            dkey = _claim_lock_dir(key, target, explicit is not None)
            fd = os.open(_lock_file(key, target), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError:
                os.close(fd)
                raise
            lock.fd = fd
            lock.held_dir = dkey
        elif explicit is not None:
            from core import paths
            if paths.same_dir_key(explicit) != lock.held_dir:
                raise paths.LockDirConflict(
                    f"同一个文件夹的处理记录不能用两个锁目录：{folder}（外层拿着的是 {lock.held_dir}）")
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
                    lock.held_dir = None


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


def save(folder: str, manifest: dict, *, ledger: bool = False, locks_dir: Optional[str] = None) -> None:
    """存处理记录（流水线、整理会议目录都走这里）：拿着锁，先接上磁盘上手动填的会议时间和删除标记，再原子写。
    有意这样：内存里是 manual、磁盘上没有（或已不是 manual）的，丢掉内存里的，用磁盘上的——那是任务开始时读的旧副本，
    磁盘上的才是阅读页上最新改的。手动填的会议时间只由 core/summit_dates.set_manual 写，这里永远不会写进新的 manual。
    删除标记同理（adopt_disk_deleted）。ledger=True 只由 core/feed_ledger 传：它就是改删除标记的那一方，
    手里是拿着锁刚读的，不再接磁盘上的。locks_dir 见 manifest_lock，不传跟以前一样。"""
    with _locked(folder, locks_dir):
        adopt_disk_event_dates(folder, manifest)
        if not ledger:
            adopt_disk_deleted(folder, manifest)
        atomic.write_json(path(folder), manifest, indent=2)


# ---------------------------------------------------------------- 短事务（docs/电脑端演进方案.md 决定 3）

def _copy_into(dst: dict, src: dict) -> None:
    """src 原地拷进 dst。dst 和 dst["entries"] 两个对象不换，只换内容：调用方手里 manifest["entries"] 的别名照样能用。
    拿着某一行（dst["entries"][id]）别名的，事务后要重新取。"""
    entries = dst.get("entries")
    dst.clear()
    dst.update(src)
    if isinstance(entries, dict) and isinstance(src.get("entries"), dict):
        entries.clear()
        entries.update(src["entries"])
        dst["entries"] = entries


def update(folder: str, fn: Callable[[dict], Any], *, into: Optional[dict] = None, ledger: bool = False,
           create: bool = True, locks_dir: Optional[str] = None) -> Any:
    """短事务：拿锁、从磁盘重读、调 fn(记录) 原地改、存回，放锁。返回 fn 的返回值。
    - fn 只改自己要写的键。同一个键两个写入方都改了，后写的算数。
    - fn 里不调模型、不联网、不做长的文件操作：锁只包这一小段。写一个小文件可以。
    - fn 什么都没改（前后序列化一样）且文件已经在，就不写。fn 抛错就什么都不写，错照样抛出去。
    - create=False：文件不在时照样调 fn（拿到空记录），但不写，不新建文件。
    - 存走 save：磁盘上手填的会议时间、删除标记照旧以磁盘为准（ledger 同 save）。
    - into：调用方手里的那份记录。事务后把存下的结果原地拷进去（_copy_into），调用方的内存副本就是最新的。
      没传 into 的调用方，要用新内容就自己再 load。
    - locks_dir：锁目录，见 manifest_lock。不传跟以前一样。"""
    with _locked(folder, locks_dir):
        existed = os.path.exists(path(folder))
        manifest = load(folder)
        before = json.dumps(manifest, ensure_ascii=False)
        result = fn(manifest)
        if not existed and not create:
            return result
        if not existed or json.dumps(manifest, ensure_ascii=False) != before:
            if locks_dir is None:
                save(folder, manifest, ledger=ledger)
            else:
                save(folder, manifest, ledger=ledger, locks_dir=locks_dir)
    if into is not None:
        _copy_into(into, manifest)
    return result


# 占位行的 error：ok 是假，读取方都不把它当成做好的。任务中途断了留下的占位行，下次当成失败项重做
RESERVED_ERROR = "正在处理，还没写完（任务中途断了的话，下次会重做）"
# 任务开头碰到的旧占位行（上次任务崩了没放掉）改成普通失败行时写的 error（settle_reserved）
INTERRUPTED_ERROR = "上次没做完（任务中断），下次会重做"


def _reserved_entry(entry_id: str, entry: Optional[dict]) -> dict:
    """占位行的 entry：读取方直接取的几项都给上（总览页取 title、duration、url，见 docs/处理记录格式.md「占位行」）。"""
    entry = entry or {}
    return {"id": entry_id, "title": str(entry.get("title") or entry_id), "url": str(entry.get("url") or ""),
            "duration": 0, "is_raw_session": False}


def is_reserved(row: object) -> bool:
    """这一行是 reserve_row 建的占位行，还没由写入方写完。"""
    return isinstance(row, dict) and row.get("ok") is not True and row.get("error") == RESERVED_ERROR


@dataclass
class Reservation:
    """reserve_row 的结果。rank、relative_path 是占下的编号和文件（没要文件名时 relative_path 是 None）。
    created：这一行是新建的占位行。set_path、set_rank：已有的行上补写了这一项；
    previous_path、previous_rank：补写前的值（ABSENT 是原来没有这一项），放掉时恢复。"""
    entry_id: str
    rank: int
    relative_path: Optional[str]
    created: bool
    set_path: bool = False
    previous_path: Any = ABSENT
    set_rank: bool = False
    previous_rank: Any = ABSENT


def _stem(rel: str) -> str:
    return os.path.splitext(os.path.basename(rel))[0]


def reserve_row(folder: str, entry_id: str, *, entry: Optional[dict] = None, rank: Optional[int] = None,
                fixed_rank: bool = False, name: Optional[Callable[[int], str]] = None, subdir: str = "",
                ext: str = ".md", taken: Iterable[str] = (), into: Optional[dict] = None,
                locks_dir: Optional[str] = None, max_name_bytes: Optional[int] = None) -> Reservation:
    """一个短事务里给 entry_id 占编号和文件名，并先把这一行写进磁盘。两个写入方同时加行，拿到的编号、文件名不相撞。
    编号：磁盘上这一行已有整数 rank 就用它；否则用 rank（fixed_rank 为真时照用；为假时别的行没占才用）；都不行取 next_rank。
    文件名：给了 name 才分。这一行已有 relative_path 就用它；否则 name(编号) 给出不带扩展名的文件名，
    跟磁盘上各行 relative_path 的文件名（不带扩展名）和 taken 都不重，重了加 _2、_3。结果是 subdir/文件名+ext。
    磁盘上没有这一行：写一行占位行（rank、entry 只留 id/title/url、ok 假、error 是 RESERVED_ERROR、relative_path）。
    已有这一行：只补上占下的 relative_path 和缺的 rank，别的不动。
    写入方做完用自己的事务整行写上（覆盖占位行）；停下、出错时调 release_row。
    max_name_bytes（云端传，个人版不传）：新分的文件名（文件名+ext）按 UTF-8 不超过这么多字节，
    name 给的名字和接上的「_2」「_3」都算在里面（core/filenames.fit_bytes、numbered：截短主名，不切开字符）；
    已有的 relative_path 照用、不截。不传时跟以前一样。"""
    def fn(manifest: dict) -> Reservation:
        rows = manifest["entries"]
        row = rows.get(entry_id)
        others = [r for k, r in rows.items() if k != entry_id and isinstance(r, dict)]
        have_rank = isinstance(row, dict) and isinstance(row.get("rank"), int) and not isinstance(row.get("rank"), bool) \
            and row.get("rank") > 0
        if have_rank:
            got_rank = row["rank"]
        elif rank and (fixed_rank or rank not in {r.get("rank") for r in others}):
            got_rank = rank
        else:
            got_rank = next_rank(others)
        rel: Optional[str] = None
        if name is not None:
            rel = row.get("relative_path") if isinstance(row, dict) and row.get("relative_path") else None
            if rel is None:
                used = {_stem(r["relative_path"]) for r in others if isinstance(r.get("relative_path"), str)
                        and r.get("relative_path")} | set(taken)
                base = name(got_rank)
                limit = None if max_name_bytes is None else max_name_bytes - len(ext.encode("utf-8"))
                if limit is not None:
                    base = filenames.fit_bytes(base, limit)
                stem, n = base, 2
                while stem in used:
                    stem = filenames.numbered(base, n, limit)
                    n += 1
                rel = os.path.join(subdir, stem + ext) if subdir else stem + ext
        if not isinstance(row, dict):
            rows[entry_id] = new_row(rank=got_rank, entry=_reserved_entry(entry_id, entry), ok=False,
                                     error=RESERVED_ERROR,
                                     relative_path=rel if rel else ABSENT)
            return Reservation(entry_id, got_rank, rel, True)
        res = Reservation(entry_id, got_rank, rel, False)
        if rel and row.get("relative_path") != rel:
            res.set_path, res.previous_path = True, row.get("relative_path", ABSENT)
            row["relative_path"] = rel
        if not have_rank:
            res.set_rank, res.previous_rank = True, row.get("rank", ABSENT)
            row["rank"] = got_rank
        return res

    if locks_dir is None:
        return update(folder, fn, into=into)
    return update(folder, fn, into=into, locks_dir=locks_dir)


def settle_reserved(manifest: dict) -> int:
    """把记录里的占位行都改成普通失败行（在事务的 fn 里调）：error 写 INTERRUPTED_ERROR，编号、文件名、entry 留着，
    entry 缺的读取方要取的几项补上。只在确定没有别的任务占着这个文件夹时调（流水线任务开头：同一个文件夹同时只跑一个任务）。
    返回改了几行。"""
    n = 0
    for eid, row in (manifest.get("entries") or {}).items():
        if not is_reserved(row):
            continue
        entry = row.get("entry") if isinstance(row.get("entry"), dict) else {}
        for key, value in _reserved_entry(str(eid), entry).items():
            entry.setdefault(key, value)
        row["entry"] = entry
        row["error"] = INTERRUPTED_ERROR
        n += 1
    return n


def release_row(folder: str, reservation: Reservation, *, into: Optional[dict] = None,
                locks_dir: Optional[str] = None) -> None:
    """放掉 reserve_row 占的行：占位行还在（没被写完）就删掉；已有的行把补上的 relative_path、rank 恢复原样
    （这期间这两项被别人或自己的事务改过就不动）。"""
    def fn(manifest: dict) -> None:
        rows = manifest["entries"]
        row = rows.get(reservation.entry_id)
        if not isinstance(row, dict):
            return
        if reservation.created:
            if is_reserved(row):
                rows.pop(reservation.entry_id)
            return
        if row.get("ok") is True:
            return
        if reservation.set_path and row.get("relative_path") == reservation.relative_path:
            if reservation.previous_path is ABSENT:
                row.pop("relative_path", None)
            else:
                row["relative_path"] = reservation.previous_path
        if reservation.set_rank and row.get("rank") == reservation.rank:
            if reservation.previous_rank is ABSENT:
                row.pop("rank", None)
            else:
                row["rank"] = reservation.previous_rank

    if locks_dir is None:
        update(folder, fn, into=into)
    else:
        update(folder, fn, into=into, locks_dir=locks_dir)


def keep_others(new: dict, disk: Optional[dict], base: Optional[dict], owned: Iterable[str],
                owned_entry: Iterable[str] = ()) -> dict:
    """整行重建时用：new 是这次重建的整行，disk 是事务里刚读的这一行，base 是写入方上次看到的这一行（新行是 None）。
    owned 里的键由写入方说了算（后写的算数）。别的键：磁盘上和 base 不一样的，是别人这期间改的，用磁盘上的
    （磁盘上删了就删）；一样的照 new。entry 里同理，按 owned_entry 分。返回合好的一行（new 本身也改了）。"""
    if not isinstance(disk, dict):
        return new
    base = base if isinstance(base, dict) else {}
    owned = set(owned) | {"entry"}

    def carry(dst: dict, d: dict, b: dict, mine: set) -> None:
        for key in list(dict.fromkeys([*d, *b])):
            if key in mine:
                continue
            dv, bv = d.get(key, ABSENT), b.get(key, ABSENT)
            if dv == bv:
                continue
            if dv is ABSENT:
                dst.pop(key, None)
            else:
                dst[key] = dv

    carry(new, disk, base, owned)
    if isinstance(new.get("entry"), dict) and isinstance(disk.get("entry"), dict):
        entry = dict(new["entry"])
        carry(entry, disk["entry"], base.get("entry") if isinstance(base.get("entry"), dict) else {},
              set(owned_entry) | {"id"})
        new["entry"] = entry
    return new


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
