"""管理后台的登录、退出、身份核对（云端第 2 步方案 4.3 节「身份」「登录」）。

- 只有 role 是 admin 或 editor（v0.3 第 d 批）、status = 'active' 的账号能登录。邮箱不存在、密码不对、不是管理员、账号停用：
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

from cloud.accounts import passwords, ratelimit, sessions, store, totp
from cloud.accounts.common import audit, now as _now
from cloud.accounts.ratelimit import RateLimited
from cloud.db.connection import transaction

__all__ = ["login", "login_public", "logout", "current_admin", "LoginFailed", "TotpMissing", "RateLimited",
           "LOGIN_FAILED_MESSAGE", "PUBLIC_FAILED_MESSAGE", "RATE_PURPOSE", "TOTP_FAIL_CAP", "totp_failures"]

LOGIN_FAILED_MESSAGE = "邮箱或密码不对"
# 公网登录的失败一律这一句（密码错、动态码错、重放、没设动态码、被锁）。提示是写死的、给所有人看：
# 不因为「密码对但没设动态码」换一句话，免得成了核对密码的口子（审查 12-07）。
PUBLIC_FAILED_MESSAGE = "邮箱、密码或动态码不对。还没设两步验证的，先在主机上设。"
# 每个账号的动态码失败上限（审查 12-07）：24 小时里动态码错和重放加起来到这么多次，公网登录就锁住这个账号，
# 直到主机上 spark-admin admin totp-unlock <邮箱>（或 totp-setup --reset）。次数从审计表里数，不加迁移，重启不清零。
TOTP_FAIL_CAP = 10
TOTP_FAIL_WINDOW = 24 * 3600
TOTP_FAIL_STEPS = ("totp", "totp_replay")
UNLOCK_ACTIONS = ("console.totp_unlock", "console.totp_setup")
RATE_PURPOSE = "console-login"
DEVICE_NAME = "管理后台"
# 公网登录（经 Caddy 的 /admin/，方案 6a）发的会话用另一个设备名。迁移 0006 不加列：靠设备名分开两种会话。
# 公网模式只认这个设备名的会话；隧道模式不认它（见 current_admin）。设备名只由这里写，用户改不了 console 会话。
PUBLIC_DEVICE_NAME = "管理后台（公网）"
ADMIN_ROLE = "admin"
CONSOLE_ROLES = store.CONSOLE_ROLES       # admin 和 editor（内容管理员，v0.3 第 d 批）都能登录；editor 只看到一部分页面（app.py）
FAIL_ACTOR = "console-public"
MAX_AUDIT_EMAIL = 254


class LoginFailed(Exception):
    def __init__(self, message: str = LOGIN_FAILED_MESSAGE, step: str = "password"):
        super().__init__(message)
        self.message = message
        self.step = step


class TotpMissing(LoginFailed):
    def __init__(self):
        super().__init__(PUBLIC_FAILED_MESSAGE, "no_totp")


def _verify_or_fail(row: Optional[sqlite3.Row], password: str) -> None:
    if row is None:
        passwords.dummy_verify(password)
        raise LoginFailed()
    ok = passwords.verify_password(password, row["password_hash"])
    if not ok or row["status"] != "active" or row["role"] not in CONSOLE_ROLES:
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
        cur = conn.execute("SELECT password_hash, status, role, closing_at FROM accounts WHERE id = ?", (row["id"],)).fetchone()
        if (cur is None or cur["password_hash"] != row["password_hash"] or cur["status"] != "active"
                or cur["role"] not in CONSOLE_ROLES or cur["closing_at"] is not None):   # 注销中的管理员不能登后台（v0.7 批 7c）
            raise LoginFailed()                            # 核对之后密码被换了、账号被停用或降级了
        issued = sessions.issue(conn, row["id"], DEVICE_NAME, now=t, in_transaction=True, kind="console")
        audit(conn, row["id"], "console.login", row["id"], f"session={issued.session_id}", at=t)
        ratelimit.release(conn, attempt, in_transaction=True)
    return row["id"], issued


def _printable(text: str) -> str:
    return "".join(c if c.isprintable() and not c.isspace() else "?" for c in text)


def audit_failure(conn: sqlite3.Connection, email: str, source_ip: str, step: str,
                  account_id: str = "", now: Optional[int] = None) -> None:
    """公网登录失败写一条审计 console.login_failed：来源 IP、邮箱、哪一步错。不写密码、动态码。自己开事务。"""
    with transaction(conn):
        _audit_failure_row(conn, email, source_ip, step, account_id, _now(now))


def _audit_failure_row(conn: sqlite3.Connection, email: str, source_ip: str, step: str, account_id: str,
                       t: int) -> None:
    """写一条 console.login_failed。要在调用方的写事务里调。"""
    shown = _printable(email if isinstance(email, str) else "")[:MAX_AUDIT_EMAIL]
    audit(conn, FAIL_ACTOR, "console.login_failed", account_id,
          f"via=public ip={_printable(source_ip or '-')} email={shown} step={step}", at=t)


def totp_failures(conn: sqlite3.Connection, account_id: str, now: Optional[int] = None) -> int:
    """这个账号最近 24 小时里公网登录的动态码失败次数（审计 console.login_failed 的 step=totp、totp_replay）。
    只数最近一次解锁（totp_unlock、totp_setup）之后的。"""
    t = _now(now)
    since = t - TOTP_FAIL_WINDOW
    last = conn.execute("SELECT MAX(id) FROM audit_log WHERE target = ? AND action IN (?, ?)",
                        (account_id, *UNLOCK_ACTIONS)).fetchone()[0] or 0
    steps = " OR ".join("detail LIKE ?" for _ in TOTP_FAIL_STEPS)
    return conn.execute(
        f"SELECT COUNT(*) FROM audit_log WHERE action = 'console.login_failed' AND target = ? AND at > ? AND id > ?"
        f" AND ({steps})", (account_id, since, last, *[f"% step={s}" for s in TOTP_FAIL_STEPS])).fetchone()[0]


def login_public(conn: sqlite3.Connection, email: str, password: str, code: str, key: Optional[bytes],
                 source: str, source_ip: str, now: Optional[int] = None) -> tuple[str, sessions.Issued]:
    """公网登录：邮箱、密码、6 位动态码（方案 6a.3）。返回 (账号 id, 新的公网 console 会话)。

    - 限速同 login()：用途 console-login，来源是公网 IP（rate_source 规整过），15 分钟错 5 次。
      一次 reserve 管密码和动态码两步，两步都过了才 release：动态码错也算一次。
    - 每次失败（含被限速）写审计 console.login_failed（来源 IP、邮箱、哪一步错）。
    - 密码不对、动态码不对、重放、没设动态码、账号被锁：同一句 PUBLIC_FAILED_MESSAGE（审计里分 step）。
    - 账号的动态码失败（totp、totp_replay）24 小时里到 TOTP_FAIL_CAP 次：拒绝，step=totp_locked，直到主机上解锁。
    - 防重放：在发会话的同一个写事务里 totp.claim_step()；同一个时间片或更早的一律拒绝。
    失败抛 LoginFailed（.step 是哪一步）或 RateLimited。
    """
    t = _now(now)
    if not isinstance(email, str) or not isinstance(password, str):
        raise LoginFailed(PUBLIC_FAILED_MESSAGE)
    try:
        attempt = ratelimit.reserve(conn, ratelimit.key(RATE_PURPOSE, source, email), now=t)
    except RateLimited:
        audit_failure(conn, email, source_ip, "rate_limited", now=t)
        raise
    row = store.get_row(conn, email)
    account_id = row["id"] if row is not None else ""
    try:
        try:
            _verify_or_fail(row, password)
        except LoginFailed:
            raise LoginFailed(PUBLIC_FAILED_MESSAGE, "password") from None
        stored = row["totp_secret_enc"]
        if not stored:
            raise TotpMissing()
        secret = None
        if key is not None:
            try:
                secret = totp.decrypt_secret(key, row["id"], stored)
            except (totp.TotpSecretError, totp.TotpKeyError):
                secret = None
        # 数失败次数、核对动态码、记这次失败（或发会话）在同一个写事务（BEGIN IMMEDIATE）里：
        # 并发登录排队进来，每个都看得到前面记下的失败，总尝试数不超过 TOTP_FAIL_CAP（审查 12-07 第 2 条）。
        # 失败写进审计以后正常提交事务，出了事务再抛。
        fail = None
        issued = None
        with transaction(conn):
            if totp_failures(conn, row["id"], t) >= TOTP_FAIL_CAP:
                fail = "totp_locked"
            elif secret is None:
                fail = "totp_key"
            else:
                step = totp.match_step(secret, code, now=t)
                cur = conn.execute("SELECT password_hash, status, role, closing_at FROM accounts WHERE id = ?",
                                   (row["id"],)).fetchone()
                if step is None:
                    fail = "totp"
                elif (cur is None or cur["password_hash"] != row["password_hash"] or cur["status"] != "active"
                        or cur["role"] not in CONSOLE_ROLES or cur["closing_at"] is not None):
                    fail = "password"
                elif not totp.claim_step(conn, row["id"], stored, step):
                    fail = "totp_replay"
                else:
                    issued = sessions.issue(conn, row["id"], PUBLIC_DEVICE_NAME, now=t, in_transaction=True,
                                            kind="console")
                    audit(conn, row["id"], "console.login", row["id"],
                          f"session={issued.session_id} via=public ip={_printable(source_ip or '-')}", at=t)
                    ratelimit.release(conn, attempt, in_transaction=True)
            if fail is not None:
                _audit_failure_row(conn, email, source_ip, fail, account_id, t)
        if fail is not None:
            e = LoginFailed(PUBLIC_FAILED_MESSAGE, fail)
            e.audited = True
            raise e
    except LoginFailed as e:
        if not getattr(e, "audited", False):
            audit_failure(conn, email, source_ip, e.step, account_id, now=t)
        raise
    return row["id"], issued


def current_admin(conn: sqlite3.Connection, token: Optional[str],
                  now: Optional[int] = None, *, public: bool = False) -> Optional[sessions.Session]:
    """有效的 console 会话，且账号当下是 active 的 admin，返回 Session；否则 None。不说是哪一条。

    public：本次请求经公网（Caddy 的 /admin/）来。公网只认公网登录发的会话（设备名 PUBLIC_DEVICE_NAME），
    隧道只认隧道登录发的会话：隧道里没过动态码的会话拿到公网上用不了，反过来也一样。"""
    if not isinstance(token, str) or not token:
        return None
    s = sessions.validate(conn, token, now=now, kind="console")
    if s is None or s.kind != "console" or s.role not in CONSOLE_ROLES:
        return None
    if (s.device_name == PUBLIC_DEVICE_NAME) != bool(public):
        return None
    return s


def logout(conn: sqlite3.Connection, session: sessions.Session, now: Optional[int] = None, note: str = "") -> None:
    """作废这个 console 会话，记一条审计。note：公网模式加的 via=public ip=…"""
    t = _now(now)
    if sessions.revoke(conn, session.session_id, now=t):
        with transaction(conn):
            audit(conn, session.account_id, "console.logout", session.account_id,
                  f"session={session.session_id}{note}", at=t)
