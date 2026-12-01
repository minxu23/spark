"""/api/v1/ 写请求的 Idempotency-Key 存储（决定 8）：同一个键重复提交，只执行一次。

一个键有三种状态：
- 没见过：登记成「执行中」，请求照常执行；
- 执行中：同一个键又来了，回 409（idempotency_in_progress）；
- 已完成：请求内容相同，原样重放上次的响应；请求内容不同，回 422（idempotency_key_reused）。
执行出了 5xx 或暂时性结果（408、409、423、425、429）不记结果，删掉登记，客户端可以用同一个键重试。

两种存法：
- 不给 path：全在内存里（测试、工具脚本用）。服务重启后清空。
- 给 path（create_app 默认给 $SPARK_HOME/api-idempotency.sqlite3，E2）：已完成的结果落盘，服务重启后照样重放。
  手机离线排队、回家补发时可能正赶上电脑重启过，不落盘的话重放一次冲突会再存一份冲突副本。
  - 「执行中」只在内存里：进程没了，这次执行也就没了，重启后同一个键当成新的照常执行（不会卡在 409）。
  - 标准库 sqlite3，WAL。一行一个 (scope, key)：scope 是入口（local / device），两个入口的键互不相干。
  - 保留期 ttl（默认 30 天，按墙上时钟算），每个 scope 最多 max_entries 条，超了先删最早到期的。
  - 库文件坏了或 user_version 不认识：连同 -wal、-shm 改名挪开（<文件>.corrupt-<时间> / .unknown-<时间>，不删），
    新建一个空库。打不开（没权限、被锁）只记日志，这个进程里退回只存内存。
  - 写不进去（磁盘满等）只记日志，这一条结果留在内存里，重启后丢；请求本身照常返回。
  - 第一次有写请求时才打开库（没写过的测试、只读的用法不建文件）。
线程安全。clock 只给测试用。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

log = logging.getLogger(__name__)

DEFAULT_TTL = 30 * 86400   # 30 天：手机出门离线排队、回家补发时，旧键还认得
DEFAULT_MAX_ENTRIES = 10000
MAX_KEY_LEN = 200
FILENAME = "api-idempotency.sqlite3"
SCHEMA_VERSION = 1
BUSY_TIMEOUT_MS = 2000

PENDING = "pending"
DONE = "done"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS idem (
    scope TEXT NOT NULL,
    key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    status INTEGER NOT NULL,
    headers TEXT NOT NULL,
    body BLOB NOT NULL,
    expires REAL NOT NULL,
    PRIMARY KEY (scope, key)
)"""

# 同一个库文件挪开、新建时互斥（同一进程里两个入口各有一个存储，指着同一个文件）
_OPEN_LOCK = threading.Lock()


def default_path() -> str:
    from core import paths
    return os.path.join(paths.spark_home(), FILENAME)


@dataclass
class Entry:
    fingerprint: str
    state: str
    expires: float
    status: int = 0
    headers: list = field(default_factory=list)
    body: bytes = b""


class _Unusable(Exception):
    def __init__(self, tag: str, why: str) -> None:
        super().__init__(why)
        self.tag = tag
        self.why = why


class IdempotencyStore:
    """path 为 None 时只存内存；给了就把已完成的结果存进那个 SQLite 文件（见模块说明）。"""

    def __init__(self, ttl: float = DEFAULT_TTL, max_entries: int = DEFAULT_MAX_ENTRIES, clock=None, *,
                 path: Optional[str] = None, scope: str = "default"):
        self.ttl = ttl
        self.max_entries = max_entries
        self.path = path
        self.scope = scope
        # 内存存法用单调时钟（跟原来一样）；落盘的要跨进程比，用墙上时钟
        self._clock = clock or (time.time if path else time.monotonic)
        self._lock = threading.Lock()
        self._pending: dict[str, Entry] = {}
        self._done: dict[str, Entry] = {}      # 内存存法的全部结果；落盘存法里只放写不进库的那几条
        self._conn: Optional[sqlite3.Connection] = None
        self._opened = path is None            # 内存存法不用打开
        self._errors = 0

    # ------------------------------------------------------------ 库文件

    def _db(self) -> Optional[sqlite3.Connection]:
        """拿连接；第一次调时打开。打不开返回 None（这个进程里只存内存）。调用方拿着 self._lock。"""
        if not self._opened:
            self._opened = True
            try:
                with _OPEN_LOCK:
                    os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
                    try:
                        self._conn = self._connect()
                    except _Unusable as bad:
                        self._move_aside(bad.tag, bad.why)
                        self._conn = self._connect()
            except (OSError, sqlite3.Error, _Unusable) as e:
                log.warning("幂等记录库 %s 打不开（%s: %s）：这次幂等记录只放在内存里，重启后清空",
                            self.path, type(e).__name__, e)
                self._conn = None
        return self._conn

    def _connect(self) -> sqlite3.Connection:
        try:
            with open(self.path, "rb") as f:
                head = f.read(16)
        except FileNotFoundError:
            head = b""
        if head and head != b"SQLite format 3\x00":
            raise _Unusable("corrupt", "文件头不是 SQLite")
        conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000, check_same_thread=False,
                               isolation_level=None)
        try:
            try:
                conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                check = conn.execute("PRAGMA quick_check").fetchone()[0]
            except sqlite3.OperationalError:
                raise   # 被锁住、没权限：不是库坏了，不挪文件
            except sqlite3.DatabaseError as e:
                raise _Unusable("corrupt", f"{type(e).__name__}: {e}") from e
            if check != "ok":
                raise _Unusable("corrupt", f"quick_check: {check}")
            if version not in (0, SCHEMA_VERSION):
                raise _Unusable("unknown", f"user_version={version}，代码只认 {SCHEMA_VERSION}")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute(_SCHEMA)
            conn.execute("CREATE INDEX IF NOT EXISTS idem_expires ON idem (scope, expires)")
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            return conn
        except BaseException:
            conn.close()
            raise

    def _move_aside(self, tag: str, why: str) -> None:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = f"{self.path}.{tag}-{stamp}"
        n = 1
        while os.path.lexists(target):
            n += 1
            target = f"{self.path}.{tag}-{stamp}-{n}"
        for suffix in ("", "-wal", "-shm"):
            if os.path.lexists(self.path + suffix):
                os.replace(self.path + suffix, target + suffix)
        log.warning("幂等记录库 %s 用不了（%s）：已挪到 %s，新建一个空库", self.path, why, target)

    def _log_error(self, what: str, e: BaseException) -> None:
        self._errors += 1
        if self._errors <= 5 or self._errors % 100 == 0:
            log.warning("幂等记录库 %s %s失败（第 %d 次，%s: %s）：这一条只放在内存里",
                        self.path, what, self._errors, type(e).__name__, e)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None

    # ------------------------------------------------------------ 内存里的结果

    def _prune_memory(self, now: float) -> None:
        for k in [k for k, e in self._done.items() if e.expires <= now]:
            del self._done[k]
        for k in [k for k, e in self._pending.items() if e.expires <= now]:
            del self._pending[k]
        if len(self._done) + len(self._pending) >= self.max_entries:
            # 太多时先丢最早到期的已完成项；执行中的不丢
            done = sorted((e.expires, k) for k, e in self._done.items())
            for _, k in done[:len(self._done) + len(self._pending) - self.max_entries + 1]:
                del self._done[k]

    def _lookup_db(self, key: str, now: float) -> Optional[Entry]:
        conn = self._db()
        if conn is None:
            return None
        try:
            row = conn.execute("SELECT fingerprint, status, headers, body, expires FROM idem "
                               "WHERE scope = ? AND key = ? AND expires > ?", (self.scope, key, now)).fetchone()
        except sqlite3.Error as e:
            self._log_error("读", e)
            return None
        if row is None:
            return None
        try:
            headers = [tuple(h) for h in json.loads(row[2])]
        except (ValueError, TypeError):
            headers = []
        return Entry(row[0], DONE, row[4], int(row[1]), headers, bytes(row[3]))

    # ------------------------------------------------------------ 对外

    def begin(self, key: str, fingerprint: str) -> tuple[str, Entry | None]:
        """返回 ("new", None) / ("pending", 项) / ("done", 项) / ("mismatch", 项)。"new" 时已登记成执行中。"""
        with self._lock:
            now = self._clock()
            self._prune_memory(now)
            e = self._pending.get(key) or self._done.get(key)
            if e is None and self.path is not None:
                e = self._lookup_db(key, now)
            if e is None:
                self._pending[key] = Entry(fingerprint, PENDING, now + self.ttl)
                return "new", None
            if e.fingerprint != fingerprint:
                return "mismatch", e
            return e.state, e

    def finish(self, key: str, fingerprint: str, status: int, headers: list, body: bytes) -> None:
        with self._lock:
            e = self._pending.get(key)
            if e is None or e.fingerprint != fingerprint:
                return
            del self._pending[key]
            now = self._clock()
            done = Entry(fingerprint, DONE, now + self.ttl, status, list(headers), bytes(body))
            if self.path is not None and self._store_db(key, done, now):
                return
            self._done[key] = done

    def _store_db(self, key: str, e: Entry, now: float) -> bool:
        conn = self._db()
        if conn is None:
            return False
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("INSERT OR REPLACE INTO idem (scope, key, fingerprint, status, headers, body, expires) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?)",
                             (self.scope, key, e.fingerprint, e.status, json.dumps(e.headers), e.body, e.expires))
                conn.execute("DELETE FROM idem WHERE scope = ? AND expires <= ?", (self.scope, now))
                n = conn.execute("SELECT COUNT(*) FROM idem WHERE scope = ?", (self.scope,)).fetchone()[0]
                if n > self.max_entries:
                    conn.execute("DELETE FROM idem WHERE rowid IN (SELECT rowid FROM idem WHERE scope = ? "
                                 "ORDER BY expires LIMIT ?)", (self.scope, n - self.max_entries))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        except sqlite3.Error as err:
            self._log_error("写", err)
            return False
        return True

    def abandon(self, key: str, fingerprint: str) -> None:
        """执行没成（5xx、异常、流式响应）：删掉登记，允许重试。"""
        with self._lock:
            e = self._pending.get(key)
            if e is not None and e.fingerprint == fingerprint:
                del self._pending[key]

    def __len__(self) -> int:
        with self._lock:
            n = len(self._pending) + len(self._done)
            if self.path is not None and self._conn is not None:
                try:
                    n += self._conn.execute("SELECT COUNT(*) FROM idem WHERE scope = ? AND expires > ?",
                                            (self.scope, self._clock())).fetchone()[0]
                except sqlite3.Error:
                    pass
            return n


def valid_key(key: str) -> bool:
    return 0 < len(key) <= MAX_KEY_LEN and all(0x21 <= ord(c) <= 0x7E for c in key)
