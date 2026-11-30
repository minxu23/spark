"""后台任务的公共规则：两个 app 各有几张任务表（生成、主题总结、信息跟进……），
字段各不相同，但"已结束的任务留多久、最多留几个"和"重任务同时最多跑几个"
是同一套规则，只写一份。"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional


def prune_finished(jobs: dict[str, dict], *, retention_seconds: float,
                   max_completed: Optional[int] = None, now: Optional[float] = None) -> None:
    """就地删掉结束超过 retention_seconds 的任务；max_completed 给了的话，已结束的
    只保留最新的这么多个。进行中的任务永远不删。调用方负责加锁。"""
    now = now or time.time()

    def finished_at(job: dict) -> float:
        return job.get("finished_at", job.get("created_at", now))

    for job_id in [jid for jid, job in jobs.items()
                   if job.get("done") and now - finished_at(job) > retention_seconds]:
        jobs.pop(job_id, None)
    if max_completed is not None:
        done = sorted((jid for jid, job in jobs.items() if job.get("done")),
                      key=lambda jid: finished_at(jobs[jid]), reverse=True)
        for job_id in done[max_completed:]:
            jobs.pop(job_id, None)


class JobSlots:
    """同一个 app 里"重"任务（生成报告、会议/节目批量处理、信息跟进批量处理……）
    同时最多跑几个。每个重任务从启动到后台线程退出一直占一个名额——暂停中的
    也算，它的线程还活着、随时会接着跑。

    满了就直接拒绝、让用户知道，不偷偷排队：排队的任务看不到进度也停不掉，
    用户会以为点了没反应又去点一次。"""

    def __init__(self, limit: int):
        self.limit = limit
        self._running = 0
        self._lock = threading.Lock()

    @property
    def running(self) -> int:
        with self._lock:
            return self._running

    def busy_message(self) -> str:
        return f"已经有 {self.limit} 个任务在跑，等其中一个结束再开始"

    def try_acquire(self) -> bool:
        with self._lock:
            if self._running >= self.limit:
                return False
            self._running += 1
            return True

    def release(self) -> None:
        with self._lock:
            self._running = max(0, self._running - 1)

    def start(self, target: Callable[..., Any], *args: Any) -> None:
        """在后台线程里跑 target，跑完（不管成功、出错还是被停止）归还名额。
        调用前必须已经 try_acquire 成功；线程起不来时也归还，再把异常抛给调用方。

        Ollama 闸门：后台线程带上调用线程的闸门持有者身份（llm_gate.carry）。占着闸门的任务
        通过 spark.local_call 在本线程里起的任务（复盘的主题检索走 /notes/api/search）算同一个
        任务，不会去等自己占着的闸门。普通 HTTP 请求的线程没有持有者，带过去的是空的，行为不变。
        只带闸门这一个 contextvar，不整份 copy_context：Flask 的请求上下文也在 contextvar 里，
        带进后台线程会让任务读到已经结束的请求。
        共用令牌也共用暂停状态：子任务暂停会让出持有者的闸门，反过来也一样（见 llm_gate.carry 的已知限制）。"""
        from core import llm_gate

        def run() -> None:
            try:
                target(*args)
            finally:
                self.release()

        try:
            threading.Thread(target=llm_gate.carry(run), daemon=True).start()
        except BaseException:
            self.release()
            raise
