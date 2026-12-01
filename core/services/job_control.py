"""任务的暂停、续跑、停止（D2）：规则只有一份，旧路由和 /api/v1/tasks 都调这里。

每类任务的规则跟改前各自路由里写的一样（docs/电脑端演进方案.md 决定 4、6）：
- summit（会议任务，/summit/api/stop|pause|resume）：已结束的也能停止；已结束的不能暂停；续跑总回 ok。
  停止、暂停、续跑都清掉 pause_after_current（预约暂停）。
- track（信息跟进，/summit/api/track/stop|pause|resume）：已结束的也能停止；已结束、正在停止、
  过了最后一个暂停点（pause_closed）的不能暂停；续跑总回 ok。
- notes（出报告、检索、生成演示，/notes/api/stop）：只能停止，只标 stop_requested，不写 paused。
别的类型（复盘、补标签……）没有这些操作：supports() 返回 False，调了抛 ServiceError（invalid）。

成功返回 {"ok": True}。任务不在表里抛 ServiceError("任务不存在", not_found)。
规则不对抛 ServiceError（invalid，400），话跟改前一样。改记录都在这类任务的锁里做。
不用 JobHandle.cancel/pause/resume：它们对已结束的任务返回 False、还会多写键，跟这几条旧接口的返回不一样。
"""

from __future__ import annotations

from typing import Any, Callable

from core import jobs
from core.errors import ServiceError

PAUSE, RESUME, CANCEL = "pause", "resume", "cancel"
ACTIONS = (PAUSE, RESUME, CANCEL)

_MISSING = object()


# ---- summit：会议任务

def _summit_cancel(job: dict) -> None:
    job["stop_requested"] = True
    job["pause_after_current"] = False
    job["paused"] = False   # 停止应该能立刻打断暂停中的等待循环


def _summit_pause(job: dict) -> None:
    if job["done"]:
        raise ServiceError("任务已结束，无法暂停")
    job["pause_after_current"] = False
    job["paused"] = True


def _summit_resume(job: dict) -> None:
    job["paused"] = False
    job["pause_after_current"] = False


# ---- track：信息跟进

def _track_cancel(job: dict) -> None:
    job["stop_requested"] = True
    job["paused"] = False   # 同会议任务：暂停中的等待马上看到停止


def _track_pause(job: dict) -> None:
    if job["done"] or job.get("stop_requested"):
        raise ServiceError("任务已结束或正在停止，无法暂停")
    if job.get("pause_closed"):
        raise ServiceError("已经过了最后一个可以暂停的地方，马上就结束")
    job["paused"] = True   # 在当前这一条做完后生效


def _track_resume(job: dict) -> None:
    job["paused"] = False


# ---- notes：只能停止

def _notes_cancel(job: dict) -> None:
    job["stop_requested"] = True


# (类型, 操作) → (改记录的函数, 空记录算不算不存在)。
# summit、track 的旧路由用 _edit_found：记录是空的也回 404；notes 的旧路由直接 edit：只看在不在表里。
_RULES: dict[tuple[str, str], tuple[Callable[[dict], None], bool]] = {
    ("summit", CANCEL): (_summit_cancel, True),
    ("summit", PAUSE): (_summit_pause, True),
    ("summit", RESUME): (_summit_resume, True),
    ("track", CANCEL): (_track_cancel, True),
    ("track", PAUSE): (_track_pause, True),
    ("track", RESUME): (_track_resume, True),
    ("notes", CANCEL): (_notes_cancel, False),
}

_VERBS = {PAUSE: "暂停", RESUME: "续跑", CANCEL: "停止"}


def supports(kind: str, action: str) -> bool:
    return (kind, action) in _RULES


def _apply(kind: str, action: str, job_id: str) -> dict:
    rule = _RULES.get((kind, action))
    if rule is None:
        raise ServiceError(f"这类任务不能{_VERBS.get(action, action)}")
    fn, empty_is_missing = rule

    def run(job: dict) -> Any:
        if empty_is_missing and not job:
            return _MISSING
        fn(job)   # 抛 ServiceError 时记录没改（规则都先查再改）
        return None

    if jobs.REGISTRY.handle(kind, job_id).edit(run, _MISSING) is _MISSING:
        raise ServiceError("任务不存在", "not_found")
    return {"ok": True}


def pause(kind: str, job_id: str) -> dict:
    return _apply(kind, PAUSE, job_id)


def resume(kind: str, job_id: str) -> dict:
    return _apply(kind, RESUME, job_id)


def cancel(kind: str, job_id: str) -> dict:
    return _apply(kind, CANCEL, job_id)
