"""/api/v1/ 写请求的 Idempotency-Key 存储（决定 8）：同一个键重复提交，只执行一次。

存在内存里，带过期。服务重启后存储清空；客户端重试应在过期时间内完成。

一个键有三种状态：
- 没见过：登记成「执行中」，请求照常执行；
- 执行中：同一个键又来了，回 409（idempotency_in_progress）；
- 已完成：请求内容相同，原样重放上次的响应；请求内容不同，回 422（idempotency_key_reused）。
执行出了 5xx 或暂时性结果（408、409、423、425、429）不记结果，删掉登记，客户端可以用同一个键重试。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

DEFAULT_TTL = 24 * 3600
DEFAULT_MAX_ENTRIES = 10000
MAX_KEY_LEN = 200

PENDING = "pending"
DONE = "done"


@dataclass
class Entry:
    fingerprint: str
    state: str
    expires: float
    status: int = 0
    headers: list = field(default_factory=list)
    body: bytes = b""


class IdempotencyStore:
    """线程安全。clock 只给测试用。"""

    def __init__(self, ttl: float = DEFAULT_TTL, max_entries: int = DEFAULT_MAX_ENTRIES, clock=time.monotonic):
        self.ttl = ttl
        self.max_entries = max_entries
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, Entry] = {}

    def _prune(self, now: float) -> None:
        for k in [k for k, e in self._entries.items() if e.expires <= now]:
            del self._entries[k]
        if len(self._entries) >= self.max_entries:
            # 太多时先丢最早到期的已完成项；执行中的不丢
            done = sorted((e.expires, k) for k, e in self._entries.items() if e.state == DONE)
            for _, k in done[:len(self._entries) - self.max_entries + 1]:
                del self._entries[k]

    def begin(self, key: str, fingerprint: str) -> tuple[str, Entry | None]:
        """返回 ("new", None) / ("pending", 项) / ("done", 项) / ("mismatch", 项)。"new" 时已登记成执行中。"""
        with self._lock:
            now = self._clock()
            self._prune(now)
            e = self._entries.get(key)
            if e is None:
                self._entries[key] = Entry(fingerprint, PENDING, now + self.ttl)
                return "new", None
            if e.fingerprint != fingerprint:
                return "mismatch", e
            return e.state, e

    def finish(self, key: str, fingerprint: str, status: int, headers: list, body: bytes) -> None:
        with self._lock:
            e = self._entries.get(key)
            if e is None or e.fingerprint != fingerprint or e.state != PENDING:
                return
            e.state, e.status, e.headers, e.body = DONE, status, list(headers), bytes(body)
            e.expires = self._clock() + self.ttl

    def abandon(self, key: str, fingerprint: str) -> None:
        """执行没成（5xx、异常、流式响应）：删掉登记，允许重试。"""
        with self._lock:
            e = self._entries.get(key)
            if e is not None and e.fingerprint == fingerprint and e.state == PENDING:
                del self._entries[key]

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


def valid_key(key: str) -> bool:
    return 0 < len(key) <= MAX_KEY_LEN and all(0x21 <= ord(c) <= 0x7E for c in key)
