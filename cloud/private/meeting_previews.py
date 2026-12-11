"""Short-lived meeting link discovery requests and encrypted printable results."""

import json

from cloud.accounts.common import new_id, now
from cloud.db import transaction
from cloud.private import report_jobs

MAX_QUEUE = 12
TTL = 60 * 60
PREVIEW_LIMIT = 40


def _encrypt(cipher, account_id, item_id, data):
    return report_jobs.seal(cipher, account_id, item_id, json.dumps(data, ensure_ascii=False))


def _decrypt(cipher, account_id, item_id, payload):
    return json.loads(report_jobs.unseal(cipher, account_id, item_id, payload))


def submit(conn, cipher, account_id, links, agenda):
    timestamp = now()
    incoming = {"links": links, "agenda": agenda}
    with transaction(conn):
        conn.execute("DELETE FROM private_meeting_previews WHERE expires_at <= ?", (timestamp,))
        row = conn.execute(
            "SELECT id, status, payload FROM private_meeting_previews"
            " WHERE account_id = ? AND status IN ('queued', 'running')", (account_id,)
        ).fetchone()
        if row is not None:
            if _decrypt(cipher, account_id, row["id"], row["payload"]) == incoming:
                return {"id": row["id"], "status": row["status"]}
            raise report_jobs.Busy("你已有一项会议议题正在读取")
        pending = conn.execute(
            "SELECT count(*) FROM private_meeting_previews WHERE status IN ('queued', 'running')"
        ).fetchone()[0]
        if pending >= MAX_QUEUE:
            raise report_jobs.Busy("会议议题读取队列已满，请稍后再试")
        item_id = new_id()
        conn.execute(
            "INSERT INTO private_meeting_previews (id, account_id, status, created_at, expires_at, payload)"
            " VALUES (?, ?, 'queued', ?, ?, ?)",
            (item_id, account_id, timestamp, timestamp + TTL, _encrypt(cipher, account_id, item_id, incoming)),
        )
    return {"id": item_id, "status": "queued"}


def get(conn, cipher, account_id, item_id):
    row = conn.execute(
        "SELECT id, status, payload FROM private_meeting_previews"
        " WHERE id = ? AND account_id = ? AND expires_at > ?",
        (item_id, account_id, now()),
    ).fetchone()
    if row is None:
        return None
    data = {"id": row["id"], "status": row["status"]}
    if row["status"] == "done":
        data["result"] = _decrypt(cipher, account_id, item_id, row["payload"])
    return data


def claim(conn):
    queued = conn.execute(
        "SELECT id FROM private_meeting_previews WHERE status = 'queued' AND expires_at > ?"
        " ORDER BY created_at, id LIMIT 1", (now(),)
    ).fetchone()
    if queued is None:
        return None
    return conn.execute(
        "UPDATE private_meeting_previews SET status = 'running' WHERE id = ? AND status = 'queued'"
        " RETURNING id, account_id, payload", (queued["id"],)
    ).fetchone()


def inputs(cipher, job):
    return _decrypt(cipher, job["account_id"], job["id"], job["payload"])


def finish(conn, cipher, job, result):
    data = _encrypt(cipher, job["account_id"], job["id"], result) if result is not None else None
    conn.execute(
        "UPDATE private_meeting_previews SET status = ?, payload = ? WHERE id = ? AND status = 'running'",
        ("done" if result is not None else "failed", data, job["id"]),
    )


def release(conn, item_id):
    conn.execute("UPDATE private_meeting_previews SET status = 'queued' WHERE id = ? AND status = 'running'",
                 (item_id,))


def recover(conn):
    conn.execute("DELETE FROM private_meeting_previews WHERE expires_at <= ?", (now(),))
    conn.execute("UPDATE private_meeting_previews SET status = 'queued' WHERE status = 'running'")
