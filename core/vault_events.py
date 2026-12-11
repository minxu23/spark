"""「笔记库变了」统一通知（docs/电脑端演进方案.md 阶段 C 的 C7）。

写笔记库的地方在收尾时调 notify("<来源名>")；要跟着做事的（GitHub 自动同步、补标签、相关推荐重算）
用 subscribe 登记。两边互不认识。

- notify 只把事件放进队列就返回：不拿锁、不碰盘、不回调。所以在 JOBS_LOCK 这类锁里调也不会卡。
- 一个分发线程按 WINDOW 秒合并：窗口里来的事件合成一次，每个订阅方拿到合并后的 kinds 和 sources。
- 订阅方抛错吞掉、记日志，不影响别的订阅方，也不弄死分发线程。
- 没调 start() 时（测试默认如此）notify 不进队列，什么都不分发；record() 照样记得到。

来源名不在 SOURCES 里：STRICT 为真（根目录 conftest.py 打开）时抛 ValueError，测试里写错立刻报；
运行时只记警告、照常分发。理由：调用点大多在任务的 finally 里，运行时抛错会盖掉任务本身的异常，
还会让这次收尾的同步、补标签都不做；写错名字的代价只是日志里一行警告。

只依赖标准库。
"""

from __future__ import annotations

import contextlib
import logging
import queue
import threading
import time
from typing import Callable, Iterable, Optional

log = logging.getLogger(__name__)

KINDS = ("new", "edit", "remove")

# 每种 kind 要跟着做哪几件事（C7b，用户定的规则）。订阅方按这张表登记自己收哪几种 kind（kinds_for），
# 一批里几种 kind 混在一起时，每个订阅方只要这批里有它收的 kind 就跑一次：做的事是各 kind 的并集。
# - edit：已有笔记的内容改了（划线、批注、改名、补摘要……）→ 只排 GitHub 同步
# - new：写了一篇新笔记 → 同步 + 补标签 + 相关推荐重算
# - remove：删掉、移走了一篇 → 同步 + 相关推荐重算
# 移动（改名、整理到别的文件夹）发 new：新路径上出现一篇；new 要做的事已经包含 remove 的。
ACTIONS = {
    "edit": frozenset({"github_sync"}),
    "new": frozenset({"github_sync", "tags", "related"}),
    "remove": frozenset({"github_sync", "related"}),
}


def kinds_for(action: str) -> frozenset:
    """要做 action 这件事的 kind（订阅方登记用）。"""
    return frozenset(k for k in KINDS if action in ACTIONS[k])

# 所有合法的来源名。加调用点时先在这里登记；tests/test_vault_events.py 要求每个来源都有一条驱动用例。
SOURCES = frozenset({
    # apps/summit/server.py
    "summit_job",          # 大会总结、播客这类生成任务结束（_mark_done_locked）
    "summit_simple_job",   # 按议程排序、聚焦总结这类小任务（_start_simple_job）
    "summit_track",        # 信息跟进批量处理（_SubscriptionHost.start_track_worker）
    "summit_transcribe",   # 转写队列（_start_transcribe_batch）
    # apps/insight/server.py（主题检索不写笔记库，不通知）
    "notes_import",        # 导入链接
    "notes_report",        # 出报告
    "notes_deck",          # 报告转演示
    # core/clip_capture.py
    "clip_save",           # 剪藏存好
    "clip_stub",           # 正文没抓到，存了占位
    "clip_refetch",        # 补抓正文
    "clip_fill",           # 补摘要、补翻译
    "clip_video",          # core/clip_video.py 下载文章里的视频（文件头记下本地文件）
    # 其他
    "paper_save",          # core/papers.py 存论文
    "track_translate",     # core/track_translate.py 补译信息文章
    "cleanup",             # core/cleanup.py 清理、扫描
    "remote_save",         # core/remote_tasks.py 手机生成的复盘、报告存进笔记库
    "remote_delete",       # core/remote_tasks.py 手机删掉的复盘
    "remote_track_item",   # core/remote_tasks.py 手机写好的信息跟进、节目
    "legacy",              # github_sync.after_task 过渡用的薄壳
    # C7b 补上的：
    "remote_images",       # core/remote_tasks.py 手机交来的图、彻底删除后清掉的图（edit）
    "cable_save",          # core/cable_sync.py 数据线同步就地收下的存、删、图（按实际写了什么发 kind）
    "api_sync",            # core/api_v1/sync.py 同步接口收下的推送、删除、附件、补下的图（按实际写了什么发 kind）
    "reader_edit",         # apps/read/server.py 阅读页改一篇：批注、读后感、划线、星标、撤销、改名、删图、补图、会议时间
    "reader_excerpt",      # apps/read/server.py 摘录本（第一次写是 new，之后 edit）
    "reader_delete",       # apps/read/server.py Mac 应用删一篇文章、复盘（remove）
    "jotting_save",        # core/jottings.py 随手记新建（new）、修改（edit）
    "review_save",         # core/review.py 复盘、讨论存成复盘（new；同名覆盖时 edit）
    "review_followup",     # core/review.py 复盘继续追问（edit）
    "paper_ask_save",      # core/paper_read.py 论文追问存进本文（edit）
    "tag_edit",            # core/tags.py 改别名、类别、来源标签（.tags.json，edit）
    "organize_rules",      # core/organize_rules.py 存、删、放回折叠规则（.organize-rules.json，edit）
    "fold_digest",         # core/fold_digest.py 写折叠组综述（.fold-digests/<id>.json，edit）
    "agent_profile",       # core/agent_profile.py 改智能体的名字（.agent.json，edit）
    "agent_edit",          # core/agent_ops/files.py 智能体改文件头、替换正文文字（edit）
    "remark_edit",         # core/remarks.py 写备注：文件头和正文、Spark/.remarks.json（edit）
    "summit_organize",     # apps/summit/server.py 大会录像按专题整理（移动文件，new）
    "summit_rename",       # apps/summit/server.py 节目按播出日期改名（移动文件，new）
    # 保险箱（core/vault_safe；Mac 的 /read/api/vault/* 和手机的 /api/v1/tasks vault_*，core/vault_remote）：
    # 订阅方只拿到 kinds、sources，补标签、推荐重算按 tags.all_items、related_store.build 走，两处都跳过 Spark/保险箱/
    "vault",               # 建保险箱、改密码（.vault.json，edit）
    "vault_put",           # 放进：密文是新文件（new），原文移走（remove），附件移走（edit）
    "vault_take",          # 取出：原文写回（new），密文移走（edit）
    "vault_delete",        # 删掉保险箱里的一篇（密文移进废纸篓，remove）
})

WINDOW = 0.2            # 合并窗口（秒）
STRICT = False          # 来源名、kind 不对时抛错（测试用）


class _Sub:
    __slots__ = ("name", "fn", "kinds")

    def __init__(self, name: str, fn: Callable, kinds: frozenset):
        self.name, self.fn, self.kinds = name, fn, kinds


_SUBS: dict[str, _Sub] = {}
_SUBS_LOCK = threading.Lock()        # 只在登记、取快照时拿；notify 不拿
# 每次 start 换一个新队列；分发线程只取自己那条队列，配自己的停止 Event。
# stop 超时（订阅方卡住）时旧线程还活着，但它醒来看到自己的 Event 就退出，也取不到新队列里的事件：
# start→stop→start 之后只有一个线程在取队列。
_QUEUE: "queue.SimpleQueue" = queue.SimpleQueue()
_STATE = {"mode": "off", "thread": None, "stop_event": None}   # mode: off / thread / manual（测试里手动 flush）
_STOP = object()                     # 唤醒用：放进旧线程的队列，让阻塞在 get 上的线程醒来
_WARNED_OFF = False                  # 「分发没启动」每个进程只警告一次
_RECORDERS: list = []                # record() 打开的记录本；notify 往每本里追加 (source, kind)


def notify(source: str, kind: str = "new") -> None:
    """笔记库变了。只入队，立刻返回。"""
    if source not in SOURCES or kind not in KINDS:
        msg = f"vault_events.notify：来源名或 kind 不对：{source!r} {kind!r}"
        if STRICT:
            raise ValueError(msg)
        log.warning(msg)
    for rec in list(_RECORDERS):
        rec.append((source, kind))
    if _STATE["mode"] != "off":
        _QUEUE.put((source, kind))
    elif not STRICT:
        # 运行时没 start 就发通知：多半是某个入口单独启动时漏了登记（spark.py、各 app 的 __main__）。
        # 记一次，照旧丢弃。测试里（STRICT）默认就是关着的，不记。
        global _WARNED_OFF
        if not _WARNED_OFF:
            _WARNED_OFF = True
            log.warning("vault_events：分发没启动，通知被丢弃（来源 %s）；同步、补标签、推荐重算都不会做", source)


def notify_kinds(source: str, kinds: Iterable[str]) -> None:
    """一次写入里出了几种 kind（比如手机交来的一批既有新建也有修改）：每种发一次。空的什么都不发。"""
    for k in sorted(set(kinds)):
        notify(source, k)


def subscribe(name: str, fn: Callable[[frozenset, tuple], None], kinds: Iterable[str] = KINDS) -> None:
    """登记订阅方。fn(kinds, sources)：合并后这批事件里出现过的 kind（只含它登记的）和来源名（按先后去重）。
    同名再登记会替换。"""
    ks = frozenset(kinds)
    bad = ks - set(KINDS)
    if bad or not ks:
        raise ValueError(f"kinds 不对：{sorted(bad) or '空'}")
    with _SUBS_LOCK:
        _SUBS[name] = _Sub(name, fn, ks)


def unsubscribe(name: str) -> None:
    with _SUBS_LOCK:
        _SUBS.pop(name, None)


def subscribers() -> list[str]:
    with _SUBS_LOCK:
        return list(_SUBS)


def _dispatch(batch: list) -> None:
    with _SUBS_LOCK:
        subs = list(_SUBS.values())
    for sub in subs:
        mine = [(s, k) for s, k in batch if k in sub.kinds]
        if not mine:
            continue
        kinds = frozenset(k for _, k in mine)
        sources = tuple(dict.fromkeys(s for s, _ in mine))
        try:
            sub.fn(kinds, sources)
        except Exception:  # noqa: BLE001  一个订阅方出错不影响别的，也不弄死分发线程
            log.exception("vault_events 订阅方 %s 出错", sub.name)


def _drain(q=None) -> list:
    q = _QUEUE if q is None else q
    out = []
    while True:
        try:
            ev = q.get_nowait()
        except queue.Empty:
            return out
        if ev is not _STOP:
            out.append(ev)


def _loop(q: "queue.SimpleQueue", stop_event: threading.Event) -> None:
    """q、stop_event 是这个线程自己的；stop 之后 q 不再有新事件进来。"""
    while not stop_event.is_set():
        ev = q.get()
        if ev is _STOP or stop_event.is_set():
            return
        batch = [ev]
        deadline = time.monotonic() + WINDOW
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                ev = q.get(timeout=left)
            except queue.Empty:
                break
            if ev is _STOP:
                return            # stop 了：这批丢掉，跟 stop 丢掉没分发的一样
            batch.append(ev)
        if stop_event.is_set():
            return
        try:
            _dispatch(batch)
        except Exception:  # noqa: BLE001  _dispatch 自己已经吞了订阅方的错；这里兜底，线程不能死
            log.exception("vault_events 分发出错")


def start(thread: bool = True) -> None:
    """开始分发。thread=False 是测试用的手动模式：事件进队列，等 flush() 在调用线程里分发。重复调用没事。"""
    global _QUEUE
    with _SUBS_LOCK:
        if _STATE["mode"] != "off":
            return
        _QUEUE = queue.SimpleQueue()
        if not thread:
            _STATE["mode"] = "manual"
            return
        ev = threading.Event()
        t = threading.Thread(target=_loop, args=(_QUEUE, ev), daemon=True, name="spark-vault-events")
        _STATE["mode"], _STATE["thread"], _STATE["stop_event"] = "thread", t, ev
    t.start()


def stop(timeout: float = 2.0) -> None:
    """停止分发并丢掉队列里没分发的事件（测试收尾用）。之后 notify 不再进队列。
    订阅方卡住超过 timeout 时不再等：那个线程的 Event 已经设上，订阅方返回后它自己退出。"""
    with _SUBS_LOCK:
        mode, t, ev, q = _STATE["mode"], _STATE["thread"], _STATE["stop_event"], _QUEUE
        _STATE["mode"], _STATE["thread"], _STATE["stop_event"] = "off", None, None
    _drain(q)
    if mode == "thread" and t is not None:
        ev.set()
        q.put(_STOP)              # 线程阻塞在 get 上时叫醒它；这条队列之后没人再往里放
        t.join(timeout)


def flush() -> int:
    """手动模式下：把队列里的事件合成一批，在调用线程里分发。返回这批的事件数。"""
    if _STATE["mode"] != "manual":
        raise RuntimeError("flush 只在 start(thread=False) 之后用")
    batch = _drain()
    if batch:
        _dispatch(batch)
    return len(batch)


def running() -> Optional[str]:
    """当前模式：None（没开）、"thread"、"manual"。"""
    m = _STATE["mode"]
    return None if m == "off" else m


@contextlib.contextmanager
def record():
    """测试用：记下这段时间里所有 notify 的 (source, kind)，开没开分发都记。"""
    rec: list = []
    _RECORDERS.append(rec)
    try:
        yield rec
    finally:
        # 按身份删：两本内容一样的记录本用 list.remove 会删错
        _RECORDERS[:] = [r for r in _RECORDERS if r is not rec]
