"""Run the private report queue independently of public subscription polling."""

from __future__ import annotations

import fcntl
import json
import os
import re
import unicodedata
from contextlib import closing
from datetime import datetime, timezone

from cloud.db import connect, db_path, open_db
from cloud.private import files, report_jobs, vaults

MAX_NOTE_CHARS = 12_000
POLL_SECONDS = 2


def run_one(conn, data_root, cipher, model, limits, stop, log) -> bool:
    job = report_jobs.claim(conn)
    if job is None:
        return False

    error = "云端报告处理失败，请检查笔记和 OpenRouter 密钥后重试"
    path = None
    try:
        if not report_jobs.account_active(conn, job["account_id"]):
            raise PermissionError()
        pv = vaults.locate(data_root, job["account_id"])
        vaults.ensure(pv)
        cache = files.AccountCache(pv.account_id)
        inputs = {}
        for source, expected_sha in json.loads(job["sources"]):
            data, sha = files.read(pv, cache, source)
            if sha != expected_sha:
                raise files.PreconditionFailed(sha)
            body = data.decode("utf-8")[:MAX_NOTE_CHARS]
            if not body.strip():
                raise ValueError("empty material")
            inputs[source] = body

        from cloud.processing import seam

        api_key = report_jobs.credential(cipher, job)
        content = seam.private_report(job["kind"], job["title"], inputs, api_key, model, stop.is_set)
        if stop.is_set() or not report_jobs.account_active(conn, job["account_id"]):
            raise PermissionError()
        report_name = re.sub(r"[^\w -]", "", unicodedata.normalize("NFC", job["title"]))[:28].strip(" _-") or report_jobs.KINDS[job["kind"]]
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
        candidate = f"Spark/报告/{report_jobs.KINDS[job['kind']]}/{day} {report_name}-{job['id'][:12]}.md"
        files.write(pv, cache, candidate, content.replace(api_key, "[已隐藏]").encode("utf-8"),
                    if_none_match=True, limits=limits)
        path = candidate
    except files.PreconditionFailed:
        error = "选中的文件已更新，或报告路径已存在，请刷新后重新提交"
    except Exception as e:  # 无论模型错误、文件名还是材料都不进日志
        log(f"私有报告任务失败（{type(e).__name__}）")
    report_jobs.finish(conn, job["id"], path=path, error=None if path else error)
    return True


def run(data_root, cipher, model, limits, stop, log) -> None:
    open_db(data_root).close()
    lock_path = os.path.join(os.path.dirname(db_path(data_root)), "private-report-worker.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        with closing(connect(db_path(data_root))) as conn:
            report_jobs.recover(conn)
            while not stop.is_set():
                try:
                    if run_one(conn, data_root, cipher, model, limits, stop, log):
                        continue
                except Exception as e:
                    log(f"私有报告队列暂不可用（{type(e).__name__}）")
                stop.wait(POLL_SECONDS)
    finally:
        os.close(fd)
