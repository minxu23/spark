"""笔记库级同步锁：让数据线同步、GitHub 同步以及未来的 /api/v1/ 同步在读写笔记库时互斥。

按规范化后的笔记库根路径维度加锁：
- 同一笔记库上，同一时刻只允许一个同步流程读写或扫描工作区；
- 网络传输阶段（如 git push、USB/Wi-Fi 拷贝已打包目录、从手机拉发件箱和论文 PDF、按地址下图）应在锁外执行，
  避免长耗时传输卡住其他同步。

只管本进程：每个笔记库一把 threading.Lock，不建锁文件、不用 flock。另起进程的脚本（tools/ 下）、
另一个 Spark 进程、Mac App 和手机直接改笔记库时都管不到。hold 不设超时，也不可重入：拿着锁时别再 hold 同一个库。
"""
from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from typing import Iterator

_GUARD = threading.Lock()
_LOCKS: dict[str, "_VaultSyncLock"] = {}


class _VaultSyncLock:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.owner = ""
        self.acquired_at = 0.0


def vault_key(root: str) -> str:
    """把笔记库根路径规范化为锁键（取绝对路径并解析符号链接）。"""
    path = os.path.realpath(os.path.abspath(root))
    return os.path.normcase(path)


def _entry(root: str) -> _VaultSyncLock:
    key = vault_key(root)
    with _GUARD:
        entry = _LOCKS.get(key)
        if entry is None:
            entry = _VaultSyncLock()
            _LOCKS[key] = entry
        return entry


@contextmanager
def hold(root: str, owner: str = "") -> Iterator[None]:
    """阻塞直到拿到该笔记库的同步锁，退出时释放。"""
    entry = _entry(root)
    entry.lock.acquire()
    entry.owner = owner
    entry.acquired_at = time.time()
    try:
        yield
    finally:
        entry.owner = ""
        entry.acquired_at = 0.0
        entry.lock.release()


@contextmanager
def try_hold(root: str, owner: str = "") -> Iterator[bool]:
    """非阻塞尝试拿锁。yield True 表示拿到锁并在退出时释放，yield False 表示当前被占用。"""
    entry = _entry(root)
    acquired = entry.lock.acquire(blocking=False)
    if not acquired:
        yield False
        return
    entry.owner = owner
    entry.acquired_at = time.time()
    try:
        yield True
    finally:
        entry.owner = ""
        entry.acquired_at = 0.0
        entry.lock.release()


def current_owner(root: str) -> str:
    """返回当前持有该笔记库同步锁的标识；空闲时返回空串。"""
    entry = _entry(root)
    return entry.owner if entry.lock.locked() else ""


def is_locked(root: str) -> bool:
    """查询该笔记库的同步锁当前是否被占用。"""
    return _entry(root).lock.locked()
