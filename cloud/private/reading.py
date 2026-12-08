"""An account's stars and reading list. Deleting a flag never changes the source document."""

from cloud.accounts.common import now
from cloud.db import transaction

FLAGS = ("starred", "later")
SCOPES = ("public", "private")
MAX_FLAGS = 1000


class Full(RuntimeError):
    pass


def document(conn, account_id, scope, path):
    flags = {row["flag"] for row in conn.execute(
        "SELECT flag FROM reading_flags WHERE account_id = ? AND scope = ? AND path = ?", (account_id, scope, path),
    )}
    return {flag: flag in flags for flag in FLAGS}


def list_items(conn, account_id, flag):
    return [dict(row) for row in conn.execute(
        "SELECT scope, path, title, added_at FROM reading_flags WHERE account_id = ? AND flag = ?"
        " ORDER BY added_at DESC, scope, path",
        (account_id, flag),
    )]


def set_flag(conn, account_id, scope, path, flag, title, enabled):
    key = (account_id, flag, scope, path)
    with transaction(conn):
        if enabled:
            current = conn.execute(
                "SELECT 1 FROM reading_flags WHERE account_id = ? AND flag = ? AND scope = ? AND path = ?", key,
            ).fetchone()
            if not current and conn.execute(
                "SELECT count(*) FROM reading_flags WHERE account_id = ? AND flag = ?", (account_id, flag),
            ).fetchone()[0] >= MAX_FLAGS:
                raise Full()
            conn.execute(
                "INSERT INTO reading_flags (account_id, flag, scope, path, title, added_at) VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (account_id, flag, scope, path) DO UPDATE SET title = excluded.title",
                (*key, title, now()),
            )
        else:
            conn.execute(
                "DELETE FROM reading_flags WHERE account_id = ? AND flag = ? AND scope = ? AND path = ?", key,
            )
        return document(conn, account_id, scope, path)
