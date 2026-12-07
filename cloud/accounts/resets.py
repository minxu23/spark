"""忘记密码：找回请求和验证码（password_resets 表，迁移 0005）。SQL 只在这里。

三方各做一段：
- 接口进程（POST /auth/password/forgot）：request() 只插一行 pending。不生成验证码，不联网。
  账号不存在、已停用、是管理员：什么都不插，返回跟正常时一样（管理员只能在主机上用命令改密码）。
- 发信进程（cloud/mailer/）：claim_next() 领一行、生成验证码、只把加盐的散列写进库；发出去以后 mark_sent()；
  发失败 mark_send_failed()，有限重试，之后标 failed。
- 接口进程（POST /auth/password/reset）：reset_with_code() 核对验证码、改密码、作废全部会话、写审计。

验证码：8 位数字（CODE_DIGITS），HMAC-SHA256(16 字节随机盐, 验证码) 存进库，原文不落盘、不进日志。
8 位的理由：每个邮箱一天最多 5 次请求、每个码最多错 5 次，一天最多猜 25 次；6 位一年猜中的机会接近 1%，8 位约万分之一。
一个码：发出后 15 分钟内有效（CODE_TTL_SECONDS），只能用一次，错 5 次（MAX_CODE_ATTEMPTS）作废。
同一个账号有新请求时，旧的请求和旧码都作废（mailer 领新请求的时候做）。
核对用 hmac.compare_digest。核对不过一律抛 CodeInvalid「验证码无效」，不说是哪一种。

限速（cloud/accounts/ratelimit，存在 login_attempts 表里，键是散列，不存原样的邮箱和来源）：
- 忘记密码：同一来源 1 小时 20 次；同一邮箱 24 小时 5 次。先查限速，再查账号：429 不透露账号在不在。
- 重设密码：同一来源加邮箱 15 分钟 5 次（成功的那一次不算）。
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
from dataclasses import dataclass
from typing import Callable, Optional

from cloud import alerts
from cloud.accounts import passwords, ratelimit, store
from cloud.accounts.common import normalize_email, new_id, now as _now
from cloud.db.connection import transaction

CODE_DIGITS = 8
CODE_TTL_SECONDS = 15 * 60
MAX_CODE_ATTEMPTS = 5
MAX_SEND_ATTEMPTS = 3
RETRY_DELAYS = (60, 300)              # 第 1、2 次发失败以后隔多久再发（秒）
LEASE_SECONDS = 120                   # 领了没收尾（进程被杀）的请求，隔这么久再领
KEEP_SECONDS = 7 * 24 * 3600          # 收尾了的记录留多久

FORGOT_SOURCE_LIMIT, FORGOT_SOURCE_WINDOW = 20, 3600
FORGOT_EMAIL_LIMIT, FORGOT_EMAIL_WINDOW = 5, 24 * 3600

CODE_INVALID_MESSAGE = "验证码无效"
FORGOT_MESSAGE = f"如果这个邮箱有账号，验证码会发到这个邮箱，{CODE_TTL_SECONDS // 60} 分钟内有效"
UNAVAILABLE_MESSAGE = "现在不能自助找回密码，请联系管理员"
AUDIT_ACTION = "account.reset_by_code"

_CODE = re.compile(rf"^\d{{{CODE_DIGITS}}}$")


class CodeInvalid(Exception):
    def __init__(self):
        super().__init__(CODE_INVALID_MESSAGE)


def new_code() -> str:
    """一个新的验证码（8 位数字，前面可以是 0）。"""
    return f"{secrets.randbelow(10 ** CODE_DIGITS):0{CODE_DIGITS}d}"


def code_digest(salt_hex: str, code: str) -> str:
    return hmac.new(bytes.fromhex(salt_hex), code.encode("ascii"), hashlib.sha256).hexdigest()


def _clean_code(code) -> str:
    """用户输入里的空格、连字符去掉。不是 8 位数字的返回空串（照样算一次错）。"""
    if not isinstance(code, str) or len(code) > 64:
        return ""
    text = re.sub(r"[\s-]", "", code)
    return text if _CODE.match(text) else ""


# ---------------------------------------------------------------- 接口进程：提请求

def request(conn: sqlite3.Connection, email: str, source: str = "", now: Optional[int] = None) -> bool:
    """记一个找回请求。邮箱格式不对抛 EmailError；限速抛 RateLimited。
    返回有没有插行（只给测试看；接口对外一律回同一句话）。"""
    addr = normalize_email(email)
    t = _now(now)
    ratelimit.reserve(conn, ratelimit.key("forgot-source", source, ""), now=t,
                      limit=FORGOT_SOURCE_LIMIT, window=FORGOT_SOURCE_WINDOW)
    ratelimit.reserve(conn, ratelimit.key("forgot-email", "", addr), now=t,
                      limit=FORGOT_EMAIL_LIMIT, window=FORGOT_EMAIL_WINDOW)
    with transaction(conn):
        row = conn.execute("SELECT id, role, status FROM accounts WHERE email = ?", (addr,)).fetchone()
        if row is None or row["status"] != "active" or row["role"] not in store.APP_ROLES:
            return False
        conn.execute("INSERT INTO password_resets (id, account_id, status, created_at, next_try_at)"
                     " VALUES (?, ?, 'pending', ?, ?)", (new_id(), row["id"], t, t))
    return True


# ---------------------------------------------------------------- 发信进程

@dataclass(frozen=True)
class Claim:
    request_id: str
    email: str
    code: str               # 原文，只交给发信那一下
    code_hash: str
    attempt: int            # 第几次发（从 1 起）

    def __repr__(self) -> str:   # 防止原文、邮箱随对象进日志
        return f"Claim(request_id={self.request_id[:8]}…, attempt={self.attempt}, code=<隐藏>)"

    __str__ = __repr__


def _void(conn, where: str, args: tuple, reason: str, t: int) -> int:
    return conn.execute(f"UPDATE password_resets SET status = 'void', reason = ?, finished_at = ?,"
                        f" code_salt = NULL, code_hash = NULL WHERE {where}", (reason, t, *args)).rowcount


def _exhausted_alert() -> None:
    alerts.emit("mail_failed", f"有找回请求已发了 {MAX_SEND_ATTEMPTS} 次，不再发，标成失败。看 journalctl -u spark-mailer")


def claim_next(conn: sqlite3.Connection, now: Optional[int] = None,
               make_code: Callable[[], str] = new_code,
               on_exhausted: Optional[Callable[[], None]] = None) -> Optional[Claim]:
    """领一个该发的请求：生成验证码，库里只写散列。没有该发的返回 None。
    领的时候顺手：账号已停用、不是普通用户的作废；同一个账号更早的请求和码作废；有更新的请求时这一个作废。
    领到 send_attempts 已到 MAX_SEND_ATTEMPTS 的行（比如发到一半进程被杀，租约过期后又被领）：
    不再发，直接标 failed，调 on_exhausted（不给就直接打 mail_failed 告警行），接着领下一个。"""
    t = _now(now)
    while True:
        with transaction(conn):
            row = conn.execute(
                "SELECT r.rowid AS rid, r.id, r.account_id, r.send_attempts, a.email, a.role, a.status AS acct"
                " FROM password_resets r JOIN accounts a ON a.id = r.account_id"
                " WHERE r.status = 'pending' AND r.next_try_at <= ? ORDER BY r.next_try_at, r.rowid LIMIT 1",
                (t,)).fetchone()
            if row is None:
                return None
            if row["acct"] != "active" or row["role"] not in store.APP_ROLES:
                _void(conn, "id = ?", (row["id"],), "ineligible", t)
                continue
            if int(row["send_attempts"]) >= MAX_SEND_ATTEMPTS:
                conn.execute("UPDATE password_resets SET status = 'failed', reason = 'send_failed', finished_at = ?,"
                             " code_salt = NULL, code_hash = NULL WHERE id = ? AND status = 'pending'",
                             (t, row["id"]))
                (on_exhausted or _exhausted_alert)()      # 只打一行日志，不碰库
                continue
            newer = conn.execute("SELECT 1 FROM password_resets WHERE account_id = ? AND rowid > ?"
                                 " AND status IN ('pending', 'sent')", (row["account_id"], row["rid"])).fetchone()
            if newer:
                _void(conn, "id = ?", (row["id"],), "superseded", t)
                continue
            _void(conn, "account_id = ? AND rowid < ? AND status IN ('pending', 'sent')",
                  (row["account_id"], row["rid"]), "superseded", t)
            code = make_code()
            if not _CODE.match(code):
                raise ValueError("验证码的格式不对")
            salt = secrets.token_hex(16)
            digest = code_digest(salt, code)
            attempt = int(row["send_attempts"]) + 1
            conn.execute("UPDATE password_resets SET code_salt = ?, code_hash = ?, send_attempts = ?,"
                         " next_try_at = ? WHERE id = ?", (salt, digest, attempt, t + LEASE_SECONDS, row["id"]))
            return Claim(request_id=row["id"], email=row["email"], code=code, code_hash=digest, attempt=attempt)


def mark_sent(conn: sqlite3.Connection, claim: Claim, now: Optional[int] = None) -> bool:
    """发出去了：改成 sent，从现在起 CODE_TTL_SECONDS 内有效。这期间请求被作废了（有了新请求）返回 False。"""
    t = _now(now)
    with transaction(conn):
        return conn.execute("UPDATE password_resets SET status = 'sent', sent_at = ?, expires_at = ?"
                            " WHERE id = ? AND status = 'pending' AND code_hash = ?",
                            (t, t + CODE_TTL_SECONDS, claim.request_id, claim.code_hash)).rowcount == 1


def mark_send_failed(conn: sqlite3.Connection, claim: Claim, now: Optional[int] = None) -> bool:
    """这次没发出去：散列清掉（这个码作废）。没到 MAX_SEND_ATTEMPTS 就过一会儿再发（下次是新码），
    到了就标 failed。返回 True 表示这次标了 failed。"""
    t = _now(now)
    with transaction(conn):
        if claim.attempt >= MAX_SEND_ATTEMPTS:
            n = conn.execute("UPDATE password_resets SET status = 'failed', reason = 'send_failed', finished_at = ?,"
                             " code_salt = NULL, code_hash = NULL WHERE id = ? AND status = 'pending'",
                             (t, claim.request_id)).rowcount
            return n == 1
        delay = RETRY_DELAYS[min(claim.attempt, len(RETRY_DELAYS)) - 1]
        conn.execute("UPDATE password_resets SET code_salt = NULL, code_hash = NULL, next_try_at = ?"
                     " WHERE id = ? AND status = 'pending'", (t + delay, claim.request_id))
        return False


def cleanup(conn: sqlite3.Connection, now: Optional[int] = None) -> None:
    """过期的码作废；收尾超过 KEEP_SECONDS 的记录删掉。"""
    t = _now(now)
    with transaction(conn):
        _void(conn, "status = 'sent' AND expires_at <= ?", (t,), "expired", t)
        conn.execute("DELETE FROM password_resets WHERE status IN ('used', 'void', 'failed') AND finished_at <= ?",
                     (t - KEEP_SECONDS,))


# ---------------------------------------------------------------- 接口进程：凭验证码重设

def reset_with_code(conn: sqlite3.Connection, email: str, code: str, new_password: str, source: str = "",
                    now: Optional[int] = None) -> int:
    """验证码对了就改密码，返回作废的会话数。新密码不合要求抛 PasswordPolicyError；限速抛 RateLimited；
    别的一律 CodeInvalid。慢的哈希在写事务外面先算（邮箱不存在也算，耗时一样）。"""
    passwords.check_policy(new_password)
    t = _now(now)
    folded = email.strip().lower() if isinstance(email, str) else ""
    attempt = ratelimit.reserve(conn, ratelimit.key("reset", source, folded), now=t)
    new_hash = passwords.hash_password(new_password)
    typed = _clean_code(code)
    try:
        addr = normalize_email(email)
    except ValueError:
        raise CodeInvalid() from None
    outcome = "invalid"
    revoked = 0
    with transaction(conn):
        acct = conn.execute("SELECT id, role, status FROM accounts WHERE email = ?", (addr,)).fetchone()
        row = None
        if acct is not None:
            row = conn.execute("SELECT id, code_salt, code_hash, expires_at, attempts FROM password_resets"
                               " WHERE account_id = ? AND status = 'sent' ORDER BY rowid DESC LIMIT 1",
                               (acct["id"],)).fetchone()
        if row is None or not row["code_salt"] or not row["code_hash"]:
            pass
        elif acct["status"] != "active" or acct["role"] not in store.APP_ROLES:
            _void(conn, "id = ?", (row["id"],), "ineligible", t)
        elif int(row["expires_at"] or 0) <= t:
            _void(conn, "id = ?", (row["id"],), "expired", t)
        else:
            ok = bool(typed) and hmac.compare_digest(code_digest(row["code_salt"], typed), row["code_hash"])
            if not ok:
                tries = int(row["attempts"]) + 1
                conn.execute("UPDATE password_resets SET attempts = ? WHERE id = ?", (tries, row["id"]))
                if tries >= MAX_CODE_ATTEMPTS:
                    _void(conn, "id = ?", (row["id"],), "too_many_attempts", t)
            elif conn.execute("UPDATE password_resets SET status = 'used', finished_at = ?, code_salt = NULL,"
                              " code_hash = NULL WHERE id = ? AND status = 'sent'", (t, row["id"])).rowcount == 1:
                revoked = store.replace_password(conn, acct["id"], new_hash, actor=acct["id"], now=t,
                                                 action=AUDIT_ACTION)
                _void(conn, "account_id = ? AND status IN ('pending', 'sent')", (acct["id"],), "superseded", t)
                ratelimit.release(conn, attempt, in_transaction=True)
                outcome = "ok"
    if outcome != "ok":
        raise CodeInvalid()
    return revoked
