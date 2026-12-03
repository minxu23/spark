"""关注关系：follows 表的存取（云端第 2 步方案 2.3、2.5、3.2 节）。

- 一行是「一个账号对一个公共订阅」。取消关注不删行，只记 unfollowed_at：
  留着才分得清「没表过态」和「取消过」。
- follow()：正关注着的不动，返回 False（订阅拿掉了也一样）。别的情况订阅必须在 public_catalog 里
  且是 active，否则抛 NotFollowable。没有行就插一行（source = 'user'）；取消过的行把 unfollowed_at 清掉、
  source 改成 'user'。重复调结果一样。
- unfollow()：正关注着的记上 unfollowed_at；没关注过、已取消过的不动。重复调结果一样。
- apply_defaults()：给一个账号插入当时全部「默认且 active」订阅的关注行（source = 'default'）。
  已经有行的（正关注着的、取消过的）一律不动，所以取消过的不会被重新套上。
  注册时在注册的事务里调（in_transaction=True）；主机上的 admin follow apply-defaults 也调它。
- 订阅被拿掉（removed）以后，关注行留着。following() 照样列出它，由调用方决定怎么显示。

账号只由调用方传进来（接口里取自令牌）。这里不查账号状态，外键保证账号存在。
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from cloud.accounts.common import now as _now
from cloud.db.connection import transaction

SOURCES = ("default", "user")


class NotFollowable(Exception):
    """订阅不在公共目录里，或已经拿掉。"""


def _sub_id(sub_id) -> str:
    if not isinstance(sub_id, str) or not sub_id:
        raise NotFollowable(sub_id)
    return sub_id


def follow(conn: sqlite3.Connection, account_id: str, sub_id: str, now: Optional[int] = None) -> bool:
    """关注。返回这次有没有改动（原来就关注着返回 False）。"""
    sub_id = _sub_id(sub_id)
    t = _now(now)
    with transaction(conn):
        row = conn.execute("SELECT unfollowed_at FROM follows WHERE account_id = ? AND sub_id = ?",
                           (account_id, sub_id)).fetchone()
        if row is not None and row["unfollowed_at"] is None:
            return False
        ok = conn.execute("SELECT 1 FROM public_catalog WHERE sub_id = ? AND status = 'active'",
                          (sub_id,)).fetchone()
        if ok is None:
            raise NotFollowable(sub_id)
        if row is None:
            conn.execute("INSERT INTO follows (account_id, sub_id, source, followed_at) VALUES (?, ?, 'user', ?)",
                         (account_id, sub_id, t))
            return True
        conn.execute("UPDATE follows SET source = 'user', followed_at = ?, unfollowed_at = NULL"
                     " WHERE account_id = ? AND sub_id = ?", (t, account_id, sub_id))
        return True


def unfollow(conn: sqlite3.Connection, account_id: str, sub_id: str, now: Optional[int] = None) -> bool:
    """取消关注。返回这次有没有改动（没关注过、已取消过返回 False）。订阅在不在目录里都行。"""
    if not isinstance(sub_id, str) or not sub_id:
        return False
    with transaction(conn):
        n = conn.execute("UPDATE follows SET unfollowed_at = ? WHERE account_id = ? AND sub_id = ?"
                         " AND unfollowed_at IS NULL", (_now(now), account_id, sub_id)).rowcount
    return n == 1


def following(conn: sqlite3.Connection, account_id: str) -> list[str]:
    """这个账号正关注着的订阅 id（含已被拿掉的），按关注时间排。"""
    rows = conn.execute("SELECT sub_id FROM follows WHERE account_id = ? AND unfollowed_at IS NULL"
                        " ORDER BY followed_at, sub_id", (account_id,))
    return [r["sub_id"] for r in rows]


def rows(conn: sqlite3.Connection, account_id: str) -> list[dict]:
    """这个账号的全部关注行（含取消过的）。"""
    out = conn.execute("SELECT sub_id, source, followed_at, unfollowed_at FROM follows WHERE account_id = ?"
                       " ORDER BY followed_at, sub_id", (account_id,))
    return [dict(r) for r in out]


def apply_defaults(conn: sqlite3.Connection, account_id: str, now: Optional[int] = None,
                   *, in_transaction: bool = False) -> list[str]:
    """套默认关注。返回这次新插入的订阅 id。见模块说明。"""
    t = _now(now)

    def work() -> list[str]:
        subs = [r["sub_id"] for r in conn.execute(
            "SELECT c.sub_id FROM public_catalog c WHERE c.is_default = 1 AND c.status = 'active'"
            " AND NOT EXISTS (SELECT 1 FROM follows f WHERE f.account_id = ? AND f.sub_id = c.sub_id)"
            " ORDER BY c.added_at, c.sub_id", (account_id,))]
        for sid in subs:
            conn.execute("INSERT INTO follows (account_id, sub_id, source, followed_at) VALUES (?, ?, 'default', ?)",
                         (account_id, sid, t))
        return subs

    if in_transaction:
        if not conn.in_transaction:
            raise RuntimeError("in_transaction=True 时要在写事务里调")
        return work()
    with transaction(conn):
        return work()
