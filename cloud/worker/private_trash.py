"""worker 每天一次的私有区清理（v0.4 第 3 批，docs/云端规格/v0.4-私有区上传和回收区.md 2.6 节）。

cloud/worker/ 里只有这个文件导入 cloud.private（tests/test_cloud_isolation.py 管着），而且只调两件事：
- trash.expire：清掉进回收区满 private_trash_days 天的格子，每个写一行审计 private.trash_expired（actor 是 worker）。
- files.sweep_stale_tmp：清掉 tmp/ 里一小时以前的临时文件（进程被杀留下的）。以前只在这个账号再传大文件时清，
  孤儿临时文件会一直占用量。
两件事各拿一次本账号的库锁，不嵌套（库锁是 flock，同一进程里嵌套会等到超时）。

账号从 accounts 表来（含停用的）；库的位置只从 vaults.locate 来。账号目录没建过的跳过，不建目录。
一个账号出错不影响别的账号；日志只写条数和异常的类名，不写路径、文件名。
不读、不改库里（vault/）的东西。
"""

from __future__ import annotations

import sqlite3
import time
from typing import Callable, Optional

from core.api_v1.errors import ApiError

from cloud.private import files, trash, vaults


def _account_ids(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT id FROM accounts ORDER BY id")]


def clean(data_root: str, conn: sqlite3.Connection, *, days: int, now: Optional[float] = None,
          log: Callable[[str], None] = lambda msg: None) -> dict:
    """每个账号：先清过期的回收区格子，再清过时的临时文件。返回 {"expired", "tmp", "failed"}（条数、出错的账号数）。"""
    when = time.time() if now is None else now
    out = {"expired": 0, "tmp": 0, "failed": 0}
    for account_id in _account_ids(conn):
        try:
            pv = vaults.locate(data_root, account_id)
        except vaults.AccountIdError:
            continue
        failed = False
        for step in ("expired", "tmp"):
            try:
                if step == "expired":
                    out[step] += trash.expire(pv, conn, days=days, now=when)
                else:
                    out[step] += files.sweep_stale_tmp(pv, files.AccountCache(account_id), now=when)
            except ApiError as e:
                if e.code == "private_unavailable":       # 账号目录没建过（没用过私有区）
                    break
                failed = True
                log(f"私有区清理：一个账号跳过（{e.code}）")
            except (OSError, sqlite3.Error) as e:
                failed = True
                log(f"私有区清理：一个账号出错（{type(e).__name__}）")
        out["failed"] += failed
    return out
