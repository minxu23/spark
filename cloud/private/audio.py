"""Staging for private recordings. The original is only retained for the pending task."""

from __future__ import annotations

import os
import re
import stat
import uuid
from pathlib import PurePath

from core.api_v1.errors import ApiError
from cloud.private import files, vaults

MAX_BYTES = 24_000_000
MAX_REQUEST_BYTES = 24 * 1024 * 1024
TYPES = {
    ".flac": "audio/flac", ".mp3": "audio/mpeg", ".mp4": "video/mp4",
    ".mpeg": "audio/mpeg", ".mpga": "audio/mpeg", ".m4a": "audio/mp4",
    ".ogg": "audio/ogg", ".wav": "audio/wav", ".webm": "audio/webm",
}
_STAGE = re.compile(r"(?:audio-)?[0-9a-f]{32}\.tmp")


def extension(name: str) -> str:
    ext = PurePath(name).suffix.lower()
    if ext not in TYPES:
        raise ApiError(400, "bad_type", "请选择支持的音频或视频文件")
    return ext


def stage(pv, cache, upload, limits) -> tuple[str, str]:
    ext = extension(upload.filename or "")
    size = upload.stream.seek(0, os.SEEK_END)
    upload.stream.seek(0)
    if not 0 < size <= MAX_BYTES:
        raise ApiError(413, "too_large", "录音必须大于 0 且不超过 24 MB")
    name = "audio-" + uuid.uuid4().hex + ".tmp"
    with vaults.vault_lock(pv):
        used = files.usage(pv, cache, fresh=True)
        if used.entries >= limits.max_entries or used.total + files.disk_bytes(size) > limits.quota_bytes:
            raise ApiError(413, "quota_exceeded", "私有库空间不足，无法暂存录音")

        directory = vaults.open_parts(pv.data_root, pv.tmp_parts)
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK,
                         vaults.FILE_MODE, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as target:
                    left = size
                    while left:
                        chunk = upload.stream.read(min(1024 * 1024, left))
                        if not chunk:
                            raise ApiError(400, "incomplete_body", "录音没有上传完整")
                        target.write(chunk)
                        left -= len(chunk)
                    target.flush()
                    os.fsync(target.fileno())
                os.fsync(directory)
            except BaseException:
                os.unlink(name, dir_fd=directory)
                raise
        finally:
            os.close(directory)
            with cache.lock:
                cache.usage = None
    return name, ext


def read(pv, name: str) -> bytes:
    if not _STAGE.fullmatch(name):
        raise ValueError("invalid recording stage")
    directory = vaults.open_parts(pv.data_root, pv.tmp_parts)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_BYTES:
                raise ValueError("invalid recording size")
            content = stream.read(MAX_BYTES + 1)
            if len(content) != info.st_size:
                raise ValueError("recording changed")
            return content
    finally:
        os.close(directory)


def remove(pv, name: str) -> None:
    if not _STAGE.fullmatch(name):
        return
    try:
        directory = vaults.open_parts(pv.data_root, pv.tmp_parts)
    except vaults.Unavailable:
        return
    try:
        try:
            os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            pass
    finally:
        os.close(directory)
