"""订阅建议：subscription_suggestions 表的存取（v0.6 批 6a，docs/云端规格/v0.6-内容流转.md 第三节）。SQL 只在这里。

- 用户对一个播客或信息源提建议（create）；自己能看（list_for_account）、能撤回还没处理的（withdraw）。
- worker 联网探链接（pending_probes、set_probe）；探过且通过，管理员才能批准（approve）。
  管理后台进程不联网，所以探的事在 worker 里做（cloud/worker/requests.py 的 run_probes）。
- approve 只改建议的状态，并记下对应的 sub_add 请求 id；是否已经上线看那条请求。
- 账号由调用方传进来（接口里取自令牌）。这里不查账号状态。
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from cloud.accounts.common import audit, new_id, now as _now
from cloud.db.connection import transaction
from cloud.public import linkrules

KINDS = ("podcast", "track")
MAX_OPEN_PER_ACCOUNT = 10
MAX_TITLE = 100
MAX_REASON = 500
MAX_NOTE = 200
MAX_URL = 2048
MAX_LIST = 100
_PUBLIC = ("id", "kind", "title", "reason", "status", "decision_note", "created_at", "decided_at")


class Invalid(ValueError):
    """请求的内容不对。消息直接给人看。"""


class Duplicate(Exception):
    """这个人已经为这个源提过一条还在处理的建议。"""


class TooMany(Exception):
    pass


class AlreadyPublic(Exception):
    def __init__(self, sub_id: str):
        super().__init__(sub_id)
        self.sub_id = sub_id


class NotFound(LookupError):
    pass


class NotDecidable(Exception):
    """建议不是 pending，或探测还没通过。消息给人看。"""


def _text(value, limit: int, label: str, required: bool) -> str:
    if not isinstance(value, str):
        raise Invalid(f"{label}要是文字")
    text = value.strip()
    if any(not ch.isprintable() for ch in text):
        raise Invalid(f"{label}里有不可打印的字符")
    if len(text) > limit:
        raise Invalid(f"{label}最多 {limit} 个字")
    if required and not text:
        raise Invalid(f"请填写{label}")
    return text


def check_link(url) -> tuple[str, str]:
    """返回 (原链接, 规整后的 sha256)。写法不对、带个人令牌或账号密码都抛 Invalid。"""
    text = _text(url, MAX_URL, "链接", True)
    if not text.isascii():
        raise Invalid("链接要用英文字符写")
    try:
        identity = linkrules.link_identity(text)
    except ValueError as e:
        raise Invalid(str(e)) from None
    problem = linkrules.token_problem(text)
    if problem:
        raise Invalid(problem)
    return text, identity


def create(conn: sqlite3.Connection, account_id: str, *, kind, url, title, reason="", from_feed_id=None,
           public_identities: Optional[dict] = None, now: Optional[int] = None) -> dict:
    """提一条建议。public_identities：{规整链接的哈希: 公共订阅 id}，已经在公共目录里的链接抛 AlreadyPublic。"""
    if kind not in KINDS:
        raise Invalid("请选择播客或信息")
    link, identity = check_link(url)
    title = _text(title, MAX_TITLE, "名字", True)
    reason = _text(reason if reason is not None else "", MAX_REASON, "理由", False)
    if from_feed_id is not None and (not isinstance(from_feed_id, str) or not from_feed_id or len(from_feed_id) > 64):
        raise Invalid("订阅编号不对")
    if public_identities and identity in public_identities:
        raise AlreadyPublic(public_identities[identity])
    stamp = _now(now)
    sid = new_id()
    with transaction(conn):
        open_count = conn.execute("SELECT count(*) FROM subscription_suggestions WHERE account_id = ?"
                                  " AND status = 'pending'", (account_id,)).fetchone()[0]
        if open_count >= MAX_OPEN_PER_ACCOUNT:
            raise TooMany()
        try:
            conn.execute(
                "INSERT INTO subscription_suggestions (id, account_id, kind, url, identity, title, reason,"
                " from_feed_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (sid, account_id, kind, link, identity, title, reason, from_feed_id, stamp))
        except sqlite3.IntegrityError:
            raise Duplicate() from None
    return {"id": sid, "status": "pending"}


def _public(row) -> dict:
    return {key: row[key] for key in _PUBLIC}


def list_for_account(conn: sqlite3.Connection, account_id: str) -> list[dict]:
    rows = conn.execute("SELECT * FROM subscription_suggestions WHERE account_id = ?"
                        " ORDER BY created_at DESC, rowid DESC LIMIT ?", (account_id, MAX_LIST)).fetchall()
    return [_public(r) for r in rows]


def withdraw(conn: sqlite3.Connection, account_id: str, suggestion_id: str, now: Optional[int] = None) -> None:
    """撤回自己还在处理的建议。别人的、不存在的抛 NotFound；已经处理过的抛 NotDecidable。"""
    with transaction(conn):
        row = conn.execute("SELECT status FROM subscription_suggestions WHERE id = ? AND account_id = ?",
                           (suggestion_id, account_id)).fetchone()
        if row is None:
            raise NotFound(suggestion_id)
        if row["status"] != "pending":
            raise NotDecidable("这条建议已经处理过，不能撤回")
        conn.execute("UPDATE subscription_suggestions SET status = 'withdrawn', decided_at = ? WHERE id = ?",
                     (_now(now), suggestion_id))


# ---------------------------------------------------------------- worker：联网探链接

def pending_probes(conn: sqlite3.Connection, limit: int = 5) -> list[dict]:
    rows = conn.execute("SELECT id, kind, url FROM subscription_suggestions WHERE status = 'pending'"
                        " AND probe_status = 'pending' ORDER BY created_at LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def set_probe(conn: sqlite3.Connection, suggestion_id: str, ok: bool, detail: str, now: Optional[int] = None) -> None:
    with transaction(conn):
        conn.execute("UPDATE subscription_suggestions SET probe_status = ?, probe_detail = ?, probe_at = ?"
                     " WHERE id = ? AND status = 'pending'",
                     ("ok" if ok else "failed", (detail or "")[:300], _now(now), suggestion_id))


def reprobe(conn: sqlite3.Connection, suggestion_id: str) -> None:
    """管理员想再探一次（链接修好了）。"""
    with transaction(conn):
        cur = conn.execute("UPDATE subscription_suggestions SET probe_status = 'pending', probe_detail = ''"
                           " WHERE id = ? AND status = 'pending'", (suggestion_id,))
        if cur.rowcount != 1:
            raise NotFound(suggestion_id)


# ---------------------------------------------------------------- 管理后台

def admin_list(conn: sqlite3.Connection, status: str = "pending", limit: int = MAX_LIST) -> list[dict]:
    rows = conn.execute(
        "SELECT s.*, a.email AS email, a.nickname AS nickname FROM subscription_suggestions s"
        " JOIN accounts a ON a.id = s.account_id WHERE s.status = ? ORDER BY s.created_at DESC, s.rowid DESC LIMIT ?",
        (status, limit)).fetchall()
    return [dict(r) for r in rows]


def admin_recent_decided(conn: sqlite3.Connection, limit: int = 30) -> list[dict]:
    rows = conn.execute(
        "SELECT s.*, a.email AS email, a.nickname AS nickname FROM subscription_suggestions s"
        " JOIN accounts a ON a.id = s.account_id WHERE s.status IN ('approved', 'rejected')"
        " ORDER BY s.decided_at DESC, s.rowid DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def get(conn: sqlite3.Connection, suggestion_id: str) -> Optional[dict]:
    r = conn.execute("SELECT * FROM subscription_suggestions WHERE id = ?", (suggestion_id,)).fetchone()
    return dict(r) if r is not None else None


def approve(conn: sqlite3.Connection, suggestion_id: str, admin_id: str, request_id: str, note: str = "",
            audit_detail: str = "", now: Optional[int] = None) -> None:
    """批准。要在调用方的写事务里调（和提交 sub_add 请求、审计放同一个事务）。探测没通过的抛 NotDecidable。"""
    if not conn.in_transaction:
        raise RuntimeError("approve 要在写事务里调")
    row = conn.execute("SELECT status, probe_status FROM subscription_suggestions WHERE id = ?",
                       (suggestion_id,)).fetchone()
    if row is None:
        raise NotFound(suggestion_id)
    if row["status"] != "pending":
        raise NotDecidable("这条建议已经处理过")
    if row["probe_status"] != "ok":
        raise NotDecidable("这个链接还没有探测通过，不能批准")
    stamp = _now(now)
    conn.execute("UPDATE subscription_suggestions SET status = 'approved', decided_by = ?, decided_at = ?,"
                 " decision_note = ?, request_id = ? WHERE id = ?", (admin_id, stamp, note, request_id, suggestion_id))
    audit(conn, admin_id, "suggestion.approve", suggestion_id, audit_detail, stamp)


def reject(conn: sqlite3.Connection, suggestion_id: str, admin_id: str, note: str, audit_detail: str = "",
           now: Optional[int] = None) -> None:
    if not conn.in_transaction:
        raise RuntimeError("reject 要在写事务里调")
    note = _text(note, MAX_NOTE, "处理意见", True)
    row = conn.execute("SELECT status FROM subscription_suggestions WHERE id = ?", (suggestion_id,)).fetchone()
    if row is None:
        raise NotFound(suggestion_id)
    if row["status"] != "pending":
        raise NotDecidable("这条建议已经处理过")
    stamp = _now(now)
    conn.execute("UPDATE subscription_suggestions SET status = 'rejected', decided_by = ?, decided_at = ?,"
                 " decision_note = ? WHERE id = ?", (admin_id, stamp, note, suggestion_id))
    audit(conn, admin_id, "suggestion.reject", suggestion_id, audit_detail, stamp)
