"""账号表的存取（云端第 1 步方案第 3 节）。

这里只管表，不算哈希（哈希慢，不放在写事务里算）。密码哈希由调用方先算好传进来。
停用账号、换密码、改角色时：auth_epoch 加一，并作废这个账号的全部会话（两道保险，见 sessions.py）。
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from cloud.accounts import sessions
from cloud.accounts.common import ADMIN_ACTOR, audit, new_id, normalize_email, now as _now
from cloud.db.connection import transaction

ROLES = ("admin", "editor", "user")
# 角色（v0.3 第 d 批，方案 6a.6）：admin 系统管理员（全集）；editor 内容管理员（管理后台只有订阅、广场审核、只读的任务和花费，
# 同时也是普通用户，能用接口）；user 普通用户。
CONSOLE_ROLES = ("admin", "editor")        # 能登录管理后台的
APP_ROLES = ("user", "editor")             # 能用接口（手机、Mac）的「普通用户」


class AccountExists(Exception):
    pass


class AccountNotFound(Exception):
    pass


def _public(row: sqlite3.Row) -> dict:
    """对外可见的字段。不含密码哈希。"""
    return {"id": row["id"], "email": row["email"], "role": row["role"], "status": row["status"],
            "created_at": row["created_at"], "password_changed_at": row["password_changed_at"],
            "disabled_at": row["disabled_at"], "nickname": row["nickname"]}


def get_row(conn: sqlite3.Connection, email: str) -> Optional[sqlite3.Row]:
    """按邮箱取整行（含密码哈希，只给本包用）。邮箱格式不对返回 None。"""
    try:
        addr = normalize_email(email)
    except ValueError:
        return None
    return conn.execute("SELECT * FROM accounts WHERE email = ?", (addr,)).fetchone()


def get(conn: sqlite3.Connection, email: str) -> Optional[dict]:
    row = get_row(conn, email)
    return _public(row) if row is not None else None


def list_all(conn: sqlite3.Connection) -> list[dict]:
    return [_public(r) for r in conn.execute("SELECT * FROM accounts ORDER BY created_at, email")]


def insert(conn: sqlite3.Connection, email: str, password_hash: str, role: str = "user",
           actor: str = ADMIN_ACTOR, now: Optional[int] = None) -> str:
    """建账号，返回 id。要在调用方的写事务里调。邮箱已有抛 AccountExists。"""
    if not conn.in_transaction:
        raise RuntimeError("insert() 要在写事务里调")
    if role not in ROLES:
        raise ValueError(f"角色只能是 {', '.join(ROLES)}")
    addr = normalize_email(email)
    t = _now(now)
    aid = new_id()
    if conn.execute("SELECT 1 FROM accounts WHERE email = ?", (addr,)).fetchone():
        raise AccountExists(addr)
    conn.execute("INSERT INTO accounts (id, email, password_hash, role, status, auth_epoch, created_at,"
                 " password_changed_at) VALUES (?, ?, ?, ?, 'active', 0, ?, ?)",
                 (aid, addr, password_hash, role, t, t))
    audit(conn, actor, "account.create", aid, f"role={role}", at=t)
    return aid


def replace_password(conn: sqlite3.Connection, account_id: str, new_hash: str, actor: str,
                     now: Optional[int] = None, *, expect_hash: Optional[str] = None,
                     action: str = "account.password") -> int:
    """换密码哈希：auth_epoch 加一，作废全部会话。要在调用方的写事务里调。返回作废的会话数。

    expect_hash：只有库里现在的哈希还等于它时才换（调用方核对旧密码以后，别人可能已经改过）。
    """
    if not conn.in_transaction:
        raise RuntimeError("replace_password() 要在写事务里调")
    t = _now(now)
    sql = ("UPDATE accounts SET password_hash = ?, password_changed_at = ?, auth_epoch = auth_epoch + 1"
           " WHERE id = ?")
    args = [new_hash, t, account_id]
    if expect_hash is not None:
        sql += " AND password_hash = ?"
        args.append(expect_hash)
    if conn.execute(sql, args).rowcount != 1:
        raise AccountNotFound(account_id)
    n = sessions.revoke_all(conn, account_id, now=t, in_transaction=True)
    audit(conn, actor, action, account_id, f"sessions_revoked={n}", at=t)
    return n


def set_status(conn: sqlite3.Connection, email: str, status: str, actor: str = ADMIN_ACTOR,
               now: Optional[int] = None) -> dict:
    """停用（disabled）或恢复（active）账号。停用时 auth_epoch 加一并作废全部会话。返回改后的账号。"""
    if status not in ("active", "disabled"):
        raise ValueError("状态只能是 active 或 disabled")
    t = _now(now)
    with transaction(conn):
        row = get_row(conn, email)
        if row is None or row["closed_at"] is not None:      # 已清除的账号（墓碑）不能再改状态
            raise AccountNotFound(email)
        if status == "disabled":
            conn.execute("UPDATE accounts SET status = 'disabled', disabled_at = ?, auth_epoch = auth_epoch + 1"
                         " WHERE id = ?", (t, row["id"]))
            n = sessions.revoke_all(conn, row["id"], now=t, in_transaction=True)
            audit(conn, actor, "account.disable", row["id"], f"sessions_revoked={n}", at=t)
        else:
            conn.execute("UPDATE accounts SET status = 'active', disabled_at = NULL WHERE id = ?", (row["id"],))
            audit(conn, actor, "account.enable", row["id"], at=t)
        return _public(conn.execute("SELECT * FROM accounts WHERE id = ?", (row["id"],)).fetchone())


def set_role(conn: sqlite3.Connection, email: str, role: str, actor: str = ADMIN_ACTOR,
             now: Optional[int] = None) -> dict:
    """改角色（admin、editor 或 user）。auth_epoch 加一并作废这个账号的全部会话（两种会话都作废）。
    改成 user 时清掉两步验证（totp_secret_enc、totp_last_step）：以后再升回管理员要重新 totp-setup（审查 12-07）。
    角色没变也照样作废，结果可预期。只给主机上的命令用（云端第 2 步方案 4.3 节：后台不能改角色）。
    返回改后的账号。"""
    if role not in ROLES:
        raise ValueError(f"角色只能是 {', '.join(ROLES)}")
    t = _now(now)
    with transaction(conn):
        row = get_row(conn, email)
        if row is None:
            raise AccountNotFound(email)
        conn.execute("UPDATE accounts SET role = ?, auth_epoch = auth_epoch + 1 WHERE id = ?", (role, row["id"]))
        n = sessions.revoke_all(conn, row["id"], now=t, in_transaction=True)
        totp_cleared = 0
        if role == "user":
            totp_cleared = conn.execute("UPDATE accounts SET totp_secret_enc = NULL, totp_last_step = NULL WHERE id = ?"
                                        " AND (totp_secret_enc IS NOT NULL OR totp_last_step IS NOT NULL)",
                                        (row["id"],)).rowcount
        audit(conn, actor, "account.set_role", row["id"],
              f"from={row['role']} to={role} sessions_revoked={n}"
              + (f" totp_cleared={totp_cleared}" if role == "user" else ""), at=t)
        return _public(conn.execute("SELECT * FROM accounts WHERE id = ?", (row["id"],)).fetchone())


def revoke_sessions(conn: sqlite3.Connection, email: str, actor: str = ADMIN_ACTOR,
                    now: Optional[int] = None) -> int:
    """作废一个账号的全部会话（不动密码）。返回作废了几个。"""
    t = _now(now)
    with transaction(conn):
        row = get_row(conn, email)
        if row is None:
            raise AccountNotFound(email)
        n = sessions.revoke_all(conn, row["id"], now=t, in_transaction=True)
        audit(conn, actor, "session.revoke_all", row["id"], f"sessions_revoked={n}", at=t)
        return n
