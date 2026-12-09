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
_COLUMNS = "id, title, host, kind, enabled, status, detail, next_at, checked_at"


class Full(ValueError):
    pass


class Duplicate(ValueError):
    pass


def add(conn, cipher, account_id, *, title, host, url, kind, model_key, asr_key):
    identity = hashlib.sha256(url.encode("utf-8")).digest()
    item_id = new_id()
    payload = json.dumps({"url": url, "model_key": model_key, "asr_key": asr_key}, ensure_ascii=False)
    protected = report_jobs.seal(cipher, account_id, "feed-" + item_id, payload)
    stamp = now()
    with transaction(conn):
        count = conn.execute("SELECT count(*) FROM private_feeds WHERE account_id = ?", (account_id,)).fetchone()[0]
        if count >= MAX_PER_ACCOUNT:
            raise Full()
        try:
            conn.execute(
                "INSERT INTO private_feeds (id, account_id, title, host, kind, identity, config, created_at, next_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (item_id, account_id, title, host, kind, identity, protected, stamp, stamp),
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


def change(conn, account_id, item_id, action):
    with transaction(conn):
        row = get(conn, account_id, item_id)
        if row is None:
            return None
        if action == "pause":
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
        " WHERE f.id = ? AND f.enabled = 1 AND a.status = 'active' AND a.role IN ('user', 'editor')",
        (feed_id,),
    ).fetchone() is not None


def finish(conn, feed_id, *, ok, detail, continue_batch=False):
    stamp = now()
    conn.execute(
        "UPDATE private_feeds SET status = ?, checked_at = ?, detail = ?,"
        " next_at = CASE WHEN ? THEN min(next_at, ?) ELSE next_at END WHERE id = ?",
        ("done" if ok else "failed", stamp, detail, continue_batch, stamp + 30, feed_id),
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
    conn.execute("UPDATE private_feed_items SET saved = 1 WHERE feed_id = ? AND item_id = ?", (feed_id, item_id))


def items(conn, account_id, feed_id):
    if get(conn, account_id, feed_id) is None:
        return None
    return [dict(row) for row in conn.execute(
        "SELECT i.title, i.published, i.path FROM private_feed_items i JOIN private_feeds f ON f.id = i.feed_id"
        " WHERE f.account_id = ? AND f.id = ? AND i.saved = 1 ORDER BY i.published DESC, i.path DESC LIMIT 200",
        (account_id, feed_id),
    )]
