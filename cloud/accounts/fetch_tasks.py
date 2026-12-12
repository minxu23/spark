"""YouTube 补取任务（v0.6 批 6d，docs/云端规格/v0.6-内容流转.md 第六节）。

worker 处理订阅时被 YouTube 拦下的条目记成任务（open_tasks）；管理员授权过的账号领任务（claim）、
用自己的网络取字幕、传回（submit）。传回的字幕写进该订阅的字幕缓存，下一轮正常处理时 download_subtitle 直接命中。
只收字幕：解析不过的拒收，视频 id 要和任务对得上，同一条只收第一份通过检查的。账号只取自令牌。
"""

from __future__ import annotations

import os
import re
import sqlite3
from typing import Optional

from cloud.accounts.common import audit, new_id, now as _now
from cloud.db.connection import transaction
from cloud.public import subtitles
from cloud.public import subscriptions as public_subs

LEASE_SECONDS = 10 * 60
MAX_ATTEMPTS = 3
DAILY_LIMIT = 50
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")


class NotGranted(Exception):
    """账号没有补取权限。接口按 404 回，不告诉它有这个功能。"""


class DailyLimit(Exception):
    pass


class NotFound(Exception):
    pass


class NotLeased(Exception):
    """任务不是这个账号租着的，或租约已到期，或已经做完。"""


class VideoMismatch(Exception):
    pass


class Gone(Exception):
    """订阅或它的目录已经不在了。"""


def open_tasks(conn: sqlite3.Connection, job_id: str, sub_id: str, items: list[str], now: Optional[int] = None) -> int:
    """worker 记下被拦的条目（item_id 就是视频 id；不是 11 位合法视频 id 的跳过）。已经有的不重复建。返回新建几个。"""
    stamp, made = _now(now), 0
    with transaction(conn):
        for vid in items:
            if not isinstance(vid, str) or not _VIDEO_ID.fullmatch(vid):
                continue
            made += conn.execute(
                "INSERT OR IGNORE INTO fetch_tasks (id, job_id, sub_id, item_id, video_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)", (new_id(), job_id, sub_id, vid, vid, stamp)).rowcount
    return made


def granted(conn: sqlite3.Connection, account_id: str) -> bool:
    return conn.execute("SELECT 1 FROM fetch_grants g JOIN accounts a ON a.id = g.account_id"
                        " WHERE g.account_id = ? AND a.status = 'active'", (account_id,)).fetchone() is not None


def _expire_leases(conn, stamp: int) -> None:
    conn.execute("UPDATE fetch_tasks SET status = 'failed', error = '租约到期没有结果，已试满次数'"
                 " WHERE status = 'leased' AND lease_until <= ? AND attempts + 1 >= ?", (stamp, MAX_ATTEMPTS))
    conn.execute("UPDATE fetch_tasks SET status = 'open', attempts = attempts + 1 WHERE status = 'leased' AND lease_until <= ?",
                 (stamp,))


def claim(conn: sqlite3.Connection, account_id: str, now: Optional[int] = None) -> Optional[dict]:
    """领一个任务，写租约。没有任务返回 None。没权限抛 NotGranted；24 小时内领满 50 个抛 DailyLimit。"""
    stamp = _now(now)
    with transaction(conn):
        if not granted(conn, account_id):
            raise NotGranted()
        _expire_leases(conn, stamp)
        used = conn.execute("SELECT count(*) FROM fetch_tasks WHERE leased_by = ? AND leased_at > ?",
                            (account_id, stamp - 86400)).fetchone()[0]
        if used >= DAILY_LIMIT:
            raise DailyLimit()
        row = conn.execute("SELECT id, video_id, want FROM fetch_tasks WHERE status = 'open' AND want = 'subtitle'"
                           " ORDER BY created_at, rowid LIMIT 1").fetchone()
        if row is None:
            return None
        conn.execute("UPDATE fetch_tasks SET status = 'leased', leased_by = ?, leased_at = ?, lease_until = ? WHERE id = ?",
                     (account_id, stamp, stamp + LEASE_SECONDS, row["id"]))
    return {"id": row["id"], "video_id": row["video_id"], "want": row["want"], "lease_until": stamp + LEASE_SECONDS}


def _mine(conn, account_id: str, task_id: str, stamp: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM fetch_tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None or (row["leased_by"] != account_id and row["status"] != "open"):
        raise NotFound()
    if row["status"] != "leased" or row["leased_by"] != account_id or row["lease_until"] <= stamp:
        raise NotLeased()
    return row


def submit(conn: sqlite3.Connection, lib, account_id: str, task_id: str, *, video_id, lang, data: bytes,
           now: Optional[int] = None) -> None:
    """收字幕。检查顺序：权限 → 租约 → 视频 id → 字幕格式 → 订阅还在 → 写缓存 → 记 done。
    没权限抛 NotGranted；别人的任务抛 NotFound；字幕不合格抛 subtitles.BadSubtitle。"""
    stamp = _now(now)
    if not granted(conn, account_id):
        raise NotGranted()
    row = _mine(conn, account_id, task_id, stamp)
    if video_id != row["video_id"]:
        raise VideoMismatch()
    lang = subtitles.valid_lang(lang)
    vtt = subtitles.to_vtt(data)
    sub = public_subs.get(lib, row["sub_id"])
    folder = sub.get("folder") if isinstance(sub, dict) else None
    if not isinstance(folder, str) or not _inside(lib.vault_root, folder):
        with transaction(conn):
            conn.execute("UPDATE fetch_tasks SET status = 'cancelled', error = '订阅已经不在了' WHERE id = ?", (task_id,))
        raise Gone()
    cache_name, prefs = _cache_for(sub)
    if lang.split("-")[0].lower() not in {str(p).split("-")[0].lower() for p in prefs}:
        raise subtitles.BadSubtitle(f"这个订阅只收这些语言的字幕：{'、'.join(prefs)}")
    _write_cache(folder, cache_name, row["video_id"], lang, vtt)
    with transaction(conn):
        done = conn.execute("UPDATE fetch_tasks SET status = 'done', done_at = ?, error = '' WHERE id = ? AND status = 'leased'"
                            " AND leased_by = ?", (stamp, task_id, account_id)).rowcount
    if not done:
        raise NotLeased()


def fail(conn: sqlite3.Connection, account_id: str, task_id: str, reason: str, now: Optional[int] = None) -> str:
    """租着的人报告取不到。次数没满放回 open，满了记 failed。返回新状态。"""
    stamp = _now(now)
    if not granted(conn, account_id):
        raise NotGranted()
    with transaction(conn):
        row = _mine(conn, account_id, task_id, stamp)
        attempts = row["attempts"] + 1
        status = "failed" if attempts >= MAX_ATTEMPTS else "open"
        conn.execute("UPDATE fetch_tasks SET status = ?, attempts = ?, error = ? WHERE id = ?",
                     (status, attempts, str(reason or "")[:200], task_id))
    return status


def _inside(root: str, path: str) -> bool:
    root, path = os.path.realpath(root), os.path.realpath(path)
    return path != root and os.path.commonpath([root, path]) == root


def _cache_for(sub: dict) -> tuple[str, list[str]]:
    """订阅处理时去哪个缓存目录、认哪些字幕语言找字幕。要和处理代码一致，放在 seam 里（只有 seam 能导入 apps）。"""
    from cloud.processing import seam
    return seam.subtitle_cache(sub)


def _write_cache(folder: str, cache_name: str, video_id: str, lang: str, vtt: str) -> None:
    """写进订阅的字幕缓存（pipeline.download_subtitle 的缓存格式：{视频}.{语言}.vtt 加 {视频}.meta.json）。
    已有的不覆盖：同一条只认第一份。"""
    import json
    cache = os.path.join(folder, ".cache", cache_name)
    os.makedirs(cache, exist_ok=True)
    for name, body in ((f"{video_id}.{lang}.vtt", vtt),
                       (f"{video_id}.meta.json", json.dumps({"description": "", "upload_date": "", "timestamp": None,
                                                              "title": "", "track": lang, "kind": "auto"}))):
        target = os.path.join(cache, name)
        if os.path.exists(target) and os.path.getsize(target) > 0:
            continue
        tmp = f"{target}.{new_id()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(body)
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


# ---------------------------------------------------------------- 管理后台

def counts(conn: sqlite3.Connection) -> dict:
    out = {"open": 0, "leased": 0, "done": 0, "failed": 0, "cancelled": 0}
    for r in conn.execute("SELECT status, count(*) AS n FROM fetch_tasks GROUP BY status"):
        out[r["status"]] = r["n"]
    return out


def recent(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    rows = conn.execute(
        "SELECT t.id, t.sub_id, t.video_id, t.status, t.attempts, t.created_at, t.done_at, t.error, a.email AS by_email"
        " FROM fetch_tasks t LEFT JOIN accounts a ON a.id = t.leased_by ORDER BY t.created_at DESC, t.rowid DESC LIMIT ?",
        (limit,)).fetchall()
    return [dict(r) for r in rows]


def grants(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT a.id, a.email, a.nickname, g.granted_at FROM fetch_grants g JOIN accounts a ON a.id = g.account_id"
                        " ORDER BY g.granted_at, a.email").fetchall()
    return [dict(r) for r in rows]


def grant(conn: sqlite3.Connection, admin_id: str, email: str, now: Optional[int] = None) -> bool:
    """授权。账号要存在且在用，不是管理员的 editor/user 都行。要在写事务里调。返回有没有改动。"""
    acct = conn.execute("SELECT id FROM accounts WHERE email = ? AND status = 'active'", (email.strip().lower(),)).fetchone()
    if acct is None:
        raise NotFound()
    stamp = _now(now)
    n = conn.execute("INSERT OR IGNORE INTO fetch_grants (account_id, granted_by, granted_at) VALUES (?, ?, ?)",
                     (acct["id"], admin_id, stamp)).rowcount
    if n:
        audit(conn, admin_id, "fetch.grant", acct["id"], "", stamp)
    return bool(n)


def revoke(conn: sqlite3.Connection, admin_id: str, account_id: str, now: Optional[int] = None) -> bool:
    stamp = _now(now)
    n = conn.execute("DELETE FROM fetch_grants WHERE account_id = ?", (account_id,)).rowcount
    if n:
        conn.execute("UPDATE fetch_tasks SET status = 'open', leased_by = NULL, lease_until = NULL"
                     " WHERE status = 'leased' AND leased_by = ?", (account_id,))     # 收回权限：它租着的放回去
        audit(conn, admin_id, "fetch.revoke", account_id, "", stamp)
    return bool(n)
