"""私有库的位置、骨架、建库、库锁（云端第 2 步方案 2.4 节、5.2 节第 2 条）。

    <数据根目录>/users/                 0700（admin init 建；这里不建它）
    └── <账号 id，32 位小写十六进制>/   0700
        ├── vault/                      私有库根目录。files.py 里的相对路径都相对这一层
        │   └── Spark/                  0700
        │       ├── 会议/ 播客/ 信息/ 剪藏/ 论文/ 笔记/ 报告/   0700
        │       └── 报告/.layout        0600  报告新布局的标记
        ├── state/locks/vault.lock      0600  这个账号的库锁（flock）
        ├── trash/                      0700  删掉的文件移到这里（files.delete）
        └── tmp/                        0700  写文件时的临时文件

规矩：
- locate() 是唯一拼 users/<id>/ 的地方。它先核对 id 是 32 位小写十六进制，不是就抛 AccountIdError。
- 打开 users/ 以下的每一级目录都相对上一级的目录描述符（dir_fd），带 O_NOFOLLOW：哪一级被换成符号链接，
  打开就失败，不会走到别处。数据根目录本身由管理员配置，可以经过符号链接。
- ensure() 只建缺的目录和缺的标记，已有的一律不动（不改权限、不覆盖）。它不删任何东西。
- 骨架的顶层目录有七个，跟公共库的四个各有各的定义（方案 8.1 第 11 条），不共用常量。

这个模块不读 SPARK_HOME、设置、个人版的笔记库。
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import time
from dataclasses import dataclass

from core import layout, output_layout

USERS_DIR = "users"
VAULT_DIR = "vault"
STATE_DIR = "state"
LOCKS_DIR = "locks"
TRASH_DIR = "trash"
TMP_DIR = "tmp"
LOCK_FILE = "vault.lock"
DIR_MODE = 0o700
FILE_MODE = 0o600
LOCK_TIMEOUT = 10.0          # 秒。拿不到库锁就放弃，不让请求无限等
LOCK_POLL = 0.02

# 私有库的七个顶层目录（总方案 3.5 节）：会议、播客、信息、剪藏、论文、笔记、报告
# 保险箱（layout.VAULT_DIRNAME，docs/方案-保险箱.md）这一期只在个人版，云端私有库不建、不收
PRIVATE_TOP_DIRS = (*layout.CONTAINERS, layout.TRACK_DIRNAME,
                    *(d for d in layout.OTHER_TOP_DIRS if d != layout.VAULT_DIRNAME))

_ACCOUNT_ID = re.compile(r"[0-9a-f]{32}")
OPEN_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


class AccountIdError(ValueError):
    """账号 id 不是 32 位小写十六进制。"""


class Unavailable(OSError):
    """私有库（或它的某一级目录）不在，或者某一级不是真目录（例如符号链接）。"""


class LockTimeout(TimeoutError):
    """在时限内拿不到这个账号的库锁。"""


def check_account_id(account_id) -> str:
    if not isinstance(account_id, str) or not _ACCOUNT_ID.fullmatch(account_id):
        raise AccountIdError("账号 id 要是 32 位小写十六进制")
    return account_id


@dataclass(frozen=True)
class PrivateVault:
    data_root: str
    account_id: str
    root: str          # <数据根目录>/users/<id>
    vault_root: str    # <数据根目录>/users/<id>/vault
    spark_dir: str     # .../vault/Spark
    state_dir: str
    locks_dir: str
    lock_path: str
    trash_dir: str
    tmp_dir: str

    # 下面几个是相对数据根目录的分段，给按 dir_fd 一级一级打开用
    @property
    def account_parts(self) -> tuple[str, ...]:
        return (USERS_DIR, self.account_id)

    @property
    def vault_parts(self) -> tuple[str, ...]:
        return (*self.account_parts, VAULT_DIR)

    @property
    def locks_parts(self) -> tuple[str, ...]:
        return (*self.account_parts, STATE_DIR, LOCKS_DIR)

    @property
    def trash_parts(self) -> tuple[str, ...]:
        return (*self.account_parts, TRASH_DIR)

    @property
    def tmp_parts(self) -> tuple[str, ...]:
        return (*self.account_parts, TMP_DIR)


def locate(data_root: str, account_id: str) -> PrivateVault:
    """这个账号的私有库在哪。只算路径，不碰磁盘。"""
    check_account_id(account_id)
    if not isinstance(data_root, str) or not data_root:
        raise ValueError("数据根目录不能为空")
    data_root = os.path.abspath(data_root)
    root = os.path.join(data_root, USERS_DIR, account_id)
    vault = os.path.join(root, VAULT_DIR)
    state = os.path.join(root, STATE_DIR)
    locks = os.path.join(state, LOCKS_DIR)
    return PrivateVault(
        data_root=data_root, account_id=account_id, root=root, vault_root=vault,
        spark_dir=os.path.join(vault, layout.SPARK_DIRNAME), state_dir=state, locks_dir=locks,
        lock_path=os.path.join(locks, LOCK_FILE), trash_dir=os.path.join(root, TRASH_DIR),
        tmp_dir=os.path.join(root, TMP_DIR),
    )


def skeleton(pv: PrivateVault) -> list[tuple[str, int]]:
    """私有库骨架的目录和权限 [(绝对路径, 权限)]，上级排在下级前面。标记另见 marker_text()。"""
    dirs = [(pv.root, DIR_MODE), (pv.state_dir, DIR_MODE), (pv.locks_dir, DIR_MODE),
            (pv.trash_dir, DIR_MODE), (pv.tmp_dir, DIR_MODE), (pv.vault_root, DIR_MODE), (pv.spark_dir, DIR_MODE)]
    return dirs + [(os.path.join(pv.spark_dir, name), DIR_MODE) for name in PRIVATE_TOP_DIRS]


def marker_text() -> str:
    """报告新布局标记 Spark/报告/.layout 的内容。"""
    return json.dumps(output_layout.marker_content(), ensure_ascii=False)


# ---------------------------------------------------------------- 按 dir_fd 打开目录

def open_dir(name: str, dir_fd: int) -> int:
    """相对 dir_fd 打开一级目录，不跟随符号链接。不在、不是目录、是符号链接都抛 Unavailable。"""
    try:
        return os.open(name, OPEN_DIR_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        raise Unavailable(errno.ENOENT, "目录不在") from None
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
            raise Unavailable(errno.ENOTDIR, "不是真目录") from None
        raise


def mkdir_open(name: str, dir_fd: int, mode: int = DIR_MODE) -> tuple[int, bool]:
    """相对 dir_fd 建一级目录（已有就不动）并打开它。返回 (描述符, 是不是新建的)。新建的权限定成 mode。"""
    made = False
    try:
        os.mkdir(name, mode, dir_fd=dir_fd)
        made = True
    except FileExistsError:
        pass
    fd = open_dir(name, dir_fd)
    if made:
        try:
            os.fchmod(fd, mode)
        except OSError:
            os.close(fd)
            raise
    return fd, made


def open_data_root(data_root: str) -> int:
    try:
        return os.open(data_root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        raise Unavailable(errno.ENOENT, "数据根目录打不开") from None


def open_parts(data_root: str, parts) -> int:
    """从数据根目录开始一级一级打开 parts，每一级都不跟随符号链接。返回最后一级的描述符（调用方关）。"""
    fd = open_data_root(data_root)
    try:
        for name in parts:
            nxt = open_dir(name, fd)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_creating(data_root: str, parts, made: list[str], made_prefix: str) -> int:
    """打开 parts 的第一级（必须已在，即 users/），往下缺的目录按 DIR_MODE 建。made 记下新建的（相对数据根目录）。"""
    fd = open_parts(data_root, parts[:1])
    rel = parts[0]
    try:
        for name in parts[1:]:
            rel = f"{rel}/{name}"
            nxt, new = mkdir_open(name, fd)
            os.close(fd)
            fd = nxt
            if new:
                made.append(rel)
    except BaseException:
        os.close(fd)
        raise
    return fd


# ---------------------------------------------------------------- 库锁

@contextlib.contextmanager
def vault_lock(pv: PrivateVault, timeout: float = LOCK_TIMEOUT, *, create: bool = False,
               _made: list[str] | None = None):
    """这个账号的库锁：users/<id>/state/locks/vault.lock 上的 flock（跨进程，也跨同一进程里的线程）。
    create 为真（只有 ensure 这样用）：账号目录、state/、state/locks/ 缺了就建；users/ 必须已在。
    create 为假：这几级必须已在，不在抛 Unavailable（不给没建过库的账号建目录）。锁文件缺了就建。
    超时抛 LockTimeout。所有改 vault/、trash/ 的代码都必须在这把锁里。"""
    made = [] if _made is None else _made
    if create:
        locks_fd = _open_creating(pv.data_root, pv.locks_parts, made, USERS_DIR)
    else:
        locks_fd = open_parts(pv.data_root, pv.locks_parts)
    try:
        try:
            fd = os.open(LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_EXCL | _NOFOLLOW, FILE_MODE, dir_fd=locks_fd)
            os.fchmod(fd, FILE_MODE)
            made.append("/".join((*pv.locks_parts, LOCK_FILE)))
        except FileExistsError:
            fd = os.open(LOCK_FILE, os.O_RDWR | _NOFOLLOW, dir_fd=locks_fd)
    finally:
        os.close(locks_fd)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockTimeout("拿不到私有库的锁") from None
                time.sleep(LOCK_POLL)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


# ---------------------------------------------------------------- 建库

def ensure(pv: PrivateVault, timeout: float = LOCK_TIMEOUT) -> list[str]:
    """建这个账号的私有库（在库锁里），返回新建了哪些（相对数据根目录，用 / 分隔）。
    <数据根目录>/users/ 要已经在（admin init 建的），不在抛 Unavailable。已有的目录、文件、标记一律不动。"""
    made: list[str] = []
    with vault_lock(pv, timeout, create=True, _made=made):
        acc_fd = open_parts(pv.data_root, pv.account_parts)
        try:
            base = "/".join(pv.account_parts)
            for name in (TRASH_DIR, TMP_DIR):
                fd, new = mkdir_open(name, acc_fd)
                os.close(fd)
                if new:
                    made.append(f"{base}/{name}")
            vault_fd, new = mkdir_open(VAULT_DIR, acc_fd)
            try:
                if new:
                    made.append(f"{base}/{VAULT_DIR}")
                spark_fd, new = mkdir_open(layout.SPARK_DIRNAME, vault_fd)
                try:
                    spark_rel = f"{base}/{VAULT_DIR}/{layout.SPARK_DIRNAME}"
                    if new:
                        made.append(spark_rel)
                    for name in PRIVATE_TOP_DIRS:
                        fd, new = mkdir_open(name, spark_fd)
                        try:
                            if new:
                                made.append(f"{spark_rel}/{name}")
                            if name == output_layout.REPORTS_DIR:
                                if _write_marker(fd):
                                    made.append(f"{spark_rel}/{name}/{output_layout.LAYOUT_MARKER}")
                        finally:
                            os.close(fd)
                finally:
                    os.close(spark_fd)
            finally:
                os.close(vault_fd)
        finally:
            os.close(acc_fd)
    return made


def _write_marker(reports_fd: int) -> bool:
    """独占地建报告新布局的标记。已有（哪怕是别的东西）就不动，返回 False。"""
    try:
        fd = os.open(output_layout.LAYOUT_MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW,
                     FILE_MODE, dir_fd=reports_fd)
    except FileExistsError:
        return False
    try:
        os.fchmod(fd, FILE_MODE)
        data = marker_text().encode("utf-8")
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    return True
