"""Queue for reports generated from a single account's explicitly selected private notes."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from cloud.accounts.common import new_id, now
from cloud.db import transaction

KEY_ENV = "SPARK_CLOUD_REPORT_KEY_FILE"
MAX_SOURCES = 12
MEETING_MAX_CHARS = 18_000
MAX_QUEUED = 32
MAX_TRANSCRIPTIONS = 8
TRANSCRIPTION_TTL = 7 * 24 * 60 * 60
QUEUE_TTL = 30 * 60
HISTORY_TTL = 30 * 24 * 60 * 60
KINDS = {"insight": "洞察分析", "review": "复盘", "meeting": "会议纪要", "transcribe": "文字记录"}
ID_PATTERN = re.compile(r"[0-9a-f]{32}")
SHA_PATTERN = re.compile(r"[0-9a-f]{40}")
API_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]{12,256}")
_PUBLIC_COLUMNS = "id, kind, title, status, created_at, updated_at, path, error"


class Unavailable(RuntimeError):
    pass


class Busy(RuntimeError):
    pass


def load_cipher():
    key_file = os.environ.get(KEY_ENV)
    if not key_file:
        return None
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        with Path(key_file).open("rb") as stream:
            key = stream.read(33)
        return AESGCM(key) if len(key) == 32 else None
    except (OSError, ValueError):
        return None


def _associated_data(account_id: str, job_id: str) -> bytes:
    return f"spark-report-v1:{account_id}:{job_id}".encode("ascii")


def seal(cipher, account_id: str, item_id: str, value: str) -> bytes:
    nonce = os.urandom(12)
    return nonce + cipher.encrypt(nonce, value.encode("utf-8"), _associated_data(account_id, item_id))


def unseal(cipher, account_id: str, item_id: str, value: bytes) -> str:
    return cipher.decrypt(value[:12], value[12:], _associated_data(account_id, item_id)).decode("utf-8")


def enqueue(conn, cipher, account_id: str, kind: str, title: str, sources: list | dict, api_key: str,
            *, dedup_key: str | None = None) -> dict:
    if cipher is None:
        raise Unavailable()
    job_id = new_id()
    encrypted = seal(cipher, account_id, job_id, api_key)
    timestamp = now()
    with transaction(conn):
        if dedup_key is not None:
            previous = conn.execute(
                f"SELECT {_PUBLIC_COLUMNS} FROM private_report_jobs WHERE account_id = ? AND dedup_key = ?",
                (account_id, dedup_key),
            ).fetchone()
            if previous:
                return dict(previous)
        is_transcription = kind == "transcribe"
        count = conn.execute(
            "SELECT count(*) FROM private_report_jobs WHERE account_id = ? AND (kind = 'transcribe') = ?"
            " AND status IN ('queued', 'running')", (account_id, is_transcription),
        ).fetchone()[0]
        if count >= (MAX_TRANSCRIPTIONS if is_transcription else 1):
            raise Busy(f"转写队列最多容纳 {MAX_TRANSCRIPTIONS} 项待处理录音" if is_transcription
                       else "你已有一项工作台任务正在排队或运行")
        if conn.execute("SELECT count(*) FROM private_report_jobs WHERE status = 'queued'"
                        " AND (kind = 'transcribe') = ?", (is_transcription,)).fetchone()[0] >= MAX_QUEUED:
            raise Busy("工作台队列已满，请稍后再试")
        conn.execute(
            "INSERT INTO private_report_jobs (id, account_id, kind, title, sources, credential, status, created_at,"
            " updated_at, dedup_key) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)",
            (job_id, account_id, kind, title, json.dumps(sources, ensure_ascii=False), encrypted, timestamp,
             timestamp, dedup_key),
        )
    return dict(conn.execute(
        f"SELECT {_PUBLIC_COLUMNS} FROM private_report_jobs WHERE id = ? AND account_id = ?", (job_id, account_id),
    ).fetchone())


def list_for_account(conn, account_id: str) -> list[dict]:
    return [dict(row) for row in conn.execute(
        f"SELECT {_PUBLIC_COLUMNS} FROM private_report_jobs WHERE account_id = ?"
        " ORDER BY (status IN ('queued', 'running')) DESC, created_at DESC, id DESC LIMIT 50", (account_id,),
    )]


def transcription_queue(conn, account_id):
    row = conn.execute("SELECT stopped FROM private_transcription_pauses WHERE account_id = ?", (account_id,)).fetchone()
    state = {"paused": row is not None, "max_pending": MAX_TRANSCRIPTIONS}
    if row is not None and row["stopped"]:
        state["stopped"] = True
    return state


def set_paused(conn, account_id, paused, *, stopped=False):
    if paused:
        conn.execute(
            "INSERT INTO private_transcription_pauses (account_id, stopped) VALUES (?, ?)"
            " ON CONFLICT (account_id) DO UPDATE SET stopped = excluded.stopped", (account_id, int(stopped)),
        )
    else:
        conn.execute("DELETE FROM private_transcription_pauses WHERE account_id = ?", (account_id,))
    return transcription_queue(conn, account_id)


class AlreadyStarted(Exception):
    pass


def cancel_transcription(conn, account_id, job_id):
    with transaction(conn):
        row = conn.execute(
            "SELECT status, sources, error FROM private_report_jobs WHERE id = ? AND account_id = ? AND kind = 'transcribe'",
            (job_id, account_id),
        ).fetchone()
        if row is None:
            return None
        if row["status"] == "failed" and row["error"] == "已移出转写队列":
            return {}
        if row["status"] != "queued":
            raise AlreadyStarted()
        conn.execute(
            "UPDATE private_report_jobs SET status = 'failed', credential = NULL, sources = '[]', updated_at = ?,"
            " error = '已移出转写队列' WHERE id = ?", (now(), job_id),
        )
        return json.loads(row["sources"])


def _expire(conn, timestamp: int) -> None:
    conn.execute(
        "UPDATE private_report_jobs SET status = 'failed', credential = NULL, sources = '[]',"
        " updated_at = ?, error = '任务已过期，请重新提交' WHERE status = 'queued'"
        " AND created_at < CASE WHEN kind = 'transcribe' THEN ? ELSE ? END",
        (timestamp, timestamp - TRANSCRIPTION_TTL, timestamp - QUEUE_TTL),
    )
    conn.execute(
        "DELETE FROM private_report_jobs WHERE status IN ('done', 'failed') AND updated_at < ?",
        (timestamp - HISTORY_TTL,),
    )


def _staged_audio(rows) -> list[tuple[str, str]]:
    staged = []
    for row in rows:
        try:
            source = json.loads(row["sources"])
        except ValueError:
            continue
        if isinstance(source, dict) and isinstance(source.get("audio"), str):
            staged.append((row["account_id"], source["audio"]))
    return staged


def recover(conn) -> list[tuple[str, str]]:
    """Call only while holding the workbench-worker process lock.
    重启时正在跑的任务一律标为失败，不自动重试：转写会花用户的钱，一个让进程崩溃的录音不能每次重启都再跑一遍。
    返回被标为失败的转写任务暂存的录音 [(账号, 文件名)]，由调用方删文件。"""
    with transaction(conn):
        staged = _staged_audio(conn.execute(
            "SELECT account_id, sources FROM private_report_jobs WHERE status = 'running' AND kind = 'transcribe'"
        ).fetchall())
        conn.execute(
            "UPDATE private_report_jobs SET status = 'failed', credential = NULL, sources = '[]', updated_at = ?,"
            " error = CASE WHEN kind = 'transcribe' THEN '服务重启中断了转写，请重新提交'"
            " ELSE '服务重启中断了任务，请先在私有库检查结果，再决定是否重试' END WHERE status = 'running'",
            (now(),),
        )
    return staged


def purge_inactive(conn) -> list[tuple[str, str]]:
    """账号已停用时：排队中的任务标为失败并清掉密钥，订阅停用并清掉里面的密钥。
    返回这些任务暂存的录音 [(账号, 文件名)]，由调用方删文件。"""
    inactive = "SELECT id FROM accounts WHERE status <> 'active'"
    with transaction(conn):
        staged = _staged_audio(conn.execute(
            "SELECT account_id, sources FROM private_report_jobs WHERE status = 'queued'"
            f" AND account_id IN ({inactive})"
        ).fetchall())
        conn.execute(
            "UPDATE private_report_jobs SET status = 'failed', credential = NULL, sources = '[]', updated_at = ?,"
            f" error = '账号已停用，任务已取消' WHERE status = 'queued' AND account_id IN ({inactive})", (now(),),
        )
        conn.execute(
            f"UPDATE private_feeds SET enabled = 0, config = X'' WHERE account_id IN ({inactive}) AND length(config) > 0"
        )
    return staged


def claim(conn) -> dict | None:
    timestamp = now()
    with transaction(conn):
        _expire(conn, timestamp)
        row = conn.execute(
            "SELECT j.* FROM private_report_jobs j"
            " LEFT JOIN private_transcription_pauses p ON p.account_id = j.account_id"
            " WHERE j.status = 'queued' AND (j.kind != 'transcribe' OR p.account_id IS NULL)"
            " ORDER BY j.created_at, j.rowid LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        conn.execute("UPDATE private_report_jobs SET status = 'running', updated_at = ? WHERE id = ?", (timestamp, row["id"]))
        return dict(row)


def release_claim(conn, job_id):
    conn.execute("UPDATE private_report_jobs SET status = 'queued', updated_at = ?"
                 " WHERE id = ? AND status = 'running'", (now(), job_id))


def credential(cipher, job: dict) -> str:
    return unseal(cipher, job["account_id"], job["id"], job["credential"])


def account_active(conn, account_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM accounts WHERE id = ? AND status = 'active' AND role IN ('user', 'editor')"
        " AND purging_at IS NULL", (account_id,),   # 清除开始后不再往私有库写（v0.7 批 7c）
    ).fetchone() is not None


def finish(conn, job_id: str, *, path: str | None = None, error: str | None = None) -> None:
    conn.execute(
        "UPDATE private_report_jobs SET status = ?, credential = NULL, sources = '[]', updated_at = ?,"
        " path = ?, error = ? WHERE id = ? AND status = 'running'",
        ("done" if path else "failed", now(), path, error, job_id),
    )
