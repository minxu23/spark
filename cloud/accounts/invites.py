"""邀请码（云端第 1 步方案 5.4 节）。

- 管理命令发。绑一个邮箱，一次有效，默认 7 天过期。
- 邀请码：secrets.token_urlsafe(16)，128 位随机数。原文只在 create() 的返回值里出现一次；库里只存 SHA-256。
- 核对失败一律抛 InviteInvalid，对外只说「邀请码无效」，不说是没有、过期、用过、作废还是邮箱不对。
  reason 只给测试和审计用，不要放进接口返回。
- 用掉：redeem() 必须在调用方的写事务里调。它用「used_at 为空才更新」的条件写，
  只有一个调用能成功，两个请求同时用同一个码时另一个失败。
"""

from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass
from typing import Optional

from cloud.accounts.common import ADMIN_ACTOR, audit, new_id, normalize_email, now as _now, same_hash, secret_hash
from cloud.db.connection import transaction

DEFAULT_DAYS = 7
MAX_DAYS = 30
MAX_CODE_LENGTH = 128
PUBLIC_MESSAGE = "邀请码无效"


class InviteInvalid(Exception):
    def __init__(self, reason: str):
        super().__init__(PUBLIC_MESSAGE)
        self.reason = reason


@dataclass(frozen=True)
class CreatedInvite:
    code: str             # 原文，只给调用方这一次
    invite_id: str
    email: str
    expires_at: int

    def __repr__(self) -> str:
        return f"CreatedInvite(invite_id={self.invite_id!r}, email={self.email!r}, expires_at={self.expires_at}, code=<隐藏>)"


def create(conn: sqlite3.Connection, email: str, days: int = DEFAULT_DAYS, created_by: str = ADMIN_ACTOR,
           now: Optional[int] = None) -> CreatedInvite:
    addr = normalize_email(email)
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= MAX_DAYS:
        raise ValueError(f"有效天数要在 1 到 {MAX_DAYS} 之间")
    t = _now(now)
    code = secrets.token_urlsafe(16)
    iid = new_id()
    expires = t + days * 24 * 3600
    with transaction(conn):
        conn.execute("INSERT INTO invites (id, code_hash, email, created_by, created_at, expires_at)"
                     " VALUES (?, ?, ?, ?, ?, ?)", (iid, secret_hash(code), addr, created_by, t, expires))
        audit(conn, created_by, "invite.create", addr, f"invite={iid}", at=t)
    return CreatedInvite(code=code, invite_id=iid, email=addr, expires_at=expires)


def _lookup(conn: sqlite3.Connection, code: str):
    if not isinstance(code, str) or not code.strip() or len(code) > MAX_CODE_LENGTH:
        return None
    digest = secret_hash(code.strip())
    row = conn.execute("SELECT * FROM invites WHERE code_hash = ?", (digest,)).fetchone()
    if row is None or not same_hash(row["code_hash"], digest):
        return None
    return row


def check(conn: sqlite3.Connection, code: str, email: str, now: Optional[int] = None):
    """邀请码对这个邮箱还能用，返回那一行；不能用抛 InviteInvalid。不改库。"""
    try:
        addr = normalize_email(email)
    except ValueError:
        raise InviteInvalid("email") from None
    row = _lookup(conn, code)
    if row is None:
        raise InviteInvalid("unknown")
    if row["used_at"] is not None:
        raise InviteInvalid("used")
    if row["revoked_at"] is not None:
        raise InviteInvalid("revoked")
    if int(row["expires_at"]) <= _now(now):
        raise InviteInvalid("expired")
    if row["email"] != addr:
        raise InviteInvalid("email")
    return row


def redeem(conn: sqlite3.Connection, code: str, email: str, account_id: str, now: Optional[int] = None) -> str:
    """在调用方的写事务里用掉邀请码，返回邀请码的 id。不能用抛 InviteInvalid（调用方回滚）。"""
    if not conn.in_transaction:
        raise RuntimeError("redeem() 要在写事务里调")
    t = _now(now)
    row = check(conn, code, email, now=t)
    cur = conn.execute("UPDATE invites SET used_at = ?, used_by = ? WHERE id = ? AND used_at IS NULL"
                       " AND revoked_at IS NULL AND expires_at > ?", (t, account_id, row["id"], t))
    if cur.rowcount != 1:
        raise InviteInvalid("used")
    return row["id"]


def revoke(conn: sqlite3.Connection, invite_id: str, actor: str = ADMIN_ACTOR, now: Optional[int] = None) -> bool:
    t = _now(now)
    with transaction(conn):
        cur = conn.execute("UPDATE invites SET revoked_at = ? WHERE id = ? AND used_at IS NULL AND revoked_at IS NULL",
                           (t, invite_id))
        if cur.rowcount == 1:
            audit(conn, actor, "invite.revoke", "", f"invite={invite_id}", at=t)
        return cur.rowcount == 1


def list_all(conn: sqlite3.Connection, now: Optional[int] = None) -> list[dict]:
    """列出邀请码（不含哈希）。status：unused / used / revoked / expired。"""
    t = _now(now)
    out = []
    for row in conn.execute("SELECT id, email, created_at, expires_at, used_at, revoked_at FROM invites"
                            " ORDER BY created_at DESC, id"):
        if row["used_at"] is not None:
            status = "used"
        elif row["revoked_at"] is not None:
            status = "revoked"
        elif int(row["expires_at"]) <= t:
            status = "expired"
        else:
            status = "unused"
        out.append({"id": row["id"], "email": row["email"], "created_at": row["created_at"],
                    "expires_at": row["expires_at"], "status": status})
    return out
