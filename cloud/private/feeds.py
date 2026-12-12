"""Private feed definitions and deduplication. Feed URLs and optional model credentials are encrypted."""

from __future__ import annotations

import hashlib
import json
import sqlite3

from cloud.accounts.common import new_id, now
from cloud.db import transaction
from cloud.private import report_jobs

MAX_PER_ACCOUNT = 20
INTERVAL = 60 * 60
_COLUMNS = "id, title, host, kind, enabled, status, detail, next_at, checked_at, run_mode"


class Full(ValueError):
    pass


class Duplicate(ValueError):
    pass


def add(conn, cipher, account_id, *, title, host, url, kind, model_key, asr_key, run_mode='auto', summary_length='medium'):
    identity = hashlib.sha256(url.encode("utf-8")).digest()
    item_id = new_id()
    payload = json.dumps({"url": url, "model_key": model_key, "asr_key": asr_key, "summary_length": summary_length},
                         ensure_ascii=False)
    protected = report_jobs.seal(cipher, account_id, "feed-" + item_id, payload)
    stamp = now()
    with transaction(conn):
        count = conn.execute("SELECT count(*) FROM private_feeds WHERE account_id = ?", (account_id,)).fetchone()[0]
        if count >= MAX_PER_ACCOUNT:
            raise Full()
        try:
            conn.execute(
                "INSERT INTO private_feeds (id, account_id, title, host, kind, identity, config, created_at, next_at, run_mode)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (item_id, account_id, title, host, kind, identity, protected, stamp, stamp, run_mode),
            )
        except sqlite3.IntegrityError as e:
            if e.sqlite_errorname == "SQLITE_CONSTRAINT_UNIQUE":
                raise Duplicate() from None
            raise
    return get(conn, account_id, item_id)


def get(conn, account_id, item_id):
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM private_feeds WHERE account_id = ? AND id = ?", (account_id, item_id),
    ).fetchone()
    return dict(row) if row else None


def listing(conn, account_id):
    return [dict(row) for row in conn.execute(
        f"SELECT {_COLUMNS} FROM private_feeds WHERE account_id = ? ORDER BY created_at DESC, id", (account_id,),
    )]


def change(conn, account_id, item_id, action, title=None, run_mode=None):
    with transaction(conn):
        row = get(conn, account_id, item_id)
        if row is None:
            return None
        if row["run_mode"] == "once" and row["status"] == "done" and not row["enabled"] and action != "rename":
            return row
        if action in ("resume", "check", "mode") and not conn.execute(
                "SELECT length(config) FROM private_feeds WHERE id = ?", (item_id,)).fetchone()[0]:
            raise ValueError("这个私人订阅的钥匙已清除，不能再启用。请移除后重新添加")   # 转公共或账号停用后清过
        if action == "rename":
            conn.execute("UPDATE private_feeds SET title = ? WHERE id = ?", (title, item_id))
        elif action == "mode":
            if row["run_mode"] == "once" or row["status"] == "running" or conn.execute(
                "SELECT 1 FROM private_feed_candidates WHERE feed_id = ? AND requested = 1", (item_id,)
            ).fetchone():
                raise ValueError("请等当前任务完成后再切换处理方式")
            if row["run_mode"] != run_mode:
                conn.execute("DELETE FROM private_feed_candidates WHERE feed_id = ?", (item_id,))
                conn.execute("UPDATE private_feeds SET run_mode = ?, next_at = ?,"
                             " status = CASE WHEN enabled THEN 'queued' ELSE status END WHERE id = ?",
                             (run_mode, now(), item_id))
        elif action == "pause":
            conn.execute("UPDATE private_feeds SET enabled = 0 WHERE id = ?", (item_id,))
        elif action == "resume" or row["enabled"]:
            conn.execute(
                "UPDATE private_feeds SET enabled = 1, next_at = ?,"
                " status = CASE WHEN status = 'running' THEN status ELSE 'queued' END WHERE id = ?",
                (now(), item_id),
            )
        return get(conn, account_id, item_id)


def remove(conn, account_id, item_id) -> bool:
    return bool(conn.execute("DELETE FROM private_feeds WHERE account_id = ? AND id = ?", (account_id, item_id)).rowcount)


def config(cipher, feed):
    return json.loads(report_jobs.unseal(cipher, feed["account_id"], "feed-" + feed["id"], feed["config"]))


def recover(conn):
    conn.execute(
        "UPDATE private_feeds SET status = 'failed', detail = '上次检查中断，下次会继续' WHERE status = 'running'"
    )


def claim(conn):
    stamp = now()
    with transaction(conn):
        row = conn.execute(
            "SELECT f.* FROM private_feeds f JOIN accounts a ON a.id = f.account_id"
            " WHERE f.enabled = 1 AND f.status != 'running' AND f.next_at <= ?"
            " AND a.status = 'active' AND a.role IN ('user', 'editor') ORDER BY f.next_at, f.id LIMIT 1",
            (stamp,),
        ).fetchone()
        if row is None:
            return None
        conn.execute("UPDATE private_feeds SET status = 'running', next_at = ? WHERE id = ?", (stamp + INTERVAL, row["id"]))
    return dict(row)


def active(conn, feed_id):
    return conn.execute(
        "SELECT 1 FROM private_feeds f JOIN accounts a ON a.id = f.account_id"
        " WHERE f.id = ? AND f.enabled = 1 AND a.status = 'active' AND a.role IN ('user', 'editor')"
        " AND a.purging_at IS NULL",
        (feed_id,),
    ).fetchone() is not None


def finish(conn, feed_id, *, ok, detail, continue_batch=False):
    stamp = now()
    conn.execute(
        "UPDATE private_feeds SET status = ?, checked_at = ?, detail = ?,"
        " next_at = CASE WHEN ? THEN min(next_at, ?) ELSE next_at END,"
        " enabled = CASE WHEN run_mode = 'once' AND ? AND NOT ? THEN 0 ELSE enabled END,"
        " config = CASE WHEN run_mode = 'once' AND ? AND NOT ? THEN X'' ELSE config END WHERE id = ?",
        ("done" if ok else "failed", stamp, detail, continue_batch, stamp + 30,
         ok, continue_batch, ok, continue_batch, feed_id),
    )


def reserve(conn, feed_id, item_id, proposed, title, published):
    with transaction(conn):
        if not active(conn, feed_id):
            return None
        conn.execute(
            "INSERT OR IGNORE INTO private_feed_items (feed_id, item_id, path, title, published) VALUES (?, ?, ?, ?, ?)",
            (feed_id, item_id, proposed, title, published),
        )
        row = conn.execute("SELECT path, saved FROM private_feed_items WHERE feed_id = ? AND item_id = ?",
                           (feed_id, item_id)).fetchone()
        return row["path"] if row and not row["saved"] else None


def saved(conn, feed_id, item_id):
    return conn.execute(
        "SELECT 1 FROM private_feed_items WHERE feed_id = ? AND item_id = ? AND saved = 1", (feed_id, item_id),
    ).fetchone() is not None


def mark_saved(conn, feed_id, item_id):
    with transaction(conn):
        conn.execute("UPDATE private_feed_items SET saved = 1 WHERE feed_id = ? AND item_id = ?", (feed_id, item_id))
        conn.execute("DELETE FROM private_feed_candidates WHERE feed_id = ? AND item_id = ?", (feed_id, item_id))


def items(conn, account_id, feed_id):
    if get(conn, account_id, feed_id) is None:
        return None
    return [dict(row) for row in conn.execute(
        "SELECT i.title, i.published, i.path FROM private_feed_items i JOIN private_feeds f ON f.id = i.feed_id"
        " WHERE f.account_id = ? AND f.id = ? AND i.saved = 1 ORDER BY i.published DESC, i.path DESC LIMIT 200",
        (account_id, feed_id),
    )]



def library_items(conn, account_id, kind):
    return [dict(row) for row in conn.execute(
        "SELECT i.title, i.published, i.path, f.title AS feed_title, f.id AS feed_id"
        " FROM private_feed_items i JOIN private_feeds f ON f.id = i.feed_id"
        " WHERE f.account_id = ? AND f.kind = ? AND i.saved = 1"
        " ORDER BY i.published DESC, i.path DESC LIMIT 200", (account_id, kind),
    )]


def candidates(conn, account_id, feed_id):
    if get(conn, account_id, feed_id) is None:
        return None
    return [dict(row) for row in conn.execute(
        "SELECT item_id, title, published, requested FROM private_feed_candidates"
        " WHERE feed_id = ? ORDER BY published DESC, item_id", (feed_id,),
    )]


def _candidate_key(feed_id, item_id):
    return f"feed-candidate-{feed_id}-{item_id}"


def discover(conn, cipher, feed_id, account_id, entries):
    with transaction(conn):
        if not active(conn, feed_id):
            return 0
        conn.execute("DELETE FROM private_feed_candidates WHERE feed_id = ? AND requested = 0", (feed_id,))
        for entry in entries:
            if saved(conn, feed_id, entry["id"]):
                continue
            item_id = entry["id"]
            payload = report_jobs.seal(cipher, account_id, _candidate_key(feed_id, item_id),
                                       json.dumps(entry, ensure_ascii=False))
            conn.execute(
                "INSERT OR IGNORE INTO private_feed_candidates (feed_id, item_id, title, published, payload)"
                " VALUES (?, ?, ?, ?, ?)", (feed_id, item_id, entry["title"], entry["day"], payload),
            )
        return conn.execute("SELECT count(*) FROM private_feed_candidates WHERE feed_id = ? AND requested = 0",
                            (feed_id,)).fetchone()[0]


def select_candidates(conn, account_id, feed_id, ids):
    with transaction(conn):
        feed = get(conn, account_id, feed_id)
        if feed is None:
            raise LookupError()
        if feed["run_mode"] != "manual" or not feed["enabled"]:
            raise ValueError("请先开启这个手动订阅")
        available = {row["item_id"] for row in candidates(conn, account_id, feed_id)}
        if not set(ids) <= available:
            raise ValueError("部分条目已变更，请刷新后重选")
        conn.executemany(
            "UPDATE private_feed_candidates SET requested = 1 WHERE feed_id = ? AND item_id = ?",
            [(feed_id, item_id) for item_id in ids],
        )
        conn.execute("UPDATE private_feeds SET next_at = ?,"
                     " status = CASE WHEN status = 'running' THEN status ELSE 'queued' END WHERE id = ?",
                     (now(), feed_id))


def requested(conn, cipher, feed_id, account_id, limit):
    return [json.loads(report_jobs.unseal(cipher, account_id, _candidate_key(feed_id, row["item_id"]), row["payload"]))
            for row in conn.execute(
                "SELECT item_id, payload FROM private_feed_candidates WHERE feed_id = ? AND requested = 1"
                " ORDER BY published DESC, item_id LIMIT ?", (feed_id, limit),
            )]



def pending_items(conn, account_id, kind):
    return [dict(row) for row in conn.execute(
        "SELECT c.item_id, c.title, c.published, c.requested, f.id AS feed_id,"
        " f.title AS feed_title, f.enabled FROM private_feed_candidates c"
        " JOIN private_feeds f ON f.id = c.feed_id WHERE f.account_id = ? AND f.kind = ?"
        " ORDER BY c.published DESC, c.item_id LIMIT 200", (account_id, kind),
    )]



def output_folder(conn, feed_id):
    row = conn.execute("SELECT path FROM private_feed_items WHERE feed_id = ? ORDER BY rowid LIMIT 1",
                       (feed_id,)).fetchone()
    return row["path"].rsplit("/", 1)[0] if row else None
