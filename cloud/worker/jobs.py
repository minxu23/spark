"""任务记录的存取（jobs 表，迁移 0002）。SQL 只在这里。

- start：记一条 running。
- finish：写结果和条数，状态改成 ok / failed / stopped。
- interrupt_stale：worker 启动时把上一次没收尾的 running（进程被杀、机器重启）改成 interrupted。
- recent：最近的几条，给 admin job list。
- failure_streak：同一个订阅最近连着失败了几次（告警用，发邮件那一批）。
- set_cost：写这个任务的模型花费（前后两次用量快照的差，百万分之一美元；第 2 步第 8 批）。

error 只写给人看的原因，调用方保证不带钥匙（cloud/processing/seam.py 出的错误文字已经过了一遍）。
"""

from __future__ import annotations

import os
import sqlite3
import time
import uuid
from typing import Optional

from cloud.db import transaction

STATUSES = ("running", "ok", "failed", "stopped", "interrupted")
COUNT_FIELDS = ("found", "selected", "processed", "failed", "waiting", "pending_fetch")
MAX_ERROR_CHARS = 500


def _now() -> int:
    return int(time.time())


def start(conn: sqlite3.Connection, *, sub_id: str, sub_name: str, kind: str, trigger: str) -> str:
    job_id = uuid.uuid4().hex
    with transaction(conn):
        conn.execute("INSERT INTO jobs (id, sub_id, sub_name, kind, trigger, status, started_at, pid)"
                     " VALUES (?, ?, ?, ?, ?, 'running', ?, ?)",
                     (job_id, sub_id, sub_name or "", kind, trigger, _now(), os.getpid()))
    return job_id


def finish(conn: sqlite3.Connection, job_id: str, *, status: str, counts: Optional[dict] = None,
           error: str = "") -> None:
    if status not in ("ok", "failed", "stopped"):
        raise ValueError(f"收尾的状态不对：{status}")
    counts = counts or {}
    values = [max(0, int(counts.get(k) or 0)) for k in COUNT_FIELDS]
    with transaction(conn):
        cur = conn.execute(
            "UPDATE jobs SET status = ?, finished_at = ?, " + ", ".join(f"{k} = ?" for k in COUNT_FIELDS)
            + ", error = ? WHERE id = ? AND status = 'running'",
            (status, _now(), *values, (error or "")[:MAX_ERROR_CHARS], job_id))
        if cur.rowcount != 1:
            raise LookupError(f"没有在跑的任务 {job_id}")


def set_cost(conn: sqlite3.Connection, job_id: str, cost_micros: int) -> None:
    with transaction(conn):
        conn.execute("UPDATE jobs SET cost_micros = ? WHERE id = ?", (max(0, int(cost_micros)), job_id))


def interrupt_stale(conn: sqlite3.Connection) -> int:
    """把 running 的都改成 interrupted（同一个数据目录同时只跑一个 worker，由 worker 的锁保证）。返回改了几条。"""
    with transaction(conn):
        cur = conn.execute("UPDATE jobs SET status = 'interrupted', finished_at = ?,"
                           " error = CASE WHEN error = '' THEN 'worker 没收尾就退出了' ELSE error END"
                           " WHERE status = 'running'", (_now(),))
        return cur.rowcount


def get(conn: sqlite3.Connection, job_id: str) -> Optional[dict]:
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return dict(row) if row else None


def recent(conn: sqlite3.Connection, limit: int = 20) -> list[dict]:
    limit = max(1, min(int(limit), 500))
    return [dict(r) for r in conn.execute("SELECT * FROM jobs ORDER BY started_at DESC, rowid DESC LIMIT ?",
                                          (limit,))]


def failure_streak(conn: sqlite3.Connection, sub_id: str, limit: int = 10) -> int:
    """这个订阅最近的任务里，从最新一条往前连着 failed 的条数（最多数到 limit）。还在跑的不算。"""
    n = 0
    for r in conn.execute("SELECT status FROM jobs WHERE sub_id = ? AND status != 'running'"
                          " ORDER BY started_at DESC, rowid DESC LIMIT ?", (sub_id, max(1, int(limit)))):
        if r["status"] != "failed":
            break
        n += 1
    return n
