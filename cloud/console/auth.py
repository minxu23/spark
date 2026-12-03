"""管理后台的登录、退出、身份核对（云端第 2 步方案 4.3 节「身份」「登录」）。

- 只有 role = 'admin'、status = 'active' 的账号能登录。邮箱不存在、密码不对、不是管理员、账号停用：
  一律 LoginFailed，同一句话。邮箱不存在时也算一次假哈希；不是管理员时照样先核对密码，耗时一样。
- 登录成功发 kind = 'console' 的会话（cloud/accounts/sessions：30 分钟不用失效，最长 12 小时，库里只存哈希）。
- 限速：同一来源加邮箱 15 分钟错 5 次（cloud/accounts/ratelimit，用途是 console-login，跟接口的 login 分开记）。
  进程里另有一个总数上限，在 app.py 里（cloud/api/guard.SourceLimiter）。
- current_admin()：每次请求都查库。会话要是 console 种类、有效，账号当下是 admin 且 active。
  角色被降成 user、账号停用、改密码以后，下一次请求就失效。

这里不改 cloud/accounts/service.py（第 3 批在改）。按邮箱取整行用 store.get_row（含密码哈希，只在这里核对，
不往外传）。
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from cloud.accounts import passwords, ratelimit, sessions, store
from cloud.accounts.common import audit, now as _now
from cloud.accounts.ratelimit import RateLimited
from cloud.db.connection import transaction

__all__ = ["login", "logout", "current_admin", "LoginFailed", "RateLimited", "LOGIN_FAILED_MESSAGE",
           "RATE_PURPOSE"]

LOGIN_FAILED_MESSAGE = "邮箱或密码不对"
RATE_PURPOSE = "console-login"
DEVICE_NAME = "管理后台"
ADMIN_ROLE = "admin"


class LoginFailed(Exception):
    def __init__(self):
        super().__init__(LOGIN_FAILED_MESSAGE)


def _verify_or_fail(row: Optional[sqlite3.Row], password: str) -> None:
    if row is None:
        passwords.dummy_verify(password)
        raise LoginFailed()
    ok = passwords.verify_password(password, row["password_hash"])
    if not ok or row["status"] != "active" or row["role"] != ADMIN_ROLE:
        raise LoginFailed()


def login(conn: sqlite3.Connection, email: str, password: str, source: str = "",
          now: Optional[int] = None) -> tuple[str, sessions.Issued]:
    """管理员邮箱加密码登录。返回 (账号 id, 新的 console 会话)。失败抛 LoginFailed 或 RateLimited。"""
    t = _now(now)
    if not isinstance(email, str) or not isinstance(password, str):
        raise LoginFailed()
    attempt = ratelimit.reserve(conn, ratelimit.key(RATE_PURPOSE, source, email), now=t)
    row = store.get_row(conn, email)
    _verify_or_fail(row, password)
    with transaction(conn):
        cur = conn.execute("SELECT password_hash, status, role FROM accounts WHERE id = ?", (row["id"],)).fetchone()
        if (cur is None or cur["password_hash"] != row["password_hash"] or cur["status"] != "active"
                or cur["role"] != ADMIN_ROLE):
            raise LoginFailed()                            # 核对之后密码被换了、账号被停用或降级了
        issued = sessions.issue(conn, row["id"], DEVICE_NAME, now=t, in_transaction=True, kind="console")
        audit(conn, row["id"], "console.login", row["id"], f"session={issued.session_id}", at=t)
        ratelimit.release(conn, attempt, in_transaction=True)
    return row["id"], issued


def current_admin(conn: sqlite3.Connection, token: Optional[str],
                  now: Optional[int] = None) -> Optional[sessions.Session]:
    """有效的 console 会话，且账号当下是 active 的 admin，返回 Session；否则 None。不说是哪一条。"""
    if not isinstance(token, str) or not token:
        return None
    s = sessions.validate(conn, token, now=now, kind="console")
    if s is None or s.kind != "console" or s.role != ADMIN_ROLE:
        return None
    return s


def logout(conn: sqlite3.Connection, session: sessions.Session, now: Optional[int] = None) -> None:
    """作废这个 console 会话，记一条审计。"""
    t = _now(now)
    if sessions.revoke(conn, session.session_id, now=t):
        with transaction(conn):
            audit(conn, session.account_id, "console.logout", session.account_id,
                  f"session={session.session_id}", at=t)
