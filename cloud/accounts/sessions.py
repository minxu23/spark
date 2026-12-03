"""会话令牌（云端第 1 步方案 5.3 节）。

- 令牌：secrets.token_urlsafe(32)，256 位随机数。原文只在 issue() 的返回值里出现一次。
- 库里只存 SHA-256；按哈希查到以后再用 hmac.compare_digest 核对。
- 有效 90 天；用一次往后顺延（为了少写库，距上次记录超过 TOUCH_EVERY 秒才写）。
- 下面任何一条成立，令牌无效，validate() 一律返回 None，不说是哪一条：
  过期、被作废、账号被停用、账号的 auth_epoch 变了（改密码、重设密码、停用、改角色都会加一）、
  会话的种类跟调用方要的不一样。

会话分两种（云端第 2 步方案 4.3 节，迁移 0003 的 sessions.kind）：
- api：接口令牌。规则同上（90 天，用一次顺延）。issue、validate 不写 kind 时就是它，第 1 步的行为不变。
- console：管理后台的浏览器会话。30 分钟不用就失效，从发放起最长 12 小时，顺延不超过这个上限。
  为了让「30 分钟」不被少写库的间隔拖长太多，距上次记录超过 CONSOLE_TOUCH_EVERY 秒就写。
两种互相不能代用：validate(kind='api') 不认 console 会话，反过来也一样。
"""

from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass
from typing import Optional

from cloud.accounts.common import new_id, now as _now, same_hash, secret_hash
from cloud.db.connection import transaction

TTL_SECONDS = 90 * 24 * 3600
API_MAX_SECONDS = 180 * 24 * 3600   # api 会话从发放起最长 180 天，常用也要重新登录（2026-12-03 用户定）
TOUCH_EVERY = 300
MAX_TOKEN_LENGTH = 256
MAX_DEVICE_NAME = 100

KINDS = ("api", "console")
CONSOLE_IDLE_SECONDS = 30 * 60
CONSOLE_MAX_SECONDS = 12 * 3600
CONSOLE_TOUCH_EVERY = 60


@dataclass(frozen=True)
class Issued:
    token: str            # 原文，只给调用方这一次
    session_id: str
    expires_at: int

    def __repr__(self) -> str:   # 防止原文随对象进日志、报错
        return f"Issued(session_id={self.session_id!r}, expires_at={self.expires_at}, token=<隐藏>)"


@dataclass(frozen=True)
class Session:
    session_id: str
    account_id: str
    email: str
    role: str
    device_name: str
    expires_at: int
    kind: str = "api"


def _kind(kind) -> str:
    if kind not in KINDS:
        raise ValueError(f"会话种类只能是 {', '.join(KINDS)}")
    return kind


def _first_expiry(kind: str, t: int) -> int:
    if kind == "console":
        return t + min(CONSOLE_IDLE_SECONDS, CONSOLE_MAX_SECONDS)
    return t + TTL_SECONDS


def _touched_expiry(kind: str, t: int, created_at: int) -> int:
    """用一次以后的新到期时刻。console 不超过发放后 CONSOLE_MAX_SECONDS，api 不超过发放后 API_MAX_SECONDS。"""
    if kind == "console":
        return min(t + CONSOLE_IDLE_SECONDS, created_at + CONSOLE_MAX_SECONDS)
    return min(t + TTL_SECONDS, created_at + API_MAX_SECONDS)


def _touch_every(kind: str) -> int:
    return CONSOLE_TOUCH_EVERY if kind == "console" else TOUCH_EVERY


def _device(name) -> str:
    text = name.strip() if isinstance(name, str) else ""
    return "".join(ch for ch in text if ch.isprintable())[:MAX_DEVICE_NAME]


def issue(conn: sqlite3.Connection, account_id: str, device_name: str = "", now: Optional[int] = None,
          *, in_transaction: bool = False, kind: str = "api") -> Issued:
    """给一个有效账号发令牌。账号不存在或已停用，抛 ValueError。kind 是会话种类（api 或 console）。"""
    kind = _kind(kind)
    t = _now(now)
    expires = _first_expiry(kind, t)
    token = secrets.token_urlsafe(32)
    sid = new_id()

    def work():
        row = conn.execute("SELECT status, auth_epoch FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if row is None or row["status"] != "active":
            raise ValueError("账号不存在或已停用")
        conn.execute("INSERT INTO sessions (id, token_hash, account_id, auth_epoch, device_name, created_at,"
                     " last_used_at, expires_at, kind) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (sid, secret_hash(token), account_id, int(row["auth_epoch"]), _device(device_name),
                      t, t, expires, kind))

    if in_transaction:
        work()
    else:
        with transaction(conn):
            work()
    return Issued(token=token, session_id=sid, expires_at=expires)


def validate(conn: sqlite3.Connection, token: str, now: Optional[int] = None, *,
             kind: str = "api") -> Optional[Session]:
    """令牌有效、且会话种类是 kind，返回 Session，并顺延到期时间；否则返回 None。"""
    kind = _kind(kind)
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_LENGTH:
        return None
    t = _now(now)
    digest = secret_hash(token)
    row = conn.execute(
        "SELECT s.id, s.token_hash, s.account_id, s.auth_epoch, s.device_name, s.created_at, s.last_used_at,"
        " s.expires_at, s.revoked_at, s.kind, a.email, a.role, a.status, a.auth_epoch AS account_epoch"
        " FROM sessions s JOIN accounts a ON a.id = s.account_id WHERE s.token_hash = ?", (digest,)).fetchone()
    if row is None or not same_hash(row["token_hash"], digest) or row["kind"] != kind:
        return None
    if (row["revoked_at"] is not None or int(row["expires_at"]) <= t or row["status"] != "active"
            or int(row["auth_epoch"]) != int(row["account_epoch"])):
        return None
    expires = int(row["expires_at"])
    new_expires = _touched_expiry(kind, t, int(row["created_at"]))
    if t - int(row["last_used_at"]) >= _touch_every(kind) and new_expires > expires:
        # 顺延是附带的写入：等不到写锁（别的进程长时间写）就跳过，这次照常放行，下次再顺延。
        # 条件里再核一次：两次查库之间被作废的，不顺延，也不放行。
        try:
            with transaction(conn):
                n = conn.execute("UPDATE sessions SET last_used_at = ?, expires_at = ?"
                                 " WHERE id = ? AND revoked_at IS NULL AND expires_at > ?",
                                 (t, new_expires, row["id"], t)).rowcount
            if n != 1:
                return None
            expires = new_expires
        except sqlite3.OperationalError:
            pass
    return Session(session_id=row["id"], account_id=row["account_id"], email=row["email"], role=row["role"],
                   device_name=row["device_name"], expires_at=expires, kind=kind)


def revoke(conn: sqlite3.Connection, session_id: str, now: Optional[int] = None) -> bool:
    """作废一个会话（退出登录）。原来就无效的返回 False。"""
    with transaction(conn):
        cur = conn.execute("UPDATE sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                           (_now(now), session_id))
        return cur.rowcount == 1


def revoke_all(conn: sqlite3.Connection, account_id: str, now: Optional[int] = None,
               *, in_transaction: bool = False) -> int:
    """作废一个账号的全部会话，返回作废了几个。"""
    sql = "UPDATE sessions SET revoked_at = ? WHERE account_id = ? AND revoked_at IS NULL"
    if in_transaction:
        return conn.execute(sql, (_now(now), account_id)).rowcount
    with transaction(conn):
        return conn.execute(sql, (_now(now), account_id)).rowcount
