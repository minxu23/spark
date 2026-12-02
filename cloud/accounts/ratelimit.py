"""登录限速（云端第 1 步方案 5.4 节）：同一来源加邮箱，15 分钟内错 5 次，回「稍后再试」。

- 键：SHA-256(用途|来源|邮箱)。邮箱先规整（大小写、空白不同算同一个），来源原样。库里不存原样的来源和邮箱。
- 先占一次再核对：reserve() 在写事务里数窗口里的次数，满了就抛 RateLimited，没满就先记一次。
  核对成功后 release() 删掉这一次。这样并发的请求不能都赶在第一次失败记下来之前通过。
- 窗口外的记录在 reserve() 里顺手删掉。
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from cloud.accounts.common import now as _now, secret_hash
from cloud.db.connection import transaction

WINDOW_SECONDS = 15 * 60
MAX_FAILURES = 5
RETRY_MESSAGE = "尝试次数太多，请稍后再试"


class RateLimited(Exception):
    def __init__(self, retry_after: int):
        super().__init__(RETRY_MESSAGE)
        self.retry_after = max(1, int(retry_after))


def key(purpose: str, source: str, email: str) -> str:
    folded = (email or "").strip().lower()
    return secret_hash(f"{purpose}|{source or ''}|{folded}")


def reserve(conn: sqlite3.Connection, key_hash: str, now: Optional[int] = None) -> int:
    """记一次尝试并返回它的行号。窗口里已经有 MAX_FAILURES 次，抛 RateLimited，不记。"""
    t = _now(now)
    start = t - WINDOW_SECONDS
    with transaction(conn):
        conn.execute("DELETE FROM login_attempts WHERE at <= ?", (start,))
        rows = conn.execute("SELECT at FROM login_attempts WHERE key_hash = ? AND at > ? ORDER BY at",
                            (key_hash, start)).fetchall()
        if len(rows) >= MAX_FAILURES:
            oldest = int(rows[-MAX_FAILURES]["at"])
            raise RateLimited(oldest + WINDOW_SECONDS - t)
        cur = conn.execute("INSERT INTO login_attempts (key_hash, at) VALUES (?, ?)", (key_hash, t))
        return int(cur.lastrowid)


def release(conn: sqlite3.Connection, attempt_id: int, *, in_transaction: bool = False) -> None:
    """核对成功：删掉 reserve() 记的那一次。之前的失败记录留着，照样算数。
    in_transaction：在调用方的写事务里删（跟发令牌放在同一个事务，不会令牌发了、删记录却失败）。"""
    if in_transaction:
        conn.execute("DELETE FROM login_attempts WHERE id = ?", (attempt_id,))
        return
    with transaction(conn):
        conn.execute("DELETE FROM login_attempts WHERE id = ?", (attempt_id,))
