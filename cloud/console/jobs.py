"""管理后台：任务和错误页（云端第 2 步方案 4.4 节第 5 行）。

- GET /jobs            最近的任务（jobs 表），可按状态筛（?status=，只认白名单里的值）；
                       失败（failed、interrupted）和「等补取」（pending_fetch > 0）的单列；
                       worker 的心跳（worker_state：上一次醒来、上一轮开始和结束）。

只读。这里的 SQL 只有 SELECT。按 4.2 节的边界不导入 cloud/worker/（jobs 表的写在 cloud/worker/jobs.py），
所以几条只读查询直接写在这里。错误原因经模板过滤器 scrub 输出（数据根目录换成占位），并自动转义。
"""

from __future__ import annotations

import sqlite3

from flask import request

from cloud.console.web import db, page
from cloud.public import admin_requests

STATUSES = ("running", "ok", "failed", "stopped", "interrupted")
PROBLEM_STATUSES = ("failed", "interrupted")
LIST_LIMIT = 100
PROBLEM_LIMIT = 50
FIELDS = ("id", "sub_id", "sub_name", "kind", "trigger", "status", "started_at", "finished_at", "found",
          "selected", "processed", "failed", "waiting", "pending_fetch", "error")
HEARTBEAT_KEYS = ("heartbeat", "round_started", "round_finished")
_COLS = ", ".join(FIELDS)


def _rows(cur) -> list[dict]:
    return [{k: r[k] for k in FIELDS} for r in cur]


def recent(conn: sqlite3.Connection, status: str = "", limit: int = LIST_LIMIT) -> list[dict]:
    if status:
        if status not in STATUSES:
            raise ValueError(status)
        return _rows(conn.execute(f"SELECT {_COLS} FROM jobs WHERE status = ?"
                                  " ORDER BY started_at DESC, rowid DESC LIMIT ?", (status, limit)))
    return _rows(conn.execute(f"SELECT {_COLS} FROM jobs ORDER BY started_at DESC, rowid DESC LIMIT ?", (limit,)))


def problems(conn: sqlite3.Connection, limit: int = PROBLEM_LIMIT) -> tuple[list[dict], list[dict]]:
    """(失败的, 等补取的)，各按开始时间倒排。"""
    failed = _rows(conn.execute(f"SELECT {_COLS} FROM jobs WHERE status IN ('failed', 'interrupted')"
                                " ORDER BY started_at DESC, rowid DESC LIMIT ?", (limit,)))
    waiting = _rows(conn.execute(f"SELECT {_COLS} FROM jobs WHERE pending_fetch > 0"
                                 " ORDER BY started_at DESC, rowid DESC LIMIT ?", (limit,)))
    return failed, waiting


def latest_by_sub(conn: sqlite3.Connection) -> dict[str, dict]:
    """每个订阅最近的一条任务：{订阅 id: 任务}。给订阅页的「上次检查」「最近一次结果」用。"""
    rows = conn.execute(
        f"SELECT {_COLS} FROM jobs j WHERE j.rowid = (SELECT j2.rowid FROM jobs j2 WHERE j2.sub_id = j.sub_id"
        " ORDER BY j2.started_at DESC, j2.rowid DESC LIMIT 1)")
    return {r["sub_id"]: {k: r[k] for k in FIELDS} for r in rows}


def heartbeat(conn: sqlite3.Connection) -> dict:
    state = admin_requests.worker_state(conn)
    return {k: state.get(k, {}).get("at") for k in HEARTBEAT_KEYS}


def list_jobs():
    status = request.args.get("status", "")
    if status not in STATUSES:
        status = ""
    conn = db()
    failed, waiting = problems(conn)
    return page("jobs.html", jobs=recent(conn, status), status=status, statuses=STATUSES, failed=failed,
                waiting=waiting, beat=heartbeat(conn))


ROUTES = [
    ("/jobs", "jobs_list", list_jobs, ["GET"]),
]
