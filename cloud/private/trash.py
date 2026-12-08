"""私有区的回收区：列出、恢复、彻底删除、过期清理（v0.4 第 3 批，docs/云端规格/v0.4-私有区上传和回收区.md 第 2 节）。

回收区的格子由 files.delete 建：users/<id>/trash/<YYYY-MM-DD>/<HHMMSS>-<16 位十六进制>/，里面是原文件和 .origin
（JSON：原路径、sha、大小、删除时刻）。这里不改这个格式，以前删的也能列、能恢复。

id：<YYYYMMDD>-<HHMMSS>-<16 位十六进制>，例 20261206-101530-0123456789abcdef。
- 只收完全符合 TRASH_ID 的（re.ASCII + fullmatch：不认全角、阿拉伯数字，不认结尾的换行），再拼成
  trash/<YYYY-MM-DD>/<HHMMSS>-<十六进制>。不收别的写法，走不出本人的回收区。
- 只在本人的回收区里找（库只来自 vaults.locate(数据根目录, 令牌里的账号 id)），别人的 id 对你就是不存在：404。
- 删除时刻取自 id（格子的位置），不取 .origin：.origin 坏了的格子照样能列、能过期。

不跟随符号链接：每一级都按 dir_fd 加 O_NOFOLLOW 打开（vaults.open_dir）；.origin 用 O_NOFOLLOW 读；
格子里的文件按 lstat 认普通文件；整格去掉用 shutil.rmtree(dir_fd=…)（按描述符删，不跟随符号链接）。
日期目录、格子目录的名字不合格式的一律不列、不动。

恢复（restore）：在本人的库锁里。
- .origin 里的原路径要重新过 files.check_write_path（v0.2 留下的、坏了的 .origin 不信），
  格子里的文件名要跟原路径最后一段一样，才算 restorable；不是的回 409 not_restorable。
- 原位置已有东西 409 exists；只差大小写或 NFC/NFD 409 name_conflict；路径上有一段不是文件夹 409 path_conflict。
- 缺的父文件夹按写入的规则新建（含 12 层上限）；新建了文件夹时按条目数上限查，超了 413 too_many_entries。
- 放回用硬链接（link）：目标已在时失败，不会盖掉任何东西；放好后去掉格子里的名字、.origin、格子目录，
  日期目录空了一并去掉。文件的字节不动，sha 跟删除前一样。总容量不挡恢复。

彻底删除（purge）和过期清理（expire）：只删 users/<id>/trash/ 里合格式的格子，日期目录空了一并去掉。
每去掉一个格子写一行审计：detail 只有原路径和大小（JSON），不记内容。总容量不挡。
先提交审计、后删格子：删失败时审计多一行、格子留在回收区，不会文件没了却没有审计。
过期清理每 EXPIRE_BATCH 个格子拿一次库锁，不一直占着这个账号的锁。
- 本人：actor、target 都是账号 id，action 是 private.trash_purged。
- worker：actor 是 worker，target 是账号 id，action 是 private.trash_expired。进回收区满 retention_days 天的才清。

用量缓存：恢复、删除以后让本账号的用量缓存失效，下次现算。
"""

from __future__ import annotations

import calendar
import errno
import json
import os
import re
import shutil
import sqlite3
import stat
import time
from dataclasses import dataclass
from typing import Optional

from core.api_v1 import sandbox
from core.api_v1.errors import ApiError

from cloud.accounts.common import audit
from cloud.db.connection import transaction
from cloud.private import files, vaults

TRASH_ID = re.compile(r"(\d{8})-(\d{6})-([0-9a-f]{16})", re.ASCII)      # 只用 fullmatch
_DAY_DIR = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
_SLOT_DIR = re.compile(r"\d{6}-[0-9a-f]{16}", re.ASCII)
MAX_LIST = 5000
EXPIRE_BATCH = 100                # 自动清理每拿一次库锁最多清几个格子
ORIGIN_MAX_BYTES = 64 * 1024
DAY_SECONDS = 86400
WORKER_ACTOR = "worker"
ACTION_PURGED = "private.trash_purged"
ACTION_EXPIRED = "private.trash_expired"


def _not_found() -> ApiError:
    return ApiError(404, "not_found", "回收区里没有这一项")


def _conflict(code: str, message: str) -> ApiError:
    return ApiError(409, code, message)


# ---------------------------------------------------------------- id 和格子

def parse_id(trash_id) -> tuple[str, str]:
    """id → (日期目录名, 格子目录名)。不合格式抛 404。"""
    m = TRASH_ID.fullmatch(trash_id) if isinstance(trash_id, str) else None
    if not m:
        raise _not_found()
    d, t, h = m.groups()
    return f"{d[:4]}-{d[4:6]}-{d[6:]}", f"{t}-{h}"


def _slot_id(day: str, slot: str) -> str:
    return f"{day.replace('-', '')}-{slot}"


def _slot_time(day: str, slot: str) -> Optional[int]:
    """格子的删除时刻（Unix 秒，UTC）。日期、时刻不合法返回 None。"""
    try:
        return calendar.timegm(time.strptime(f"{day} {slot[:6]}", "%Y-%m-%d %H%M%S"))
    except ValueError:
        return None


@dataclass(frozen=True)
class Slot:
    id: str
    day: str
    slot: str
    deleted_at: int
    name: Optional[str]        # 格子里的文件名（没有时取原路径最后一段）
    size: int
    path: Optional[str]        # 原路径；.origin 坏了、缺了是 None
    restorable: bool

    def item(self, days: int) -> dict:
        return {"id": self.id, "path": self.path, "name": self.name, "size": self.size,
                "deleted_at": self.deleted_at, "expires_at": self.deleted_at + days * DAY_SECONDS,
                "restorable": self.restorable}

    def detail(self) -> str:
        """审计的 detail：只有原路径和大小。"""
        return json.dumps({"path": self.path, "size": self.size}, ensure_ascii=False)


def _read_origin(slot_fd: int) -> Optional[dict]:
    """读格子里的 .origin（不跟随符号链接，只认普通文件，最多 ORIGIN_MAX_BYTES）。读不出、不是 JSON 对象返回 None。"""
    try:
        fd = os.open(files.ORIGIN_FILE, os.O_RDONLY | os.O_NONBLOCK | files._NOFOLLOW, dir_fd=slot_fd)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > ORIGIN_MAX_BYTES:
            return None
        raw = os.read(fd, ORIGIN_MAX_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _origin_path(origin: Optional[dict]) -> Optional[str]:
    """.origin 里的原路径，要能过写入的路径规则；过不了返回 None。"""
    path = origin.get("path") if origin else None
    if not isinstance(path, str):
        return None
    try:
        files.check_write_path(path)
    except ApiError:
        return None
    return path


def _inspect(slot_fd: int, day: str, slot: str, deleted_at: int) -> Slot:
    """看一个格子：原路径、文件名、大小、能不能恢复。"""
    path = _origin_path(_read_origin(slot_fd))
    want = path.rsplit("/", 1)[-1] if path else None
    name, size = None, 0
    try:
        entries = [n for n in os.listdir(slot_fd) if not n.startswith(".")]
    except OSError:
        entries = []
    if len(entries) == 1:
        try:
            st = os.stat(entries[0], dir_fd=slot_fd, follow_symlinks=False)
            if stat.S_ISREG(st.st_mode):
                name, size = entries[0], st.st_size
        except OSError:
            pass
    restorable = path is not None and name is not None and name == want
    return Slot(id=_slot_id(day, slot), day=day, slot=slot, deleted_at=deleted_at, name=name or want,
                size=size, path=path, restorable=restorable)


def _trash_fd(pv: vaults.PrivateVault) -> int:
    try:
        return vaults.open_parts(pv.data_root, pv.trash_parts)
    except vaults.Unavailable:
        raise files._unavailable() from None


def _walk_slots(trash_fd: int):
    """按名字顺序走一遍合格式的格子：交出 (日期目录名, 格子目录名, 删除时刻, 格子的描述符)。描述符由这里关。"""
    try:
        days = sorted(os.listdir(trash_fd))
    except OSError:
        return
    for day in days:
        if not _DAY_DIR.fullmatch(day):
            continue
        try:
            day_fd = vaults.open_dir(day, trash_fd)
        except (vaults.Unavailable, OSError):
            continue
        try:
            slots = sorted(os.listdir(day_fd))
            for slot in slots:
                if not _SLOT_DIR.fullmatch(slot):
                    continue
                when = _slot_time(day, slot)
                if when is None:
                    continue
                try:
                    slot_fd = vaults.open_dir(slot, day_fd)
                except (vaults.Unavailable, OSError):
                    continue
                try:
                    yield day, slot, when, slot_fd
                finally:
                    os.close(slot_fd)
        finally:
            os.close(day_fd)


def _open_slot(trash_fd: int, day: str, slot: str) -> tuple[int, int]:
    """打开 (日期目录, 格子目录) 的描述符（调用方关）。不在、不是真目录：404。"""
    try:
        day_fd = vaults.open_dir(day, trash_fd)
    except vaults.Unavailable:
        raise _not_found() from None
    try:
        slot_fd = vaults.open_dir(slot, day_fd)
    except vaults.Unavailable:
        os.close(day_fd)
        raise _not_found() from None
    return day_fd, slot_fd


def _remove_slot(trash_fd: int, day_fd: int, day: str, slot: str) -> None:
    """去掉整个格子（按描述符删，不跟随符号链接），日期目录空了一并去掉。只在 trash/ 里。
    日期目录去不掉不算失败：格子已经删了（或文件已经恢复），不该因此回错。"""
    shutil.rmtree(slot, dir_fd=day_fd)
    files._fsync_dir(day_fd)
    try:
        _rmdir_if_empty(trash_fd, day)
    except OSError:
        pass


def _rmdir_if_empty(parent_fd: int, name: str) -> None:
    try:
        os.rmdir(name, dir_fd=parent_fd)
    except OSError as e:
        if e.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
            raise
        return
    files._fsync_dir(parent_fd)


def _forget_usage(cache: Optional[files.AccountCache]) -> None:
    if cache is not None:
        with cache.lock:
            cache.usage = None


# ---------------------------------------------------------------- 列出

def list_items(pv: vaults.PrivateVault, days: int) -> dict:
    """GET /private/trash：{"items", "count", "retention_days"}，超过 MAX_LIST 条时加 "truncated": true。
    按删除时刻从新到旧，同一秒按 id。count 是回收区里格子的总数。只读，不拿库锁。"""
    trash_fd = _trash_fd(pv)
    found = []
    try:
        for day, slot, when, slot_fd in _walk_slots(trash_fd):
            found.append(_inspect(slot_fd, day, slot, when))
    finally:
        os.close(trash_fd)
    found.sort(key=lambda s: (-s.deleted_at, s.id))
    out = {"items": [s.item(days) for s in found[:MAX_LIST]], "count": len(found), "retention_days": days}
    if len(found) > MAX_LIST:
        out["truncated"] = True
    return out


# ---------------------------------------------------------------- 恢复

def restore(pv: vaults.PrivateVault, cache: files.AccountCache, trash_id, *, limits: files.Limits = files.Limits(),
            lock_timeout: float = vaults.LOCK_TIMEOUT) -> dict:
    """把一个格子里的文件放回原路径。返回 {"path", "sha", "size", "mtime_ms"}。不覆盖任何东西。"""
    files._check_cache(pv, cache)
    day, slot = parse_id(trash_id)
    with files._locked(pv, lock_timeout):
        trash_fd = _trash_fd(pv)
        try:
            day_fd, slot_fd = _open_slot(trash_fd, day, slot)
            try:
                try:
                    info = _inspect(slot_fd, day, slot, 0)
                    if not info.restorable:
                        raise _conflict("not_restorable", "找不到原位置，只能彻底删除")
                    rel = info.path
                    placed = _put_back(pv, cache, slot_fd, info, rel, limits)
                finally:
                    os.close(slot_fd)
                _remove_slot(trash_fd, day_fd, day, slot)     # 文件已经放回；剩下的 .origin 和格子目录去掉
            finally:
                os.close(day_fd)
        finally:
            os.close(trash_fd)
    with cache.lock:
        cache.sha.pop(rel, None)
        cache.usage = None
    return placed


def _put_back(pv: vaults.PrivateVault, cache: files.AccountCache, slot_fd: int, info: Slot, rel: str,
              limits: files.Limits) -> dict:
    parts = files.check_write_path(rel)
    vfd = files._vault_fd(pv)
    try:
        try:
            sandbox.resolve(pv.vault_root, rel)
        except ApiError:
            raise _conflict("path_conflict", "路径上有不是文件夹的东西") from None
        try:
            pfd, missing = files._walk(vfd, parts[:-1], check_names=True)
        except vaults.Unavailable:
            raise _conflict("path_conflict", "路径上有不是文件夹的东西") from None
        try:
            name = parts[-1]
            if not missing and files._check_sibling(pfd, name):
                raise _conflict("exists", "原位置已经有同名文件，没有覆盖")
            if missing:
                # 去掉 .origin 和格子目录少 2 个条目；新建的文件夹各多 1 个
                used = files.usage(pv, cache, fresh=True)
                if used.entries - 2 + len(missing) > limits.max_entries:
                    raise ApiError(413, "too_many_entries",
                                   f"私有区最多 {limits.max_entries} 个文件和文件夹（含回收区）")
            for d in missing:
                try:
                    nxt, _ = vaults.mkdir_open(d, pfd)
                except vaults.Unavailable:
                    raise _conflict("path_conflict", "路径上有不是文件夹的东西") from None
                os.close(pfd)
                pfd = nxt
            # 硬链接放回：目标已在时失败（EEXIST），原子，不会盖掉锁外冒出来的同名文件
            try:
                os.link(info.name, name, src_dir_fd=slot_fd, dst_dir_fd=pfd, follow_symlinks=False)
            except FileExistsError:
                raise _conflict("exists", "原位置已经有同名文件，没有覆盖") from None
            os.unlink(info.name, dir_fd=slot_fd)
            files._fsync_dir(pfd)
            files._fsync_dir(slot_fd)
            cur = files._current(pfd, name)
        finally:
            os.close(pfd)
    finally:
        os.close(vfd)
    return {"path": rel, "sha": cur.sha, "size": cur.size, "mtime_ms": cur.ident[3] // 1_000_000}


# ---------------------------------------------------------------- 彻底删除、过期清理

def purge(pv: vaults.PrivateVault, cache: Optional[files.AccountCache], trash_id, conn: sqlite3.Connection, *,
          lock_timeout: float = vaults.LOCK_TIMEOUT) -> dict:
    """本人彻底删除一个格子（文件和 .origin）。返回 {"id", "purged": true}。写审计 private.trash_purged。"""
    if cache is not None:
        files._check_cache(pv, cache)
    day, slot = parse_id(trash_id)
    with files._locked(pv, lock_timeout):
        trash_fd = _trash_fd(pv)
        try:
            day_fd, slot_fd = _open_slot(trash_fd, day, slot)
            try:
                try:
                    info = _inspect(slot_fd, day, slot, 0)
                finally:
                    os.close(slot_fd)
                _audit_then_remove(conn, trash_fd, day_fd, info,
                                   actor=pv.account_id, action=ACTION_PURGED, target=pv.account_id)
            finally:
                os.close(day_fd)
        finally:
            os.close(trash_fd)
    _forget_usage(cache)
    return {"id": info.id, "purged": True}


def expire(pv: vaults.PrivateVault, conn: sqlite3.Connection, *, days: int, now: Optional[float] = None,
           lock_timeout: float = vaults.LOCK_TIMEOUT) -> int:
    """worker 用：清掉进回收区满 days 天（删除时刻 + days 天 <= now）的格子，每个写一行审计 private.trash_expired。
    返回清了几个。账号目录没建过时抛 files 的 503（调用方跳过这个账号）。
    先不拿锁找出过期的格子（删除时刻取自目录名，跟 list_items 一样只读），再每 EXPIRE_BATCH 个拿一次库锁清：
    一次清几千个要好几十秒，一直拿着锁，这个账号的写、删、上传、恢复都会 503。
    锁里重新打开、重新看格子：两次拿锁之间被本人恢复或彻底删除的，跳过。"""
    when = time.time() if now is None else now
    cutoff = when - int(days) * DAY_SECONDS
    trash_fd = _trash_fd(pv)
    try:
        due = [(day, slot, deleted_at) for day, slot, deleted_at, _fd in _walk_slots(trash_fd)
               if deleted_at <= cutoff]
    finally:
        os.close(trash_fd)
    removed = 0
    for start in range(0, len(due), EXPIRE_BATCH):
        with files._locked(pv, lock_timeout):
            trash_fd = _trash_fd(pv)
            try:
                for day, slot, deleted_at in due[start:start + EXPIRE_BATCH]:
                    try:
                        day_fd, slot_fd = _open_slot(trash_fd, day, slot)
                    except ApiError:
                        continue                   # 已经被恢复或彻底删除
                    try:
                        try:
                            info = _inspect(slot_fd, day, slot, deleted_at)
                        finally:
                            os.close(slot_fd)
                        _audit_then_remove(conn, trash_fd, day_fd, info, actor=WORKER_ACTOR,
                                           action=ACTION_EXPIRED, target=pv.account_id, at=int(when))
                    finally:
                        os.close(day_fd)
                    removed += 1
            finally:
                os.close(trash_fd)
    return removed


def _audit_then_remove(conn: sqlite3.Connection, trash_fd: int, day_fd: int, info: Slot, *, actor: str,
                       action: str, target: str, at: Optional[int] = None) -> None:
    """彻底删一个格子并写审计。先提交审计、后删：删到一半出错时审计多一行、格子还在回收区（可以再删），
    不会出现文件没了却没有审计。"""
    with transaction(conn):
        if at is None:
            audit(conn, actor, action, target, info.detail())
        else:
            audit(conn, actor, action, target, info.detail(), at=at)
    _remove_slot(trash_fd, day_fd, info.day, info.slot)
