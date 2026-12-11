"""私有库里的文件：清单、读、带条件的写、删进回收区、名字规则、用量（云端第 2 步方案 3.5 节、5.2 节）。

相对路径都相对本人的 vault/（形如 Spark/笔记/a.md）。库只从 vaults.PrivateVault 来，PrivateVault 只从
vaults.locate(数据根目录, 账号 id) 来；这里不收别的位置。

路径怎么挡（每一条都要过）：
1. 写法：core/api_v1/sandbox.check_relative：`..`、绝对路径、盘符、`~`、反斜杠、控制字符、点开头的段都拒（400）。
2. 解开符号链接核对：sandbox.resolve(本人的库, 路径) 落到库外的拒（400）。
3. 真正打开时：从数据根目录开始一级一级相对 dir_fd 打开，每一级都带 O_NOFOLLOW。路径上任何一级（含文件本身）
   是符号链接，都当作「不在」（读、删回 404）或「不能用」（写回 409）。所以核对和打开之间有人换成符号链接，
   也走不到库外。私有库里不认任何符号链接，库内的也不认；接口从不建符号链接。

写（write、stage_stream 加 write_staged）：
- 只收 Spark/<七个顶层目录之一>/ 下的 .md、png、jpg、jpeg、gif、webp、pdf（扩展名不分大小写，UPLOAD_TYPES），
  别的 400 bad_type。上限按类分（Limits.max_for）：.md 是 file_max_bytes，图片 image_max_bytes，PDF pdf_max_bytes。
  .md 正文要是 UTF-8；图片、PDF 的文件头要跟扩展名对得上（cloud/api/filetypes.upload_magic_ok），
  对不上 400 type_mismatch。都在写任何东西之前查。SVG 不收。
- 请求体大于 STREAM_THRESHOLD（8 MB）的由接口层走 stage_stream：边收边写进 tmp/ 的临时文件、边算 sha，
  不整个进内存；收完再交给 write_staged 放到位。失败（断开、没收全、条件不符、超上限）一律去掉这个临时文件。
- 每一段按 UTF-8 不超过 NAME_MAX_BYTES（200）字节。跟已有兄弟名字只差大小写或只差 NFC/NFD 的，拒（409）。
- 必须带条件：新建 if_none_match=True；覆盖 if_match=<现有文件的 git blob sha>。都不带 428；对不上 412，
  异常带上当前的 sha（PreconditionFailed.current_sha）。
- 临时文件写在 users/<id>/tmp/ 里（独占建、0600、fsync），再放到目标位置（同一个文件系统，原子）：
  覆盖用 rename；新建用硬链接（link），目标已在时失败，不会盖掉锁外冒出来的同名文件。
  中途被杀，目标位置要么是旧的、要么是新的，不会是半个；没写完的临时文件留在 tmp/，不在库里。
- 整个检查加写入在这个账号的库锁里（vaults.vault_lock）。两个进程同时写同一个文件，后拿到锁的看到 sha
  变了，得到 412。

删（delete）：只有一种：移进 users/<id>/trash/<UTC 日期>/<时分秒>-<随机 16 位十六进制>/<原文件名>。
- 每次删都独占地新建一个格子目录（mkdir），所以重名的不会互相覆盖。格子里另放一个 .origin（原路径、sha、时间）。
- 必须带 if_match，对不上 412。
- 这个模块里没有任何删除用户文件的调用。唯一的 unlink 在 _drop_tmp 里，只去掉 tmp/ 里自己刚建的临时名字
  （写失败的收尾；新建成功后去掉多出来的那个硬链接名字）。它从来不是用户的内容。
- 账号目录还没建（没调过 vaults.ensure）时，读写删都回 503，不顺手建目录。

用量（usage）：vault/、trash/、tmp/ 里的东西按占盘算（回收区也算：不算的话「写了删、删了写」能把盘写满）。
每个普通文件按 disk_bytes(大小)，即大小向上取整到 BLOCK（4096）、至少一个 BLOCK；每个目录、每个别的条目
（符号链接等）按一个 BLOCK。只加文件大小的话，空文件、深目录不占用量，能绕过上限（第 4 批审查实测）。
另外数条目（文件加目录，含回收区），上限 Limits.max_entries（默认 50000），超了 413 too_many_entries。
写路径的目录层数：Spark/ 往下最多 MAX_DIR_DEPTH（12）层（含七个顶层目录那一层），超了 400 too_deep，什么都不建。
按账号缓存 USAGE_TTL 秒；写之前比一下，超了 413 quota_exceeded。是软上限：缓存期间别的进程写的
算不进来，可能超出一点。删除不受这两个上限挡（不然满了以后删不掉东西）。

缓存（方案 5.2 节第 4 条）：指纹缓存和用量缓存都在 AccountCache 里，一个账号一个，由 CacheRegistry.get(账号 id)
交出。键里没有别的账号的东西，拿不到别人的。第 1 步 /public/tree 的缓存只按相对路径做键，这里不照抄。

错误都抛 core.api_v1.errors.ApiError（第 4 批直接按统一格式回）。消息里不带路径。
这个模块不读 SPARK_HOME、设置、个人版的笔记库。
"""

from __future__ import annotations

import codecs
import contextlib
import errno
import hashlib
import json
import os
import re
import secrets
import stat
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

from core import layout
from core.api_v1 import sandbox
from core.api_v1.errors import ApiError

from cloud.api import filetypes
from cloud.private import vaults
from cloud.public.library import NAME_MAX_BYTES

MB = 1024 * 1024
DEFAULT_QUOTA_BYTES = 2048 * MB
DEFAULT_FILE_MAX_BYTES = 8 * MB      # .md 的上限。同个人版 core/api_v1/sync.MAX_NOTE_BYTES
DEFAULT_IMAGE_MAX_BYTES = 20 * MB    # png、jpg、jpeg、gif、webp
DEFAULT_PDF_MAX_BYTES = 50 * MB
DEFAULT_TRASH_DAYS = 30              # 回收区保留几天（v0.4 第 3 批，cloud/private/trash.py）
STREAM_THRESHOLD = 8 * MB            # 请求体大于它的不进内存，边收边写进 tmp/（v0.4 第 2 批）
USAGE_TTL = 60.0                     # 秒
BLOCK = 4096                         # 用量按占盘算的单位（字节）
DEFAULT_MAX_ENTRIES = 50_000         # 每个账号的条目数上限（文件加目录，含回收区）
MAX_DIR_DEPTH = 12                   # Spark/ 往下最多几层目录。真实笔记库 12-04 实测最深 6 层
NOTE_SUFFIX = ".md"
# 收哪些扩展名（小写）→ 哪一类。上限按类取（Limits.max_for）
UPLOAD_TYPES = {".md": "md", ".png": "image", ".jpg": "image", ".jpeg": "image", ".gif": "image",
                ".webp": "image", ".pdf": "pdf"}
SKIP_SUFFIXES = (".log", ".tmp", ".partial")
ORIGIN_FILE = ".origin"
LIST_VERSION = 1
_SHA = re.compile(r"[0-9a-f]{40}")
_CHUNK = 1 << 20
STALE_TMP_SECONDS = 3600             # tmp/ 里比这更旧的临时文件是进程被杀留下的，传大文件前清掉
_TMP_NAME = re.compile(r"[0-9a-f]{32}\.tmp")    # _stage、stage_stream 起的名字：uuid4().hex + .tmp
AUDIO_TMP_NAME = re.compile(r"audio-[0-9a-f]{32}\.tmp")
STALE_AUDIO_SECONDS = 7 * 24 * 60 * 60

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_READ_FLAGS = os.O_RDONLY | os.O_NONBLOCK | _NOFOLLOW    # O_NONBLOCK：FIFO 不卡住


# ---------------------------------------------------------------- 错误

def _err(status: int, code: str, message: str) -> ApiError:
    return ApiError(status, code, message)


def _not_found() -> ApiError:
    return _err(404, "not_found", "没有这个文件")


def _unavailable() -> ApiError:
    return _err(503, "private_unavailable", "私有库还没建好")


class PreconditionFailed(ApiError):
    """条件不符（412）。current_sha 是当前文件的 sha；文件不在时是 None。"""

    def __init__(self, current_sha: Optional[str]):
        headers = {"ETag": f'"{current_sha}"'} if current_sha else {}
        super().__init__(412, "precondition_failed", "条件不符：文件已经变了，或者不是你以为的状态", headers)
        self.current_sha = current_sha


# ---------------------------------------------------------------- 上限和缓存

@dataclass(frozen=True)
class Limits:
    quota_bytes: int = DEFAULT_QUOTA_BYTES
    file_max_bytes: int = DEFAULT_FILE_MAX_BYTES        # 只管 .md
    max_entries: int = DEFAULT_MAX_ENTRIES
    image_max_bytes: int = DEFAULT_IMAGE_MAX_BYTES
    pdf_max_bytes: int = DEFAULT_PDF_MAX_BYTES
    trash_days: int = DEFAULT_TRASH_DAYS

    @classmethod
    def from_mb(cls, quota_mb: int, file_mb: int, max_entries: int = DEFAULT_MAX_ENTRIES,
                image_mb: int = DEFAULT_IMAGE_MAX_BYTES // MB, pdf_mb: int = DEFAULT_PDF_MAX_BYTES // MB,
                trash_days: int = DEFAULT_TRASH_DAYS) -> "Limits":
        return cls(quota_bytes=int(quota_mb) * MB, file_max_bytes=int(file_mb) * MB, max_entries=int(max_entries),
                   image_max_bytes=int(image_mb) * MB, pdf_max_bytes=int(pdf_mb) * MB, trash_days=int(trash_days))

    def max_for(self, ext: str) -> int:
        """这个扩展名（小写，UPLOAD_TYPES 里的）单个文件的上限（字节）。"""
        kind = UPLOAD_TYPES[ext]
        return {"md": self.file_max_bytes, "image": self.image_max_bytes, "pdf": self.pdf_max_bytes}[kind]

    def upload_types(self) -> dict:
        """GET /private/usage 的 upload_types：扩展名 → 单个文件的上限（字节）。"""
        return {ext: self.max_for(ext) for ext in UPLOAD_TYPES}

    @property
    def max_upload_bytes(self) -> int:
        """三类上限里最大的：PUT /private/file 的请求体上限（app.py）。"""
        return max(self.file_max_bytes, self.image_max_bytes, self.pdf_max_bytes)


def disk_bytes(size: int) -> int:
    """一个普通文件按占盘算的字节数：大小向上取整到 BLOCK，至少一个 BLOCK（空文件也占）。"""
    return max(-(-int(size) // BLOCK) * BLOCK, BLOCK)


@dataclass(frozen=True)
class Usage:
    """各区按占盘算的字节数（见 disk_bytes；目录各算一个 BLOCK），entries 是三区的条目总数（文件加目录）。"""
    vault_bytes: int
    trash_bytes: int
    tmp_bytes: int
    entries: int = 0

    @property
    def total(self) -> int:
        return self.vault_bytes + self.trash_bytes + self.tmp_bytes


class AccountCache:
    """一个账号的缓存：指纹（相对路径 → (文件身份, sha)）和用量。只给这个账号用。"""

    def __init__(self, account_id: str, clock: Callable[[], float] = time.monotonic):
        self.account_id = vaults.check_account_id(account_id)
        self.lock = threading.Lock()
        self.sha: dict[str, tuple[tuple, str]] = {}
        self.usage: Optional[Usage] = None
        self.usage_at = 0.0
        self.clock = clock
        # 这个账号同时只能有一个大文件在传（v0.4 第 2 批审查）：拿不到就回 503，不排队
        self.big_upload = threading.Lock()


class CacheRegistry:
    """每个账号一个 AccountCache。键就是账号 id；拿缓存要给 id，拿到的只有这个账号的。"""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._lock = threading.Lock()
        self._caches: dict[str, AccountCache] = {}
        self._clock = clock

    def get(self, account_id: str) -> AccountCache:
        vaults.check_account_id(account_id)
        with self._lock:
            cache = self._caches.get(account_id)
            if cache is None:
                cache = self._caches[account_id] = AccountCache(account_id, self._clock)
            return cache


def _check_cache(pv: vaults.PrivateVault, cache: AccountCache) -> None:
    if cache.account_id != pv.account_id:
        raise ValueError("缓存跟私有库不是同一个账号")


# ---------------------------------------------------------------- 名字规则

def name_key(name: str) -> str:
    """判断撞名用的键：不分大小写、不分 NFC/NFD。"""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", name).casefold())


def _skipped(name: str) -> bool:
    return name.startswith(".") or name.lower().endswith(SKIP_SUFFIXES)


def _utf8_ok(text: str) -> bool:
    try:
        text.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def check_read_path(rel) -> list[str]:
    """读用的路径：写法合规；最后一段不是点开头、不是 .log/.tmp/.partial。返回分好的段。"""
    parts = sandbox.check_relative(rel)
    if not _utf8_ok(rel):
        raise _err(400, "bad_path", "路径不是合法的 UTF-8")
    if _skipped(parts[-1]):
        raise _not_found()
    return parts


def upload_ext(name: str) -> Optional[str]:
    """文件名的扩展名（小写），在 UPLOAD_TYPES 里才返回；别的（含只有扩展名、没有扩展名）返回 None。"""
    dot = name.rfind(".")
    if dot <= 0:
        return None
    ext = name[dot:].lower()
    return ext if ext in UPLOAD_TYPES else None


def check_write_path(rel) -> list[str]:
    """写、删用的路径：在 Spark/<七个顶层目录之一>/ 下，扩展名在 UPLOAD_TYPES 里，每一段不超过 NAME_MAX_BYTES 字节。"""
    parts = sandbox.check_relative(rel)
    if not _utf8_ok(rel):
        raise _err(400, "bad_path", "路径不是合法的 UTF-8")
    if len(parts) < 3 or parts[0] != layout.SPARK_DIRNAME or parts[1] not in vaults.PRIVATE_TOP_DIRS:
        raise _err(400, "bad_path", "只能写在 Spark/ 下的七个顶层目录里")
    if upload_ext(parts[-1]) is None:
        raise _err(400, "bad_type", "只收 .md、png、jpg、jpeg、gif、webp、pdf")
    if len(parts) - 2 > MAX_DIR_DEPTH:              # parts = Spark / 目录… / 文件名
        raise _err(400, "too_deep", f"Spark/ 往下最多 {MAX_DIR_DEPTH} 层文件夹")
    for p in parts:
        if len(p.encode("utf-8")) > NAME_MAX_BYTES:
            raise _err(400, "name_too_long", f"每一段名字最多 {NAME_MAX_BYTES} 字节（UTF-8）")
    return parts


def _check_sibling(dir_fd: int, name: str) -> bool:
    """name 在这一级已经在（同名）返回 True；不在返回 False。跟已有兄弟只差大小写或只差 NFC/NFD 的，抛 409。"""
    names = os.listdir(dir_fd)
    if name in names:
        return True
    key = name_key(name)
    if any(name_key(n) == key for n in names):
        raise _err(409, "name_conflict", "已有只差大小写或只差 NFC/NFD 的同名文件或文件夹")
    return False


# ---------------------------------------------------------------- 打开

def blob_sha_bytes(data: bytes) -> str:
    h = hashlib.sha1()
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


def _blob_sha_fd(fd: int, size: int) -> str:
    h = hashlib.sha1()
    h.update(b"blob %d\0" % size)
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        chunk = os.read(fd, _CHUNK)
        if not chunk:
            break
        h.update(chunk)
    return h.hexdigest()


def _ident(st: os.stat_result) -> tuple:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _vault_fd(pv: vaults.PrivateVault) -> int:
    try:
        return vaults.open_parts(pv.data_root, pv.vault_parts)
    except vaults.Unavailable:
        raise _unavailable() from None


def _walk(vault_fd: int, dir_parts, *, check_names: bool = False) -> tuple[int, list[str]]:
    """从库根往下打开 dir_parts，每一级不跟随符号链接。返回 (最深一级已在的目录的描述符, 还缺的段)。
    某一级在但不是真目录（符号链接、文件），抛 vaults.Unavailable。check_names：每一级查撞名（写用）。"""
    fd = os.dup(vault_fd)
    try:
        for i, name in enumerate(dir_parts):
            exists = _check_sibling(fd, name) if check_names else None
            try:
                nxt = vaults.open_dir(name, fd)
            except vaults.Unavailable as e:
                if e.errno == errno.ENOENT and exists is not True:
                    return fd, list(dir_parts[i:])
                raise
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd, []


@dataclass(frozen=True)
class _Current:
    sha: str
    size: int
    ident: tuple


def _current(parent_fd: int, name: str) -> Optional[_Current]:
    """parent 下 name 的现状：不在返回 None；是普通文件返回 sha 和身份；别的（符号链接、目录、FIFO）抛 409。"""
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):
        raise _err(409, "not_regular", "这个位置上的不是普通文件")
    fd = os.open(name, _READ_FLAGS, dir_fd=parent_fd)
    try:
        fst = os.fstat(fd)
        if _ident(fst) != _ident(st):
            raise _err(409, "changed", "文件在检查时变了，请重试")
        return _Current(sha=_blob_sha_fd(fd, fst.st_size), size=fst.st_size, ident=_ident(fst))
    finally:
        os.close(fd)


def open_file(pv: vaults.PrivateVault, rel):
    """只读打开本人库里的一个文件。返回 (文件对象, stat)，调用方关。不在、不是普通文件、路径上有符号链接：404。"""
    parts = check_read_path(rel)
    vfd = _vault_fd(pv)
    try:
        sandbox.resolve(pv.vault_root, rel)
        try:
            pfd, missing = _walk(vfd, parts[:-1])
        except vaults.Unavailable:
            raise _not_found() from None
        try:
            if missing:
                raise _not_found()
            try:
                fd = os.open(parts[-1], _READ_FLAGS, dir_fd=pfd)
            except OSError:
                raise _not_found() from None
        finally:
            os.close(pfd)
    finally:
        os.close(vfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _not_found()
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "rb"), st


def read(pv: vaults.PrivateVault, cache: AccountCache, rel) -> tuple[bytes, str]:
    """读本人库里的一个文件，返回 (内容, sha)。"""
    _check_cache(pv, cache)
    f, st = open_file(pv, rel)
    with f:
        data = f.read()
    return data, blob_sha_bytes(data)


# ---------------------------------------------------------------- 清单

def list_files(pv: vaults.PrivateVault, cache: AccountCache) -> dict:
    """本人库里能下载的文件：{"version": 1, "files": [{"path", "sha", "size", "mtime_ms"}]}，按路径排序。
    不进点开头的文件夹，不跟随任何符号链接，不列点开头的文件和 .log/.tmp/.partial。"""
    _check_cache(pv, cache)
    vfd = _vault_fd(pv)
    out = []
    seen = set()
    vault_bytes = 0
    try:
        for top, dirs, files, dfd in os.fwalk(".", dir_fd=vfd, follow_symlinks=False):
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and _utf8_ok(d))
            for name in files:
                try:
                    st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                vault_bytes += st.st_size
                if _skipped(name) or not _utf8_ok(name):
                    continue
                rel = os.path.normpath(os.path.join(top, name)).replace(os.sep, "/")
                try:
                    sandbox.check_relative(rel)
                except ApiError:
                    continue
                ident = _ident(st)
                with cache.lock:
                    hit = cache.sha.get(rel)
                if hit and hit[0] == ident:
                    sha = hit[1]
                else:
                    try:
                        fd = os.open(name, _READ_FLAGS, dir_fd=dfd)
                    except OSError:
                        continue
                    try:
                        fst = os.fstat(fd)
                        if _ident(fst) != ident:
                            continue
                        sha = _blob_sha_fd(fd, fst.st_size)
                    finally:
                        os.close(fd)
                    with cache.lock:
                        cache.sha[rel] = (ident, sha)
                seen.add(rel)
                out.append({"path": rel, "sha": sha, "size": st.st_size, "mtime_ms": st.st_mtime_ns // 1_000_000})
    finally:
        os.close(vfd)
    with cache.lock:
        for rel in list(cache.sha):
            if rel not in seen:
                del cache.sha[rel]
    out.sort(key=lambda x: x["path"])
    return {"version": LIST_VERSION, "files": out}


# ---------------------------------------------------------------- 用量

def _tree_usage(data_root: str, parts) -> tuple[int, int]:
    """parts 这个区（不含它本身）按占盘算的字节数和条目数。普通文件按 disk_bytes，目录和别的条目各一个 BLOCK。
    不跟随符号链接。"""
    try:
        fd = vaults.open_parts(data_root, parts)
    except vaults.Unavailable:
        return 0, 0
    total = entries = 0
    try:
        for _top, dirs, names, dfd in os.fwalk(".", dir_fd=fd, follow_symlinks=False):
            entries += len(dirs)
            total += len(dirs) * BLOCK
            for name in names:
                entries += 1
                try:
                    st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                except OSError:
                    total += BLOCK
                    continue
                total += disk_bytes(st.st_size) if stat.S_ISREG(st.st_mode) else BLOCK
    finally:
        os.close(fd)
    return total, entries


def usage(pv: vaults.PrivateVault, cache: AccountCache, *, fresh: bool = False) -> Usage:
    """本人私有区占了多少字节（vault/、trash/、tmp/）。按账号缓存 USAGE_TTL 秒。"""
    _check_cache(pv, cache)
    now = cache.clock()
    with cache.lock:
        if not fresh and cache.usage is not None and now - cache.usage_at < USAGE_TTL:
            return cache.usage
    (vb, ve), (tb, te), (mb, me) = (_tree_usage(pv.data_root, pv.vault_parts),
                                    _tree_usage(pv.data_root, pv.trash_parts),
                                    _tree_usage(pv.data_root, pv.tmp_parts))
    u = Usage(vault_bytes=vb, trash_bytes=tb, tmp_bytes=mb, entries=ve + te + me)
    with cache.lock:
        cache.usage, cache.usage_at = u, now
    return u


def _adjust_usage(cache: AccountCache, *, vault: int = 0, trash: int = 0, entries: int = 0) -> None:
    with cache.lock:
        if cache.usage is not None:
            u = cache.usage
            cache.usage = Usage(max(0, u.vault_bytes + vault), max(0, u.trash_bytes + trash), u.tmp_bytes,
                                max(0, u.entries + entries))


# ---------------------------------------------------------------- 写

@contextlib.contextmanager
def _locked(pv: vaults.PrivateVault, timeout: float):
    """拿这个账号的库锁。拿不到回 503 busy；账号目录的上级不在回 503 private_unavailable。"""
    cm = vaults.vault_lock(pv, timeout)
    try:
        cm.__enter__()
    except vaults.LockTimeout:
        raise _err(503, "busy", "私有库正忙，请稍后再试") from None
    except vaults.Unavailable:
        raise _unavailable() from None
    try:
        yield
    finally:
        cm.__exit__(None, None, None)


def _check_sha(value, what: str) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise _err(400, "bad_precondition", f"{what}要是 40 位小写十六进制的 sha")
    return value


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _fsync_dir(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError:
        pass


def _stage(tmp_fd: int, data: bytes) -> str:
    """在 tmp/ 里独占建一个临时文件，写入并 fsync。返回临时文件名。"""
    name = f"{uuid.uuid4().hex}.tmp"
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, vaults.FILE_MODE, dir_fd=tmp_fd)
    try:
        os.fchmod(fd, vaults.FILE_MODE)
        _write_all(fd, data)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        _drop_tmp(tmp_fd, name)
        raise
    os.close(fd)
    return name


def _drop_tmp(tmp_fd: int, name: str) -> None:
    """去掉自己刚建的临时文件（只在 tmp/ 里，只用于写失败的收尾）。"""
    try:
        os.unlink(name, dir_fd=tmp_fd)
    except FileNotFoundError:
        pass


def _too_large(ext: str, limits: Limits) -> ApiError:
    what = {"md": ".md 文件", "image": "图片", "pdf": "PDF"}[UPLOAD_TYPES[ext]]
    return _err(413, "too_large", f"{what}最多 {limits.max_for(ext) // MB} MB")


def _quota_exceeded(used: int, limits: Limits) -> ApiError:
    return _err(413, "quota_exceeded", f"云端空间满了（已用 {used // MB} MB，上限 {limits.quota_bytes // MB} MB）。"
                                       "先清一下回收区或删掉不用的文件")


def _check_head(ext: str, name: str, head: bytes) -> None:
    """图片、PDF 的文件头要跟扩展名对得上（head 是正文开头，至少 MAGIC_HEAD_BYTES 个字节或者整个正文）。"""
    if UPLOAD_TYPES[ext] != "md" and not filetypes.upload_magic_ok(name, head):
        raise _err(400, "type_mismatch", "文件内容跟扩展名对不上")


def _check_conditions(if_match, if_none_match) -> None:
    if if_match is None and not if_none_match:
        raise _err(428, "precondition_required", "要带条件：新建带 If-None-Match: *，覆盖带 If-Match: <sha>")
    if if_match is not None and if_none_match:
        raise _err(400, "bad_precondition", "If-Match 和 If-None-Match 只能带一个")
    if if_match is not None:
        _check_sha(if_match, "If-Match ")


def check_upload(rel, size: int, *, if_match: Optional[str] = None, if_none_match: bool = False,
                 limits: Limits = Limits()) -> tuple[list[str], str]:
    """收请求体之前能查的都查：路径、扩展名、条件、按 Content-Length 的单个上限。返回 (分好的段, 扩展名（小写）)。"""
    parts = check_write_path(rel)
    _check_conditions(if_match, if_none_match)
    ext = upload_ext(parts[-1])
    if size > limits.max_for(ext):
        raise _too_large(ext, limits)
    return parts, ext


def precheck_quota(pv: vaults.PrivateVault, cache: AccountCache, rel, size: int, *, limits: Limits = Limits()) -> None:
    """新建时按 Content-Length 先比一次总量（不收请求体）。只给新建用：覆盖的差额要在锁里看现有文件才算得准，
    这里比严了会挡掉本来放得下的覆盖。软上限，锁里收完还会再比一次。"""
    _check_cache(pv, cache)
    used = usage(pv, cache)
    if used.total + disk_bytes(size) > limits.quota_bytes:
        raise _quota_exceeded(used.total, limits)


def write(pv: vaults.PrivateVault, cache: AccountCache, rel, data: bytes, *,
          if_match: Optional[str] = None, if_none_match: bool = False, limits: Limits = Limits(),
          lock_timeout: float = vaults.LOCK_TIMEOUT) -> dict:
    """带条件地写本人库里的一个文件（请求体已在内存里）。返回 {"path", "sha", "size", "mtime_ms", "created"}。"""
    _check_cache(pv, cache)
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("data 要是 bytes")
    if isinstance(data, bytearray):       # bytes 原样用，不再拷一份
        data = bytes(data)
    parts, ext = check_upload(rel, len(data), if_match=if_match, if_none_match=if_none_match, limits=limits)
    if UPLOAD_TYPES[ext] == "md":
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise _err(400, "not_utf8", "正文要是 UTF-8") from None
    _check_head(ext, parts[-1], data[:filetypes.MAGIC_HEAD_BYTES])
    return _place(pv, cache, rel, parts, size=len(data), new_sha=blob_sha_bytes(data),
                  stage=lambda tmp_fd: _stage(tmp_fd, data), own_tmp=False,
                  if_match=if_match, if_none_match=if_none_match, limits=limits, lock_timeout=lock_timeout)


@dataclass(frozen=True)
class Staged:
    """stage_stream 收好的临时文件：tmp/ 里的名字、大小、git blob sha。"""
    name: str
    size: int
    sha: str


def _read_exact(stream, n: int) -> bytes:
    """从请求流里读 n 个字节（每次最多 _CHUNK）。读到空（断开、没发全）抛 400 incomplete_body。"""
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(min(_CHUNK, n - len(buf)))
        if not chunk:
            raise _err(400, "incomplete_body", "请求体没收全（连接断了？）")
        buf += chunk
    return bytes(buf)


def sweep_stale_tmp(pv: vaults.PrivateVault, cache: AccountCache, *, now: Optional[float] = None,
                    lock_timeout: float = vaults.LOCK_TIMEOUT) -> int:
    """在本人库锁里清掉 tmp/ 下修改时间早于 STALE_TMP_SECONDS 的临时文件，返回清了几个。
    进程被杀（SIGKILL、OOM、发布切换）时 stage_stream 的临时文件删不掉，会一直占用量。
    普通写入的临时文件保留一小时，排队的转写录音保留七天。不跟随符号链接，也不进子目录。
    清过就让用量缓存失效，下次现算。"""
    _check_cache(pv, cache)
    when = time.time() if now is None else now
    removed = 0
    with _locked(pv, lock_timeout):
        try:
            tmp_fd = vaults.open_parts(pv.data_root, pv.tmp_parts)
        except vaults.Unavailable:
            raise _unavailable() from None
        try:
            for name in os.listdir(tmp_fd):
                if AUDIO_TMP_NAME.fullmatch(name):
                    retention = STALE_AUDIO_SECONDS
                elif _TMP_NAME.fullmatch(name):
                    retention = STALE_TMP_SECONDS
                else:
                    continue
                try:
                    st = os.stat(name, dir_fd=tmp_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(st.st_mode) and st.st_mtime < when - retention:
                    _drop_tmp(tmp_fd, name)
                    removed += 1
            if removed:
                _fsync_dir(tmp_fd)
        finally:
            os.close(tmp_fd)
    if removed:
        with cache.lock:
            cache.usage = None
    return removed


def stage_stream(pv: vaults.PrivateVault, rel, stream, size: int, *, if_match: Optional[str] = None,
                 if_none_match: bool = False, limits: Limits = Limits(),
                 cache: Optional[AccountCache] = None) -> Staged:
    """大文件：从 stream 读正好 size 个字节，边收边写进 tmp/ 的临时文件（独占建、0600、fsync），边算 sha。
    内存里一次最多 _CHUNK。先读文件头查过类型才建临时文件；对不上什么都不写。
    中途出任何错（断开、没收全、磁盘错）都去掉这个临时文件再抛。成功后调用方要交给 write_staged；
    write_staged 失败时它自己去掉临时文件。给了 cache 时，先清掉 tmp/ 里过时的临时文件（sweep_stale_tmp）。"""
    parts, ext = check_upload(rel, size, if_match=if_match, if_none_match=if_none_match, limits=limits)
    if cache is not None:
        sweep_stale_tmp(pv, cache)
    head = _read_exact(stream, min(size, filetypes.MAGIC_HEAD_BYTES))
    _check_head(ext, parts[-1], head)
    decoder = codecs.getincrementaldecoder("utf-8")() if UPLOAD_TYPES[ext] == "md" else None
    h = hashlib.sha1()
    h.update(b"blob %d\0" % size)
    try:
        tmp_fd = vaults.open_parts(pv.data_root, pv.tmp_parts)
    except vaults.Unavailable:
        raise _unavailable() from None
    try:
        name = f"{uuid.uuid4().hex}.tmp"
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, vaults.FILE_MODE, dir_fd=tmp_fd)
        try:
            try:
                os.fchmod(fd, vaults.FILE_MODE)
                got = 0
                chunk = head
                while True:
                    if decoder is not None:
                        try:
                            decoder.decode(chunk, final=got + len(chunk) >= size)
                        except UnicodeDecodeError:
                            raise _err(400, "not_utf8", "正文要是 UTF-8") from None
                    h.update(chunk)
                    _write_all(fd, chunk)
                    got += len(chunk)
                    if got >= size:
                        break
                    chunk = stream.read(min(_CHUNK, size - got))
                    if not chunk:
                        raise _err(400, "incomplete_body", "请求体没收全（连接断了？）")
                os.fsync(fd)
            finally:
                os.close(fd)
        except BaseException:
            _drop_tmp(tmp_fd, name)
            raise
        _fsync_dir(tmp_fd)
    finally:
        os.close(tmp_fd)
    return Staged(name=name, size=size, sha=h.hexdigest())


def drop_staged(pv: vaults.PrivateVault, staged: Staged) -> None:
    """去掉 stage_stream 建的临时文件（只在 tmp/ 里）。"""
    try:
        tmp_fd = vaults.open_parts(pv.data_root, pv.tmp_parts)
    except vaults.Unavailable:
        return
    try:
        _drop_tmp(tmp_fd, staged.name)
    finally:
        os.close(tmp_fd)


def write_staged(pv: vaults.PrivateVault, cache: AccountCache, rel, staged: Staged, *,
                 if_match: Optional[str] = None, if_none_match: bool = False, limits: Limits = Limits(),
                 lock_timeout: float = vaults.LOCK_TIMEOUT) -> dict:
    """把 stage_stream 收好的临时文件按条件放到库里。规则同 write。失败时去掉临时文件。"""
    try:
        _check_cache(pv, cache)
        parts, _ext = check_upload(rel, staged.size, if_match=if_match, if_none_match=if_none_match, limits=limits)
        return _place(pv, cache, rel, parts, size=staged.size, new_sha=staged.sha,
                      stage=lambda tmp_fd: staged.name, own_tmp=True,
                      if_match=if_match, if_none_match=if_none_match, limits=limits, lock_timeout=lock_timeout)
    except BaseException:
        drop_staged(pv, staged)
        raise


def _place(pv: vaults.PrivateVault, cache: AccountCache, rel, parts, *, size: int, new_sha: str,
           stage: Callable[[int], str], own_tmp: bool, if_match: Optional[str], if_none_match: bool,
           limits: Limits, lock_timeout: float) -> dict:
    """在库锁里查条件、用量、条目数，再把临时文件放到位（覆盖 rename，新建 link）。
    stage(tmp_fd) 交出 tmp/ 里的临时文件名：内存里的正文这时才写（前面的检查没过就什么都不写）；
    own_tmp：临时文件是锁外已经收好的（stage_stream），它本身已算进 tmp/ 的用量，这里从现算的用量里扣掉。"""
    with _locked(pv, lock_timeout):
        vfd = _vault_fd(pv)
        try:
            sandbox.resolve(pv.vault_root, rel)
            try:
                pfd, missing = _walk(vfd, parts[:-1], check_names=True)
            except vaults.Unavailable:
                raise _err(409, "path_conflict", "路径上有不是文件夹的东西") from None
            try:
                name = parts[-1]
                if missing:
                    cur = None
                else:
                    _check_sibling(pfd, name)
                    cur = _current(pfd, name)
                if if_none_match and cur is not None:
                    raise PreconditionFailed(cur.sha)
                if if_match is not None and (cur is None or cur.sha != if_match):
                    raise PreconditionFailed(cur.sha if cur else None)
                if own_tmp:
                    # 传得久的大文件可能比用量缓存活得长：现算，扣掉自己的临时文件，免得算两遍
                    u = usage(pv, cache, fresh=True)
                    used = Usage(u.vault_bytes, u.trash_bytes, max(0, u.tmp_bytes - disk_bytes(size)),
                                 max(0, u.entries - 1))
                    with cache.lock:      # 缓存里也放扣过的：成功、失败，临时文件都会去掉
                        cache.usage = used
                else:
                    used = usage(pv, cache)
                new_entries = len(missing) + (0 if cur else 1)
                if used.entries + new_entries > limits.max_entries:
                    raise _err(413, "too_many_entries", f"私有区最多 {limits.max_entries} 个文件和文件夹（含回收区）")
                grow = disk_bytes(size) - (disk_bytes(cur.size) if cur else 0) + len(missing) * BLOCK
                if used.total + grow > limits.quota_bytes:
                    raise _quota_exceeded(used.total, limits)
                try:
                    tmp_fd = vaults.open_parts(pv.data_root, pv.tmp_parts)
                except vaults.Unavailable:
                    raise _unavailable() from None
                try:
                    tmp_name = stage(tmp_fd)
                    try:
                        for d in missing:          # 缺的文件夹现在才建：前面的检查没过就什么都不建
                            try:
                                nxt, _ = vaults.mkdir_open(d, pfd)
                            except vaults.Unavailable:
                                raise _err(409, "path_conflict", "路径上有不是文件夹的东西") from None
                            os.close(pfd)
                            pfd = nxt
                        if cur is not None:        # 检查之后（锁里）位置上的东西不该变；变了就不写
                            now = _current(pfd, name)
                            if now is None or now.ident != cur.ident:
                                raise PreconditionFailed(now.sha if now else None)
                            os.rename(tmp_name, name, src_dir_fd=tmp_fd, dst_dir_fd=pfd)
                        else:
                            # 新建用硬链接放上去：目标已在时 link 失败（EEXIST），原子，不会盖掉任何东西
                            try:
                                os.link(tmp_name, name, src_dir_fd=tmp_fd, dst_dir_fd=pfd, follow_symlinks=False)
                            except FileExistsError:
                                again = _current_or_none(pfd, name)
                                raise PreconditionFailed(again.sha if again else None) from None
                    except BaseException:
                        _drop_tmp(tmp_fd, tmp_name)
                        raise
                    if cur is None:
                        _drop_tmp(tmp_fd, tmp_name)   # 只去掉临时的那个名字；文件已经在库里有了自己的名字
                    _fsync_dir(pfd)
                    _fsync_dir(tmp_fd)
                finally:
                    os.close(tmp_fd)
                st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
            finally:
                os.close(pfd)
        finally:
            os.close(vfd)
    with cache.lock:
        cache.sha[rel] = (_ident(st), new_sha)
    _adjust_usage(cache, vault=grow, entries=new_entries)
    return {"path": rel, "sha": new_sha, "size": st.st_size, "mtime_ms": st.st_mtime_ns // 1_000_000,
            "created": cur is None}


def _current_or_none(dir_fd: int, name: str) -> Optional[_Current]:
    """同 _current，但不是普通文件时返回 None（只用来给 412 带上 sha）。"""
    try:
        return _current(dir_fd, name)
    except ApiError:
        return None


# ---------------------------------------------------------------- 删（只移进回收区）

def _trash_slot(pv: vaults.PrivateVault, when: float) -> tuple[int, str, bool]:
    """在 trash/<UTC 日期>/ 下独占地新建一个格子目录。返回 (格子的描述符, 相对账号目录的位置, 日期目录是不是新建的)。"""
    try:
        trash_fd = vaults.open_parts(pv.data_root, pv.trash_parts)
    except vaults.Unavailable:
        raise _unavailable() from None
    try:
        tm = time.gmtime(when)
        day = time.strftime("%Y-%m-%d", tm)
        try:
            day_fd, day_new = vaults.mkdir_open(day, trash_fd)
        except vaults.Unavailable:
            raise _unavailable() from None
        try:
            for _ in range(20):
                slot = f"{time.strftime('%H%M%S', tm)}-{secrets.token_hex(8)}"
                try:
                    os.mkdir(slot, vaults.DIR_MODE, dir_fd=day_fd)
                except FileExistsError:
                    continue
                try:
                    fd = vaults.open_dir(slot, day_fd)
                except vaults.Unavailable:
                    raise _unavailable() from None
                os.fchmod(fd, vaults.DIR_MODE)
                _fsync_dir(day_fd)
                return fd, f"{vaults.TRASH_DIR}/{day}/{slot}", day_new
            raise _err(503, "busy", "回收区建不了新格子，请稍后再试")
        finally:
            os.close(day_fd)
    finally:
        os.close(trash_fd)


def delete(pv: vaults.PrivateVault, cache: AccountCache, rel, *, if_match: Optional[str],
           lock_timeout: float = vaults.LOCK_TIMEOUT, now: Optional[float] = None) -> dict:
    """把本人库里的一个文件（.md、图片、PDF）移进回收区。返回 {"path", "sha", "size", "trash"}（trash 相对账号目录）。
    不永久删除任何东西。"""
    _check_cache(pv, cache)
    parts = check_write_path(rel)
    if if_match is None:
        raise _err(428, "precondition_required", "删除要带 If-Match: <sha>")
    _check_sha(if_match, "If-Match ")
    when = time.time() if now is None else now
    with _locked(pv, lock_timeout):
        vfd = _vault_fd(pv)
        try:
            sandbox.resolve(pv.vault_root, rel)
            try:
                pfd, missing = _walk(vfd, parts[:-1])
            except vaults.Unavailable:
                raise _not_found() from None
            try:
                if missing:
                    raise _not_found()
                name = parts[-1]
                try:
                    cur = _current(pfd, name)
                except ApiError as e:
                    if e.status == 409 and e.code == "not_regular":
                        raise _not_found() from None
                    raise
                if cur is None:
                    raise _not_found()
                if cur.sha != if_match:
                    raise PreconditionFailed(cur.sha)
                slot_fd, slot_rel, day_new = _trash_slot(pv, when)
                try:
                    origin = json.dumps({"path": rel, "sha": cur.sha, "size": cur.size,
                                         "deleted_at": int(when)}, ensure_ascii=False).encode("utf-8")
                    ofd = os.open(ORIGIN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW,
                                  vaults.FILE_MODE, dir_fd=slot_fd)
                    try:
                        os.fchmod(ofd, vaults.FILE_MODE)
                        _write_all(ofd, origin)
                        os.fsync(ofd)
                    finally:
                        os.close(ofd)
                    again = _current(pfd, name)          # 锁里不该变；变了就不动
                    if again is None or again.ident != cur.ident:
                        raise PreconditionFailed(again.sha if again else None)
                    # 格子是刚独占建的空目录，目标名不会盖掉任何东西
                    os.rename(name, name, src_dir_fd=pfd, dst_dir_fd=slot_fd)
                    _fsync_dir(slot_fd)
                    _fsync_dir(pfd)
                finally:
                    os.close(slot_fd)
            finally:
                os.close(pfd)
        finally:
            os.close(vfd)
    with cache.lock:
        cache.sha.pop(rel, None)
    new_dirs = 2 if day_new else 1                 # 格子目录，加上可能新建的日期目录
    _adjust_usage(cache, vault=-disk_bytes(cur.size),
                  trash=disk_bytes(cur.size) + disk_bytes(len(origin)) + new_dirs * BLOCK,
                  entries=new_dirs + 1)                # 文件本身只是挪了地方；多了 .origin 和新目录
    return {"path": rel, "sha": cur.sha, "size": cur.size, "trash": f"{slot_rel}/{name}"}
