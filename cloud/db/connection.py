"""打开 Spark Server 的数据库（云端第 1 步方案第 3 节）。

- 库文件：<数据根目录>/db/spark.sqlite3。目录 0700，库文件 0600。
  SQLite 新建 -wal、-shm 文件时沿用库文件的权限（os_unix.c 的 findCreateFileMode），所以它们也是 0600。
- 设置：busy_timeout（先设，后面几条要拿锁）、journal_mode=WAL、foreign_keys=ON、synchronous=NORMAL。
- 连接用自动提交（isolation_level=None），写操作一律经 transaction() 用 BEGIN IMMEDIATE 开事务：
  一开始就拿写锁，等锁时 busy_timeout 生效。不用「先读后升级」的延迟事务，那种在 WAL 下升级失败时
  直接报「库被锁住」，busy_timeout 救不了。
- 一个连接只给一个线程用（check_same_thread 保持默认的真）。多线程的进程每个线程或每个请求开自己的连接；
  跨线程共用会让事务互相串，sqlite3 会直接报错。
- SQLite 要 3.37 以上（表用了 STRICT）。版本不够，connect() 报错说明。

只用标准库。不导入 core、apps、server。
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import time
from typing import Iterator

DB_DIR = "db"
DB_FILE = "spark.sqlite3"
BUSY_TIMEOUT_MS = 10_000
MIN_SQLITE = (3, 37, 0)
DIR_MODE = 0o700
FILE_MODE = 0o600


def db_path(data_root: str) -> str:
    return os.path.join(data_root, DB_DIR, DB_FILE)


def _ensure_file(path: str) -> None:
    """建目录（0700）和空库文件（0600）。已有的也把权限收紧。数据根目录本身必须已经存在。"""
    folder = os.path.dirname(path)
    parent = os.path.dirname(folder)
    if not os.path.isdir(parent):
        raise FileNotFoundError(f"数据根目录不存在：{parent}")
    os.makedirs(folder, mode=DIR_MODE, exist_ok=True)
    os.chmod(folder, DIR_MODE)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), FILE_MODE)
    try:
        os.fchmod(fd, FILE_MODE)
    finally:
        os.close(fd)
    for suffix in ("-wal", "-shm"):
        side = path + suffix
        if os.path.exists(side) and not os.path.islink(side):
            try:
                os.chmod(side, FILE_MODE)
            except FileNotFoundError:      # 别的连接刚关掉，SQLite 删了 -wal/-shm（并发请求时会撞上）
                pass


def connect(path: str) -> sqlite3.Connection:
    """打开（没有就建）库文件并设好参数。不跑迁移；要建表用 cloud.db.open_db。"""
    if sqlite3.sqlite_version_info < MIN_SQLITE:
        raise RuntimeError(f"SQLite 版本 {sqlite3.sqlite_version} 太旧，要 3.37 以上（STRICT 表）")
    _ensure_file(path)
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    try:
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        _wal(conn)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA synchronous = NORMAL")
    except BaseException:
        conn.close()
        raise
    conn.row_factory = sqlite3.Row
    return conn


def _wal(conn: sqlite3.Connection) -> None:
    """切到 WAL。新库第一次切换要独占锁；两个进程同时建库时，切换语句拿不到锁会直接报 busy，
    不走 busy_timeout（实测如此）。所以这里自己重试，总时长不超过 BUSY_TIMEOUT_MS。"""
    deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
    delay = 0.005
    while True:
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            if str(mode).lower() != "wal":
                mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            break
        except sqlite3.OperationalError as e:
            text = str(e).lower()
            if ("locked" not in text and "busy" not in text) or time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.1)
    if str(mode).lower() != "wal":
        raise sqlite3.OperationalError(f"库不能切到 WAL 模式（现在是 {mode}）")


@contextlib.contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """写事务：BEGIN IMMEDIATE … COMMIT；出错 ROLLBACK 后照原样抛出。不支持嵌套。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:     # 包括 COMMIT 本身失败：回滚，连接不留在事务里
            conn.execute("ROLLBACK")
        raise
