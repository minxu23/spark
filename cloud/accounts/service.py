"""账号的几条完整流程：注册、登录、改密码、管理员建账号和重设密码（云端第 1 步方案 5.2、5.4 节）。

第 5 批的接口只调这里，不直接拼 passwords、invites、sessions、ratelimit。

对外的错误只有这几种，消息里不带密码、令牌、邀请码，也不说账号在不在：
- RateLimited：「尝试次数太多，请稍后再试」（接口回 429）。
- LoginFailed：「邮箱或密码不对」。邮箱不存在、密码不对、账号已停用，都是这一句；邮箱不存在时也算一次哈希。
- InviteInvalid：「邀请码无效」。
- PasswordPolicyError、EmailError：输入不合要求（不涉及别人的账号）。

慢的哈希一律在写事务外面算；进事务后再核一次「密码哈希没被别人改过」。
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from cloud.accounts import follows, invites, nicknames, passwords, ratelimit, sessions, store
from cloud.accounts.common import ADMIN_ACTOR, EmailError, audit, normalize_email, now as _now
from cloud.accounts.invites import InviteInvalid
from cloud.accounts.passwords import PasswordPolicyError
from cloud.accounts.ratelimit import RateLimited
from cloud.db.connection import transaction

__all__ = ["register", "login", "change_password", "create_account", "reset_password", "LoginFailed",
           "InviteInvalid", "PasswordPolicyError", "RateLimited", "EmailError"]

LOGIN_FAILED_MESSAGE = "邮箱或密码不对"


class LoginFailed(Exception):
    def __init__(self):
        super().__init__(LOGIN_FAILED_MESSAGE)


def register(conn: sqlite3.Connection, code: str, email: str, password: str, device_name: str = "",
             source: str = "", now: Optional[int] = None, nickname: str = "") -> tuple[dict, sessions.Issued]:
    """用邀请码建账号并登录。返回 (账号, 新令牌)。
    同一个事务里套上当时全部默认关注（cloud/accounts/follows.apply_defaults）；没有默认订阅时照常注册。
    nickname（可选）：在限速和邀请码检查之前就查（不合规 NicknameError；重名 NicknameTaken），不占邀请码。
    两个注册同时抢同一个昵称：唯一索引挡住后到的，整个注册回滚（NicknameTaken），邀请码不占。"""
    addr = normalize_email(email)
    passwords.check_policy(password)
    nick = None
    if nickname:
        nick = nicknames.normalize(nickname)             # 不合规：直接抛，不碰库
        if nicknames.is_taken(conn, nick[1]):
            raise nicknames.NicknameTaken()
    t = _now(now)
    attempt = ratelimit.reserve(conn, ratelimit.key("register", source, addr), now=t)
    invites.check(conn, code, addr, now=t)                 # 失败时这次尝试留着，算一次错
    if store.get_row(conn, addr) is not None:
        raise InviteInvalid("exists")
    new_hash = passwords.hash_password(password)
    try:
        with transaction(conn):
            aid = store.insert(conn, addr, new_hash, "user", actor="register", now=t)
            if nick is not None:
                nicknames.assign(conn, aid, nick[0], nick[1])
            iid = invites.redeem(conn, code, addr, aid, now=t)
            audit(conn, aid, "account.register", aid, f"invite={iid}", at=t)
            follows.apply_defaults(conn, aid, now=t, in_transaction=True)    # 默认关注（第 2 步方案 2.5 节）
            issued = sessions.issue(conn, aid, device_name, now=t, in_transaction=True)
            ratelimit.release(conn, attempt, in_transaction=True)
    except store.AccountExists:
        raise InviteInvalid("exists") from None
    return store.get(conn, addr), issued


USER_ROLE = "user"
APP_ROLES = store.APP_ROLES        # editor 也是普通用户（v0.3 第 d 批，方案 6a.6）


def _verify_or_fail(row: Optional[sqlite3.Row], password: str) -> None:
    """密码核对。邮箱不存在也算一次假的哈希。不对、账号停用、不是普通用户（管理员）都抛 LoginFailed。
    先核密码再看角色：管理员密码对时的返回、耗时跟密码错时一样，不透露账号在不在、是不是管理员。
    管理员只能从管理后台（cloud/console/auth）登录，也只能在主机上改密码。"""
    if row is None:
        passwords.dummy_verify(password)
        raise LoginFailed()
    ok = passwords.verify_password(password, row["password_hash"])
    if not ok or row["status"] != "active" or row["role"] not in APP_ROLES:
        raise LoginFailed()


def login(conn: sqlite3.Connection, email: str, password: str, device_name: str = "", source: str = "",
          now: Optional[int] = None) -> tuple[dict, sessions.Issued]:
    """邮箱加密码登录。返回 (账号, 新令牌)。"""
    t = _now(now)
    attempt = ratelimit.reserve(conn, ratelimit.key("login", source, email if isinstance(email, str) else ""),
                                now=t)
    row = store.get_row(conn, email) if isinstance(email, str) else None
    _verify_or_fail(row, password)
    rehash = passwords.hash_password(password) if passwords.needs_rehash(row["password_hash"]) else None
    with transaction(conn):
        cur = conn.execute("SELECT password_hash, status, role FROM accounts WHERE id = ?",
                           (row["id"],)).fetchone()
        if (cur is None or cur["password_hash"] != row["password_hash"] or cur["status"] != "active"
                or cur["role"] not in APP_ROLES):
            raise LoginFailed()                            # 核对之后密码被换了，或账号被停用了
        if rehash:
            conn.execute("UPDATE accounts SET password_hash = ? WHERE id = ?", (rehash, row["id"]))
        issued = sessions.issue(conn, row["id"], device_name, now=t, in_transaction=True)
        audit(conn, row["id"], "login", row["id"], f"session={issued.session_id}", at=t)
        ratelimit.release(conn, attempt, in_transaction=True)
    return store.get(conn, row["email"]), issued


def change_password(conn: sqlite3.Connection, account_id: str, old_password: str, new_password: str,
                    source: str = "", now: Optional[int] = None) -> int:
    """本人改密码（要旧密码）。改完这个账号的全部会话作废，调用方要重新登录或另发令牌。返回作废的会话数。"""
    passwords.check_policy(new_password)
    t = _now(now)
    attempt = ratelimit.reserve(conn, ratelimit.key("password", source, account_id), now=t)
    row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    _verify_or_fail(row, old_password)
    new_hash = passwords.hash_password(new_password)
    try:
        with transaction(conn):
            n = store.replace_password(conn, account_id, new_hash, actor=account_id, now=t,
                                       expect_hash=row["password_hash"], action="account.password")
            ratelimit.release(conn, attempt, in_transaction=True)
    except store.AccountNotFound:
        raise LoginFailed() from None
    return n


def create_account(conn: sqlite3.Connection, email: str, password: str, role: str = "user",
                   actor: str = ADMIN_ACTOR, now: Optional[int] = None) -> dict:
    """管理员直接建账号（不用邀请码）。密码规则跟注册一样（check_policy：可打印 ASCII、10–1024 个字符，v0.4 第 1 批）。"""
    addr = normalize_email(email)
    passwords.check_policy(password)
    new_hash = passwords.hash_password(password)
    with transaction(conn):
        store.insert(conn, addr, new_hash, role, actor=actor, now=now)
    return store.get(conn, addr)


def reset_password(conn: sqlite3.Connection, email: str, new_password: str, actor: str = ADMIN_ACTOR,
                   now: Optional[int] = None) -> int:
    """管理员重设密码（不要旧密码）。全部会话作废。返回作废的会话数。新密码规则跟注册一样（check_policy，v0.4 第 1 批）。"""
    passwords.check_policy(new_password)
    new_hash = passwords.hash_password(new_password)
    with transaction(conn):
        row = store.get_row(conn, email)
        if row is None:
            raise store.AccountNotFound(email)
        return store.replace_password(conn, row["id"], new_hash, actor=actor, now=now,
                                      action="account.reset_password")
