"""生成一份复盘（C6 第 4 小批，从 apps/review/server.py 的 /review/api/run 路由搬来）。

run(data) 收的就是原来 /review/api/run 的请求体（可能是 None），成功返回 {"job_id": ...}。
不接时抛 ServiceError：类型、篇数、主题、标签不对是 invalid（400）；已经有任务在跑、模型闸门占着是 busy（429）。
返回内容、状态码、那句话都跟搬之前一样。网页路由和手机任务（core/services/direct）调同一个函数。
progress(job_id) 是 /review/api/progress/<id>（C6 第 5 小批搬来）：复盘、讨论、追问共用这张任务表，同一条路查。

任务表、锁、后台线程在 apps/review/server.py 里（讨论、追问也用它们），导入时通过 HOST 登记进来
（见 ReviewHost）。没登记就调 run 抛 NotRegistered。

锁的顺序同原来：任务表的 LOCK 在外；admit 里数剪藏任务位（clips 的锁）、占 Ollama 闸门（llm_gate.try_hold_for）
都在 LOCK 里。闸门在调用方的线程里占到，交给后台线程 with 着跑完再放；网页路由和直接调都在调用方线程里跑。
"""

from __future__ import annotations

import os
from typing import Any, Callable, Optional, Protocol

from core import review
from core import services
from core import vault as core_vault
from core.errors import ServiceError
from core.services import Hook

# 一问一答的任务：讨论、论文的追问。跟生成复盘共用任务表，但分开计
CHAT_KINDS = ("discuss", "paper_ask")
# 任务注册表里这张表的类型名（apps/review 登记）
JOB_KIND = "review"
_PROGRESS_KEYS = ("done", "ok", "stage", "error", "result", "kind")


class ReviewHost(Protocol):
    """apps/review 登记进来的实现。方法每次调用时现取它自己模块里的全局（测试会换掉 JOBS、_one_at_a_time 这些）。"""

    def one_at_a_time(self) -> bool:
        """模型后端是本地 Ollama：复盘和讨论不能同时跑。"""

    def model_busy_elsewhere(self) -> bool:
        """阅读页那边（剪藏、论文的摘要和翻译）有任务在跑。"""

    def admit_and_start(self, kind: str, params: dict, refuse: Callable[[dict], str]) -> tuple:
        """在任务表的锁里：清旧记录，refuse(表) 返回提示就不让启动，再占模型闸门、登记任务。
        返回 (句柄, 闸门)。不让启动抛 ServiceError（busy）。"""

    def run_in_thread(self, handle: Any, held: Any, fn: Callable[[Callable[[str], None]], Any],
                      thread_name: str) -> None:
        """后台线程 with 着闸门跑 fn(progress)，进度和收尾走句柄。线程起不来时放开闸门、记上错误，再抛出去。"""

    def reader_url(self, path: str) -> str:
        """阅读页里打开这份复盘的地址。"""


HOST: Hook[ReviewHost] = Hook("生成复盘", "apps/review/server.py")


def register(host: ReviewHost) -> None:
    HOST.register(host)


def _check(data: dict) -> tuple[str, dict]:
    """请求的校验：返回 (类型, 参数)。不对抛 ServiceError（400）。"""
    kind = data.get("kind")
    if kind not in review.KINDS or kind in CHAT_KINDS:
        raise ServiceError("复盘类型只能是 " + " / ".join(k for k in review.KINDS if k != "discuss"))
    params = {k: data.get(k) for k in ("days", "topic", "months", "paths", "tag") if data.get(k) not in (None, "")}
    if kind == "picked":
        paths = params.get("paths")
        if not isinstance(paths, list) or not 2 <= len(paths) <= review.MAX_PICKED:
            raise ServiceError(f"综合小结要选 2 到 {review.MAX_PICKED} 篇")
    if kind in ("topic",) and not str(params.get("topic") or "").strip():
        raise ServiceError("主题来龙去脉要填一个主题")
    if kind == "tag" and not str(params.get("tag") or "").strip():
        raise ServiceError("主题综述要指定一个标签")
    return kind, params


def run(data: Optional[dict]) -> dict:
    """生成一份复盘：起一个后台任务，返回 {"job_id"}。data 是请求体原样（可能是 None）。"""
    host = HOST.get()
    data = data or {}
    kind, params = _check(data)

    def refuse(table: dict) -> str:
        if any(not job["done"] and job["kind"] not in CHAT_KINDS for job in table.values()):
            return "已经有一份复盘在生成，等它结束再开始"
        if host.one_at_a_time() and any(not job["done"] for job in table.values()):
            return "讨论还在回答，本地模型一次只跑一件事，等它结束再开始"
        if host.one_at_a_time() and host.model_busy_elsewhere():
            return "阅读页有剪藏、论文在写摘要或翻译，本地模型一次只跑一件事，等它结束再开始"
        return ""

    handle, held = host.admit_and_start(kind, params, refuse)

    def make(progress: Callable[[str], None]) -> dict:
        path = review.run(kind, params, progress)
        return {"path": path, "url": host.reader_url(path),
                "rel": os.path.relpath(path, core_vault.vault_root()).replace(os.sep, "/")}

    host.run_in_thread(handle, held, make, "spark-review")
    return {"job_id": handle.id}


def progress(job_id: str) -> dict:
    """复盘（以及讨论、追问）任务的进度。任务不在表里抛 ServiceError（404）。返回的是副本。"""
    return services.read_job(JOB_KIND, job_id, lambda job: {k: job[k] for k in _PROGRESS_KEYS},
                             "任务不存在（服务可能重启过）")
