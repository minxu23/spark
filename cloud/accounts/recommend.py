"""推荐公共条目（Spark Cloud v0.3；规则来自 temp/cloud-v0.4-spec.md 第 4 节、cloud-分类订阅和广场-spec.md 第 4 节）。

这里只管表和规则，不看文件系统：「这个 path 能不能推荐」由接口层（cloud/api/square.py）查。

一条推荐「显示」要同时满足：没撤回、没被管理员下架、没有整条目被下架（recommend_blocks）、
推荐人账号是 active、推荐人现在有昵称。不显示的推荐不删，条件恢复后再显示。
推荐表里存账号 id，不存昵称：显示时按当前昵称取，改名后旧推荐显示新昵称。

限速：每个账号滚动 24 小时最多 20 次 POST（含以后剪藏推荐，共用 reserve 的键 recommend_key）。
POST 因别的原因被拒（404、400、403、409）时接口层退回这次计数。撤回不计数。
同时有效（没撤回、没下架）的最多 500 条。
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from typing import Iterable, Optional

from cloud.accounts import ratelimit
from cloud.accounts.common import ADMIN_ACTOR, audit, invisible_char, new_id, now as _now
from cloud.db.connection import transaction

MAX_NOTE = 140
MAX_ACTIVE = 500
LIMIT_PER_WINDOW = 20
WINDOW_SECONDS = ratelimit.MAX_WINDOW_SECONDS
MAX_RECOMMENDERS_SHOWN = 20
MAX_LISTED = 200
BAD_NOTE_MESSAGE = f"附言最多 {MAX_NOTE} 个字，只能一行，不能有控制字符"

# 显示的推荐：从 recommendations r、accounts a 取。别处拼 SQL 都用这一段。
VISIBLE_FROM = (" FROM recommendations r JOIN accounts a ON a.id = r.account_id"
                " WHERE r.withdrawn_at IS NULL AND r.hidden_at IS NULL AND a.status = 'active'"
                " AND a.nickname IS NOT NULL"
                " AND NOT EXISTS (SELECT 1 FROM recommend_blocks b WHERE b.path = r.path)")


class NicknameRequired(Exception):
    pass


class Hidden(Exception):
    pass


class TooMany(Exception):
    pass


class NotFound(Exception):
    pass


def limit_key(account_id: str) -> str:
    """推荐限速的键。剪藏推荐（第 c 批）用同一个键，两种推荐共用 20 次。"""
    return ratelimit.key("recommend", "", account_id)


def reserve(conn: sqlite3.Connection, account_id: str, now: Optional[int] = None) -> int:
    """占一次名额。满了抛 RateLimited。返回行号，被别的原因拒绝时交给 release_slot。"""
    return ratelimit.reserve(conn, limit_key(account_id), now, limit=LIMIT_PER_WINDOW, window=WINDOW_SECONDS)


def release_slot(conn: sqlite3.Connection, attempt_id: int) -> None:
    ratelimit.release(conn, attempt_id)


def clean_note(raw) -> str:
    """附言：NFC，去首尾空白，最多 140 个字符，只能一行，不能有控制、零宽、双向字符和别的看不见的字符（common.invisible_char）。不合规抛 ValueError。"""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError(BAD_NOTE_MESSAGE)
    text = unicodedata.normalize("NFC", raw).strip()
    if len(text) > MAX_NOTE:
        raise ValueError(BAD_NOTE_MESSAGE)
    if any(invisible_char(c) for c in text):          # 跟昵称同一张表（common.invisible_char）
        raise ValueError(BAD_NOTE_MESSAGE)
    return text


# ---------------------------------------------------------------- 本人的写

def post(conn: sqlite3.Connection, account_id: str, path: str, note: str, now: Optional[int] = None) -> bool:
    """推荐或改附言。返回 created（新推荐，含撤回后再推荐）。没昵称 NicknameRequired；这一条或整个条目被下架 Hidden；
    同时有效的到了 500 条 TooMany。note 要先过 clean_note。"""
    t = _now(now)
    with transaction(conn):
        return post_in_transaction(conn, account_id, path, note, t)


def post_in_transaction(conn: sqlite3.Connection, account_id: str, path: str, note: str, t: int) -> bool:
    """同 post，但在调用方的写事务里做（广场剪藏发布时跟 draft → active 放在同一个事务，失败一起回滚）。"""
    acct = conn.execute("SELECT nickname, status FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if acct is None or acct["status"] != "active" or acct["nickname"] is None:
        raise NicknameRequired()
    if conn.execute("SELECT 1 FROM recommend_blocks WHERE path = ?", (path,)).fetchone():
        raise Hidden()
    row = conn.execute("SELECT id, note, withdrawn_at, hidden_at FROM recommendations"
                       " WHERE account_id = ? AND path = ?", (account_id, path)).fetchone()
    if row is not None and row["hidden_at"] is not None:
        raise Hidden()
    if row is not None and row["withdrawn_at"] is None:
        if row["note"] != note:
            conn.execute("UPDATE recommendations SET note = ?, updated_at = ? WHERE id = ?", (note, t, row["id"]))
        return False
    active = conn.execute("SELECT COUNT(*) FROM recommendations WHERE account_id = ?"
                          " AND withdrawn_at IS NULL AND hidden_at IS NULL", (account_id,)).fetchone()[0]
    if active >= MAX_ACTIVE:
        raise TooMany()
    if row is not None:
        conn.execute("UPDATE recommendations SET note = ?, first_at = ?, updated_at = ?, withdrawn_at = NULL"
                     " WHERE id = ?", (note, t, t, row["id"]))
    else:
        conn.execute("INSERT INTO recommendations (id, account_id, path, note, first_at, updated_at)"
                     " VALUES (?, ?, ?, ?, ?, ?)", (new_id(), account_id, path, note, t, t))
    return True


def withdraw(conn: sqlite3.Connection, account_id: str, path: str, now: Optional[int] = None) -> None:
    """撤回本人对这个 path 的推荐。没推荐过、已撤回都当成功。只动 account_id 自己的行。"""
    t = _now(now)
    with transaction(conn):
        conn.execute("UPDATE recommendations SET withdrawn_at = ?, updated_at = ?"
                     " WHERE account_id = ? AND path = ? AND withdrawn_at IS NULL", (t, t, account_id, path))


# ---------------------------------------------------------------- 读

def counts(conn: sqlite3.Connection, paths: Iterable[str]) -> dict[str, int]:
    """每个 path 现在显示的推荐人数（没有的是 0）。"""
    uniq = list(dict.fromkeys(paths))
    out = {p: 0 for p in uniq}
    for i in range(0, len(uniq), 400):
        chunk = uniq[i:i + 400]
        marks = ",".join("?" * len(chunk))
        for r in conn.execute(f"SELECT r.path AS path, COUNT(*) AS n{VISIBLE_FROM} AND r.path IN ({marks})"
                              " GROUP BY r.path", chunk):
            out[r["path"]] = int(r["n"])
    return out


def visible_groups(conn: sqlite3.Connection) -> list[tuple[str, int, int]]:
    """[(path, 最近一次推荐的时刻, 人数)]，全部有显示推荐的 path。"""
    return [(r["path"], int(r["last_at"]), int(r["n"])) for r in conn.execute(
        f"SELECT r.path AS path, MAX(r.first_at) AS last_at, COUNT(*) AS n{VISIBLE_FROM} GROUP BY r.path")]


def recommenders(conn: sqlite3.Connection, paths: list[str], per_path: int = MAX_RECOMMENDERS_SHOWN) -> dict[str, list[dict]]:
    """每个 path 的推荐人（最近的在前，最多 per_path 个）：[{"nickname", "note", "at"}]。不含账号 id、邮箱。"""
    out: dict[str, list[dict]] = {p: [] for p in paths}
    for i in range(0, len(paths), 400):
        chunk = paths[i:i + 400]
        marks = ",".join("?" * len(chunk))
        for r in conn.execute(f"SELECT r.path AS path, a.nickname AS nickname, r.note AS note, r.first_at AS at"
                              f"{VISIBLE_FROM} AND r.path IN ({marks}) ORDER BY r.first_at DESC, r.id", chunk):
            lst = out[r["path"]]
            if len(lst) < per_path:
                lst.append({"nickname": r["nickname"], "note": r["note"], "at": int(r["at"])})
    return out


def listing(conn: sqlite3.Connection, path: str, me: str, limit: int = MAX_LISTED) -> tuple[int, list[dict]]:
    """一个条目的全部显示的推荐（最近的在前，最多 limit 条）。返回 (总人数, 列表)。"""
    rows = conn.execute(f"SELECT a.nickname AS nickname, r.note AS note, r.first_at AS at, r.account_id AS aid"
                        f"{VISIBLE_FROM} AND r.path = ? ORDER BY r.first_at DESC, r.id", (path,)).fetchall()
    items = [{"nickname": r["nickname"], "note": r["note"], "at": int(r["at"]), "mine": r["aid"] == me}
             for r in rows[:limit]]
    return len(rows), items


# ---------------------------------------------------------------- 管理员

_ID = re.compile(r"^[0-9a-f]{6,32}$")


def _find(conn: sqlite3.Connection, rec_id: str) -> sqlite3.Row:
    """推荐 id（完整，或至少 6 位的唯一前缀）。找不到或有歧义抛 NotFound。"""
    if not isinstance(rec_id, str) or not _ID.match(rec_id):
        raise NotFound(rec_id)
    rows = conn.execute("SELECT * FROM recommendations WHERE id >= ? AND id < ? LIMIT 2",
                        (rec_id, rec_id + "g")).fetchall()           # 十六进制字符都小于 g：前缀范围查询
    if len(rows) != 1:
        raise NotFound(rec_id)
    return rows[0]


def hide(conn: sqlite3.Connection, rec_id: str, actor: str = ADMIN_ACTOR, now: Optional[int] = None,
         note: str = "") -> dict:
    """下架一条推荐（附言不当时用）。重复调结果一样。写审计 recommend.hide。"""
    t = _now(now)
    with transaction(conn):
        row = _find(conn, rec_id)
        if row["hidden_at"] is None:
            conn.execute("UPDATE recommendations SET hidden_at = ? WHERE id = ?", (t, row["id"]))
            audit(conn, actor, "recommend.hide", row["id"], f"path={row['path']}{note}", at=t)
        return {"id": row["id"], "path": row["path"], "hidden": True}


def unhide(conn: sqlite3.Connection, rec_id: str, actor: str = ADMIN_ACTOR, now: Optional[int] = None,
           note: str = "") -> dict:
    t = _now(now)
    with transaction(conn):
        row = _find(conn, rec_id)
        if row["hidden_at"] is not None:
            conn.execute("UPDATE recommendations SET hidden_at = NULL WHERE id = ?", (row["id"],))
            audit(conn, actor, "recommend.unhide", row["id"], f"path={row['path']}{note}", at=t)
        return {"id": row["id"], "path": row["path"], "hidden": False}


def block_path(conn: sqlite3.Connection, path: str, actor: str = ADMIN_ACTOR, now: Optional[int] = None,
               note: str = "") -> bool:
    """整个条目不显示（square hide）：这个 path 的推荐都不显示，也不能再推荐。
    广场里的剪藏副本（square_items）同时标 hidden。返回是不是新下架的。写审计 square.hide。"""
    if not isinstance(path, str) or not path or len(path) > 1024 or "\x00" in path:
        raise ValueError("path 不对")
    t = _now(now)
    with transaction(conn):
        new = conn.execute("INSERT OR IGNORE INTO recommend_blocks (path, blocked_by, blocked_at) VALUES (?, ?, ?)",
                           (path, actor, t)).rowcount == 1
        conn.execute("UPDATE square_items SET status = 'hidden' WHERE path = ? AND status = 'active'", (path,))
        if new:
            audit(conn, actor, "square.hide", path, note.strip(), at=t)
        return new


def unblock_path(conn: sqlite3.Connection, path: str, actor: str = ADMIN_ACTOR, now: Optional[int] = None,
                 note: str = "") -> bool:
    t = _now(now)
    with transaction(conn):
        gone = conn.execute("DELETE FROM recommend_blocks WHERE path = ?", (path,)).rowcount == 1
        conn.execute("UPDATE square_items SET status = 'active' WHERE path = ? AND status = 'hidden'", (path,))
        if gone:
            audit(conn, actor, "square.unhide", path, note.strip(), at=t)
        return gone


def blocked_paths(conn: sqlite3.Connection) -> list[dict]:
    return [{"path": r["path"], "blocked_by": r["blocked_by"], "blocked_at": r["blocked_at"]}
            for r in conn.execute("SELECT * FROM recommend_blocks ORDER BY blocked_at DESC, path")]


def admin_list(conn: sqlite3.Connection, path: Optional[str] = None, email: Optional[str] = None,
               limit: int = MAX_LISTED) -> list[dict]:
    """给管理员看的推荐列表（含撤回的、下架的），最近的在前。带推荐 id 和账号邮箱（管理员界面可以看）。"""
    sql = ("SELECT r.id, r.path, r.note, r.first_at, r.withdrawn_at, r.hidden_at, a.email, a.nickname, a.status"
           " FROM recommendations r JOIN accounts a ON a.id = r.account_id WHERE 1 = 1")
    args: list = []
    if path:
        sql += " AND r.path = ?"
        args.append(path)
    if email:
        sql += " AND a.email = ?"
        args.append(email.strip().lower())
    sql += " ORDER BY r.first_at DESC, r.id LIMIT ?"
    args.append(limit)
    out = []
    for r in conn.execute(sql, args):
        state = ("withdrawn" if r["withdrawn_at"] is not None else "hidden" if r["hidden_at"] is not None
                 else "disabled" if r["status"] != "active" else "shown")
        out.append({"id": r["id"], "path": r["path"], "note": r["note"], "at": r["first_at"], "email": r["email"],
                    "nickname": r["nickname"], "state": state})
    return out


def square_summary(conn: sqlite3.Connection, limit: int = MAX_LISTED) -> list[dict]:
    """给管理员看的广场：每个有显示推荐的 path 一行（最近一次推荐在前）加是否被整条下架。"""
    blocked = {b["path"] for b in blocked_paths(conn)}
    rows = sorted(visible_groups(conn), key=lambda x: (x[1], x[0]), reverse=True)[:limit]
    out = [{"path": p, "last_at": last, "count": n, "blocked": False} for p, last, n in rows]
    shown = {x["path"] for x in out}
    # 整条下架的条目：推荐都不显示，所以另列，管理员才找得到它们来恢复
    for p in sorted(blocked - shown):
        out.append({"path": p, "last_at": None, "count": 0, "blocked": True})
    return out
