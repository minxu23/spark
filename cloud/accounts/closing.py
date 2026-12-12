"""账号注销（v0.7 批 7c，docs/云端规格/v0.7-社交与数据主权.md 第五节）。

流程：申请（request）→ 30 天等待期（可取消 cancel）→ worker 到期清除（due / claim / purge_files / finish）。
清除是一件会删文件的事，所以顺序固定：
  1. claim：一个事务里再核对「到期、没清除过」，写 purging_at。写了以后不能取消。
  2. purge_files：拿库锁，删 users/<id>/ 整个目录；目录不在也算成功。
  3. finish：一个事务里删数据库里的个人数据，账号改成墓碑（邮箱换成 closed-<id>@closed.invalid，密码哈希 '!'，status disabled）。
  worker 在 2 之后崩溃，purging_at 已经有值：下一轮 due() 还会列出它，2 和 3 都能重做。
已发布到广场的剪藏留下（不带署名）。日志和审计只写账号 id，不写邮箱。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from typing import Optional

from cloud.accounts import sessions
from cloud.accounts.common import audit, now as _now
from cloud.db.connection import transaction
from cloud.private import vaults

CLOSING_DAYS = 30
DAY = 86400
NICKNAME_HISTORY_DAYS = 90
TOMBSTONE_DOMAIN = "closed.invalid"


class ClosingError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _err(status: int, code: str, message: str) -> ClosingError:
    return ClosingError(status, code, message)


def confirm_password(conn: sqlite3.Connection, account_id: str, password, source: str = "",
                     now: Optional[int] = None) -> None:
    """注销、取消注销前核对本人密码。限速同改密码（错多了抛 RateLimited）。不对抛 ClosingError 403 wrong_password。"""
    from cloud.accounts import passwords, ratelimit
    t = _now(now)
    attempt = ratelimit.reserve(conn, ratelimit.key("closing", source, account_id), now=t)
    row = conn.execute("SELECT password_hash FROM accounts WHERE id = ?", (account_id,)).fetchone()
    ok = isinstance(password, str) and row is not None and passwords.verify_password(password, row["password_hash"])
    if not ok:
        raise _err(403, "wrong_password", "密码不对")
    ratelimit.release(conn, attempt)


def purge_at(closing_at: int) -> int:
    return int(closing_at) + CLOSING_DAYS * DAY


def info(conn: sqlite3.Connection, account_id: str) -> Optional[dict]:
    """注销状态：没申请返回 None。"""
    row = conn.execute("SELECT closing_at, closing_by, purging_at FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if row is None or row["closing_at"] is None:
        return None
    return {"at": int(row["closing_at"]), "purge_at": purge_at(row["closing_at"]),
            "by": "self" if row["closing_by"] == account_id else "admin"}


def _other_normal_admins(conn: sqlite3.Connection, account_id: str) -> int:
    return conn.execute("SELECT COUNT(*) FROM accounts WHERE role = 'admin' AND status = 'active' AND id != ?"
                        " AND closing_at IS NULL AND closed_at IS NULL", (account_id,)).fetchone()[0]


def request(conn: sqlite3.Connection, account_id: str, *, actor_id: str, keep_session: Optional[str] = None,
            now: Optional[int] = None) -> dict:
    """发起注销。actor_id 是自己：本人发起（保留 keep_session，别的会话作废，不加 auth_epoch）；是别人：管理员发起
    （auth_epoch 加一，全部会话作废）。返回 {"at", "purge_at", "by"}。"""
    t = _now(now)
    own = actor_id == account_id
    with transaction(conn):
        row = conn.execute("SELECT id, role, status, closing_at, closed_at FROM accounts WHERE id = ?",
                           (account_id,)).fetchone()
        if row is None or row["closed_at"] is not None:
            raise _err(404, "not_found", "没有这个账号")
        if row["closing_at"] is not None:
            raise _err(409, "already_closing", "这个账号已经在注销中")
        if row["role"] == "admin" and row["status"] == "active" and _other_normal_admins(conn, account_id) == 0:
            raise _err(409, "last_admin", "最后一个正常的管理员不能注销")
        conn.execute("UPDATE accounts SET closing_at = ?, closing_by = ? WHERE id = ?", (t, actor_id, account_id))
        if own:
            n = conn.execute("UPDATE sessions SET revoked_at = ? WHERE account_id = ? AND revoked_at IS NULL"
                             " AND id != ?", (t, account_id, keep_session or "")).rowcount
        else:
            conn.execute("UPDATE accounts SET auth_epoch = auth_epoch + 1 WHERE id = ?", (account_id,))
            n = sessions.revoke_all(conn, account_id, now=t, in_transaction=True)
        conn.execute("UPDATE private_feeds SET enabled = 0 WHERE account_id = ?", (account_id,))
        conn.execute("DELETE FROM private_report_jobs WHERE account_id = ? AND status = 'queued'", (account_id,))
        audit(conn, actor_id, "account.closing.request", account_id,
              f"by={'self' if own else 'admin'} sessions_revoked={n}", at=t)
    return {"at": t, "purge_at": purge_at(t), "by": "self" if own else "admin"}


def cancel(conn: sqlite3.Connection, account_id: str, *, actor_id: str, now: Optional[int] = None) -> None:
    t = _now(now)
    with transaction(conn):
        row = conn.execute("SELECT closing_at, purging_at, closed_at FROM accounts WHERE id = ?",
                           (account_id,)).fetchone()
        if row is None or row["closed_at"] is not None:
            raise _err(404, "not_found", "没有这个账号")
        if row["closing_at"] is None:
            raise _err(409, "not_closing", "这个账号没有在注销")
        if row["purging_at"] is not None:
            raise _err(409, "already_purging", "已经开始清除，不能取消")
        conn.execute("UPDATE accounts SET closing_at = NULL, closing_by = NULL WHERE id = ?", (account_id,))
        audit(conn, actor_id, "account.closing.cancel", account_id, "", at=t)


def listing(conn: sqlite3.Connection) -> list[dict]:
    """后台「注销」页：注销中（没清除完）的账号。"""
    return [dict(r) | {"purge_at": purge_at(r["closing_at"]),
                       "by": "self" if r["closing_by"] == r["id"] else "admin"}
            for r in conn.execute("SELECT id, email, closing_at, closing_by, purging_at FROM accounts"
                                  " WHERE closing_at IS NOT NULL AND closed_at IS NULL ORDER BY closing_at, id")]


# ------------------------------------------------------------------ 清除（worker）

def due(conn: sqlite3.Connection, now: Optional[int] = None) -> list[str]:
    """到期要清除的账号 id：等待期满，没清除完（含上次清到一半的）。"""
    t = _now(now)
    return [r[0] for r in conn.execute(
        "SELECT id FROM accounts WHERE closing_at IS NOT NULL AND closed_at IS NULL AND closing_at + ? <= ?"
        " ORDER BY closing_at, id", (CLOSING_DAYS * DAY, t))]


def claim(conn: sqlite3.Connection, account_id: str, now: Optional[int] = None) -> bool:
    """抢占：再核对一遍到期、没清除完，写 purging_at（已有值就保留）。取消和抢占在同一个事务里互斥。"""
    t = _now(now)
    with transaction(conn):
        n = conn.execute("UPDATE accounts SET purging_at = COALESCE(purging_at, ?) WHERE id = ?"
                         " AND closing_at IS NOT NULL AND closed_at IS NULL AND closing_at + ? <= ?",
                         (t, account_id, CLOSING_DAYS * DAY, t)).rowcount
    return n == 1


def purge_files(data_root: str, account_id: str) -> None:
    """删 users/<id>/ 整个目录（vault、trash、state、tmp）。拿库锁；拿不到抛 LockTimeout，留到下一轮。
    目录不在算成功。不跟随符号链接：users/<id> 本身是符号链接就只删链接。"""
    pv = vaults.locate(data_root, account_id)
    if not os.path.lexists(pv.root):
        return
    if os.path.islink(pv.root):
        os.unlink(pv.root)
        return
    try:
        with vaults.vault_lock(pv):
            shutil.rmtree(pv.root)
    except vaults.Unavailable:                       # 锁目录没建过：没有人在用，直接删
        shutil.rmtree(pv.root, ignore_errors=True)
    except FileNotFoundError:
        pass
    if os.path.lexists(pv.root):                     # 删到一半（锁文件在目录里，上面可能删不干净）
        shutil.rmtree(pv.root, ignore_errors=True)
    if os.path.lexists(pv.root):
        raise OSError("账号目录没删干净")


def finish(conn: sqlite3.Connection, account_id: str, *, lib=None, now: Optional[int] = None) -> bool:
    """一个事务里删数据库里的个人数据，账号改成墓碑。没有 purging_at 或已经清过返回 False。
    lib：公共库（给广场草稿删暂存文件夹用；不给就只改数据库）。"""
    t = _now(now)
    drafts: list[str] = []
    with transaction(conn):
        row = conn.execute("SELECT purging_at, closed_at FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if row is None or row["purging_at"] is None or row["closed_at"] is not None:
            return False
        for table in ("public_notes", "reading_flags", "private_feeds", "private_report_jobs",
                      "private_meeting_previews", "private_transcription_pauses", "merge_offers", "fetch_grants",
                      "follows", "recommendations", "sessions", "password_resets", "export_leases",
                      "private_workbench_settings"):   # 保存的服务商钥匙密文：账号行留着，外键级联不会触发
            conn.execute(f"DELETE FROM {table} WHERE account_id = ?", (account_id,))
        conn.execute("DELETE FROM subscription_suggestions WHERE account_id = ? AND status NOT IN ('approved')",
                     (account_id,))
        drafts = [r[0] for r in conn.execute("SELECT id FROM square_items WHERE created_by = ? AND status = 'draft'",
                                             (account_id,))]
        conn.execute("UPDATE square_items SET status = 'removed', removed_at = ? WHERE created_by = ?"
                     " AND status = 'draft'", (t, account_id))
        conn.execute("UPDATE accounts SET email = ?, password_hash = '!', nickname = NULL, nickname_key = NULL,"
                     " totp_secret_enc = NULL, totp_last_step = NULL, status = 'disabled', disabled_at = ?,"
                     " auth_epoch = auth_epoch + 1, closed_at = ? WHERE id = ?",
                     (f"closed-{account_id}@{TOMBSTONE_DOMAIN}", t, t, account_id))
        audit(conn, "worker", "account.closed", account_id, "", at=t)
    if lib is not None:
        from cloud.public import square_clips
        for draft_id in drafts:
            shutil.rmtree(square_clips.draft_dir(lib, draft_id), ignore_errors=True)
    return True


def purge_nickname_history(conn: sqlite3.Connection, now: Optional[int] = None) -> int:
    """已清除的账号：旧昵称在 nickname_changes 里留 90 天，过了清空。返回改了几行。"""
    t = _now(now)
    with transaction(conn):
        return conn.execute(
            "UPDATE nickname_changes SET old_nickname = NULL, new_nickname = '' WHERE (old_nickname IS NOT NULL OR"
            " new_nickname != '') AND account_id IN (SELECT id FROM accounts WHERE closed_at IS NOT NULL"
            " AND closed_at + ? <= ?)", (NICKNAME_HISTORY_DAYS * DAY, t)).rowcount


def run_due(conn: sqlite3.Connection, data_root: str, *, lib=None, now: Optional[int] = None, log=lambda m: None) -> dict:
    """worker 每轮调一次。每个账号单独处理，一个出错不影响别的。返回 {"closed", "failed"}。"""
    out = {"closed": 0, "failed": 0}
    for account_id in due(conn, now):
        try:
            if not claim(conn, account_id, now):
                continue
            purge_files(data_root, account_id)
            if finish(conn, account_id, lib=lib, now=now):
                out["closed"] += 1
        except (OSError, sqlite3.Error, vaults.LockTimeout) as e:
            out["failed"] += 1
            log(f"账号清除：一个账号留到下一轮（{type(e).__name__}）")
    purge_nickname_history(conn, now)
    return out
