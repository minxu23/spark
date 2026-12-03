"""处理进程：定时检查公共订阅、处理新内容，一次只跑一个（云端第 1 步方案 2.3、8.1 节）。

- 同一个数据目录同时只能有一个处理者：public/state/locks/worker.lock（flock，非阻塞）。
  worker 和 admin sub check 都要拿它；拿不到就说「已有处理在跑」并退出，不排队。
- 启动时把上一次没收尾的任务记录（running）改成 interrupted。已经处理完的条目按处理记录跳过，
  没做完的那一条下次检查照常列出来（文件都经 core/atomic 写，不会留半个）。
- 每一轮：订阅列表里 auto_check 为真的逐个「检查 → 处理」，每个订阅一条任务记录（jobs 表）。
- 停止：stop 事件置上以后，当前这一条做完或被打断就退出（stop_flag 交给处理代码），不再开新的订阅。
  SIGTERM、SIGINT 都置这个事件（cli 里装）。
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterator, Optional

from cloud import db
from cloud.processing import policy as _policy
from cloud.public import library
from cloud.public import subscriptions as public_subs
from cloud.worker import jobs

LOCK_NAME = "worker.lock"


class Busy(RuntimeError):
    """同一个数据目录已有处理在跑（另一个 worker 或 admin sub check）。"""


@contextlib.contextmanager
def processing_lock(lib: library.PublicLibrary) -> Iterator[None]:
    os.makedirs(lib.locks_dir, mode=library.PRIVATE_MODE, exist_ok=True)
    path = os.path.join(lib.locks_dir, LOCK_NAME)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy("这个数据目录已有处理在跑（worker 或 admin sub check），等它跑完再试") from None
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@dataclass
class Settings:
    data_root: str
    policy: _policy.Policy
    max_items: int
    check_interval: int


def _seam():
    """用到时才导入处理代码（apps.summit 很重）；接口进程、admin 的账号命令不会带进来。"""
    from cloud.processing import seam
    return seam


class Worker:
    def __init__(self, settings: Settings, *, stop: Optional[threading.Event] = None,
                 log: Optional[Callable[[str], None]] = None):
        _policy.verify(settings.policy)
        self.settings = settings
        self.lib = library.locate(settings.data_root)
        self.stop = stop or threading.Event()
        self._log = log or (lambda msg: None)

    def log(self, msg: str) -> None:
        self._log(msg)

    def should_stop(self) -> bool:
        return self.stop.is_set()

    # -------------------------------------------------------------- 一个订阅

    def run_sub(self, conn, sub: dict, trigger: str) -> dict:
        """检查并处理一个订阅，记一条任务。返回任务记录。"""
        seam = _seam()
        name = sub.get("name") or ""
        kind = sub.get("kind") if sub.get("kind") in ("podcast", "track") else "track"
        job_id = jobs.start(conn, sub_id=sub["id"], sub_name=name, kind=kind, trigger=trigger)
        counts: dict = {}
        secrets = [s for s in (self.settings.policy.model.api_key, self.settings.policy.asr.api_key) if s]
        try:
            got = seam.check(self.lib, sub)
            if got.get("error"):
                jobs.finish(conn, job_id, status="failed", error=seam._scrub(f"检查失败：{got['error']}", secrets))
                self.log(f"「{name}」检查失败")
                return jobs.get(conn, job_id)
            counts["found"] = got.get("new_count") or 0
            if not counts["found"] or self.should_stop():
                jobs.finish(conn, job_id, status="stopped" if self.should_stop() else "ok", counts=counts)
                return jobs.get(conn, job_id)
            res = seam.process(self.lib, sub, self.settings.policy, max_items=self.settings.max_items,
                               stop_flag=self.should_stop, progress=lambda m: self.log(f"「{name}」{m}"))
            counts = {k: res[k] for k in jobs.COUNT_FIELDS}
            error = "；".join(res.get("errors") or [])
            jobs.finish(conn, job_id, status="stopped" if res.get("stopped") else "ok", counts=counts, error=error)
        except Exception as e:  # noqa: BLE001  一个订阅出错不影响别的订阅
            try:
                jobs.finish(conn, job_id, status="failed", counts=counts,
                            error=seam._scrub(f"处理出错：{type(e).__name__}: {e}", secrets))
            except (LookupError, sqlite3.Error):
                pass   # 已经收过尾（收尾那一步本身出错）或库写不进去：下次启动时没收尾的记成 interrupted
            self.log(f"「{name}」处理出错：{type(e).__name__}")
        row = jobs.get(conn, job_id)
        self.log(f"「{name}」新内容 {row['found']} 条，这次处理 {row['selected']} 条：成功 {row['processed']}，"
                 f"失败 {row['failed']}，等转写 {row['waiting']}，等补取 {row['pending_fetch']}")
        return row

    # -------------------------------------------------------------- 一轮

    def run_once(self, *, trigger: str = "schedule", only: Optional[str] = None) -> list[dict]:
        """跑一轮。only 给了订阅 id 时只跑它（不看 auto_check）。拿不到处理锁抛 Busy。"""
        library.ensure(self.lib)
        out = []
        with processing_lock(self.lib):
            conn = db.open_db(self.settings.data_root)
            try:
                n = jobs.interrupt_stale(conn)
                if n:
                    self.log(f"上次有 {n} 条任务没收尾，记成 interrupted")
                subs = public_subs.list_all(self.lib)
                if only is not None:
                    subs = [s for s in subs if s.get("id") == only]
                else:
                    subs = [s for s in subs if s.get("auto_check", True)]
                for sub in subs:
                    if self.should_stop():
                        break
                    try:
                        out.append(self.run_sub(conn, sub, trigger))
                    except (sqlite3.Error, LookupError) as e:   # 任务记录写不进库：跳过这个订阅，接着做别的
                        self.log(f"「{sub.get('name') or ''}」任务记录写不进库：{type(e).__name__}")
            finally:
                conn.close()
        return out

    def run_forever(self, sleep: Callable[[float], bool] = None) -> int:
        """一轮接一轮，中间等 check_interval 秒；stop 置上就退出。sleep(秒) 返回真表示该停了。"""
        wait = sleep or (lambda secs: self.stop.wait(secs))
        while not self.should_stop():
            started = time.monotonic()
            try:
                self.run_once()
            except Busy:
                self.log("admin sub check 正拿着处理锁：这一轮跳过")
            except public_subs.StoreCorrupt as e:
                self.log(f"公共订阅列表读不出来，这一轮跳过：{e}")
            if self.should_stop():
                break
            left = max(0.0, self.settings.check_interval - (time.monotonic() - started))
            if wait(left):
                break
        return 0
