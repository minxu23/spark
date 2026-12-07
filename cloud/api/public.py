"""/api/v1/public/*：公共内容的三个临时只读接口（云端第 1 步方案 5.2 节、11.6 节）。

格式是临时的，第 3 步（个人版下载公共内容）会重定。都要登录。

位置（方案第 6 节）：
- 公共库：<数据根目录>/public/vault/。清单里的路径相对这一层，形如 Spark/播客/节目/单集.md。
- 公共订阅列表：<数据根目录>/public/subscriptions.json（core/subscriptions_store 的格式：对象的列表）。
两个位置从 cloud/public/library 取（第 6 批定的，处理进程用的是同一份）。

路径检查复用个人版的沙箱 core/api_v1/sandbox.resolve：
`..`、绝对路径、盘符、`~`、反斜杠、控制字符、任何以点开头的段（含点开头的文件夹和文件）、
解开符号链接后落到库外的，都回 400 bad_path。清单也按同一套规则过滤，清单里有的都能下载。
另外跳过 .log、.tmp、.partial（处理到一半的文件），和管理员隐藏的广场剪藏副本（v0.3 第 c 批，square_items 里 hidden 的 path，连同只被它们引用的图片）。

不导入 core/cable_sync（边界测试不许）：清单和指纹在这里自己算。指纹跟个人版一样，是 git 的 blob sha
（sha1("blob <大小>\\0" + 内容)），按 (大小, 修改时刻, inode) 缓存在进程内存里。

订阅列表直接读文件，不经 core/subscriptions_store：那边读的时候可能顺手迁移并写回文件，
还要跟处理进程用同一个锁目录；这里只读，文件由 core/atomic 整个替换，读到的总是完整的一份。
只回白名单里的字段：output_dir、folder 是主机上的绝对路径，不回。
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading

from flask import Blueprint, current_app, jsonify, request, send_file

from core.api_v1 import sandbox
from core.api_v1.errors import ApiError

from cloud.api import filetypes
from cloud.public.library import subscriptions_path, vault_root  # noqa: F401  公共库、公共订阅列表的位置

bp = Blueprint("public", __name__)

SKIP_SUFFIXES = (".log", ".tmp", ".partial")
SUBSCRIPTION_FIELDS = ("id", "kind", "name", "category", "url", "source_type", "auto_check", "skip_shorts",
                       "created_at", "last_checked_at")
_CHUNK = 1 << 20
_cache_lock = threading.Lock()


def _root() -> str:
    root = vault_root(current_app.config["SPARK_DATA_ROOT"])
    if not os.path.isdir(root):
        raise ApiError(503, "public_unavailable", "公共库还没建好")
    return root


def _skipped(name: str) -> bool:
    return name.startswith(".") or name.lower().endswith(SKIP_SUFFIXES)


def _open_regular(full: str):
    """只读打开一个普通文件，不跟随最后一级的符号链接。不是普通文件或打不开，返回 None。"""
    try:
        fd = os.open(full, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))   # FIFO 不卡住
    except OSError:
        return None
    try:
        st = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        return None
    return os.fdopen(fd, "rb"), st


def _real_ok(root: str, full: str) -> bool:
    """解开符号链接以后的真实位置也要符合规则：不在点开头的文件夹里、不是点开头或 .tmp 这类文件。
    挡住库内的 x.md -> .git/config、x.md -> sub/job.tmp。"""
    rel = os.path.relpath(full, os.path.realpath(root)).replace(os.sep, "/")
    try:
        sandbox.check_relative(rel)
    except ApiError:
        return False
    return not _skipped(rel.rsplit("/", 1)[-1])


def _blob_sha(f, size: int) -> str:
    h = hashlib.sha1()
    h.update(b"blob %d\0" % size)
    for chunk in iter(lambda: f.read(_CHUNK), b""):
        h.update(chunk)
    return h.hexdigest()


def list_files(root: str, cache: dict) -> list[dict]:
    """公共库里能下载的文件：[{"path", "sha", "size"}]，按路径排序。不进点开头的文件夹，不跟随文件夹的符号链接。"""
    out = []
    seen = set()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in filenames:
            if _skipped(name):
                continue
            rel = os.path.relpath(os.path.join(dirpath, name), root).replace(os.sep, "/")
            try:
                full = sandbox.resolve(root, rel)
            except ApiError:
                continue                                   # 指向库外的符号链接等：不列
            if not _real_ok(root, full):
                continue
            opened = _open_regular(full)
            if opened is None:
                continue
            f, st = opened
            with f:
                key = f"{st.st_size}:{st.st_mtime_ns}:{st.st_ino}"
                with _cache_lock:
                    hit = cache.get(rel)
                sha = hit[1] if hit and hit[0] == key else _blob_sha(f, st.st_size)
            with _cache_lock:
                cache[rel] = (key, sha)
            seen.add(rel)
            out.append({"path": rel, "sha": sha, "size": st.st_size})
    with _cache_lock:
        for rel in list(cache):
            if rel not in seen:
                del cache[rel]
    out.sort(key=lambda x: x["path"])
    return out


def _hidden() -> set[str]:
    """管理员隐藏的广场剪藏副本（v0.3 第 c 批）：清单不列、下载回 404。unhide 后恢复。"""
    from cloud.api.app import db
    from cloud.public import square_clips
    return square_clips.hidden_paths(db())


def _is_hidden(root: str, rel: str, full: str) -> bool:
    hidden = _hidden()
    real = os.path.relpath(full, os.path.realpath(root)).replace(os.sep, "/")
    return rel in hidden or real in hidden


@bp.route("/tree", methods=["GET"], provide_automatic_options=False)
def tree():
    hidden = _hidden()
    files = [f for f in list_files(_root(), current_app.extensions["spark_sha_cache"]) if f["path"] not in hidden]
    return jsonify({"files": files, "count": len(files)})


@bp.route("/file", methods=["GET"], provide_automatic_options=False)
def get_file():
    values = request.args.getlist("path")
    if len(values) != 1:
        raise ApiError(400, "bad_path", "要给一个 path 参数")
    rel = values[0]
    root = _root()
    full = sandbox.resolve(root, rel)
    if _skipped(rel.rsplit("/", 1)[-1]) or not _real_ok(root, full) or _is_hidden(root, rel, full):
        raise ApiError(404, "not_found", "没有这个文件")
    opened = _open_regular(full)
    if opened is None:
        raise ApiError(404, "not_found", "没有这个文件")
    f, st = opened
    name = rel.rsplit("/", 1)[-1]
    mimetype, attachment = filetypes.download_type(name)
    resp = send_file(f, mimetype=mimetype, conditional=False, etag=False, max_age=0)
    if attachment:
        resp.headers["Content-Disposition"] = "attachment"
    resp.content_length = st.st_size
    return resp


def _subscription(item: dict) -> dict:
    return {k: item[k] for k in SUBSCRIPTION_FIELDS if k in item}


@bp.route("/subscriptions", methods=["GET"], provide_automatic_options=False)
def subscriptions():
    path = subscriptions_path(current_app.config["SPARK_DATA_ROOT"])
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        data = []
    except (OSError, ValueError):
        raise ApiError(503, "subscriptions_unavailable", "公共订阅列表读不出来") from None
    if not isinstance(data, list):
        raise ApiError(503, "subscriptions_unavailable", "公共订阅列表读不出来")
    items = [_subscription(x) for x in data if isinstance(x, dict)]
    return jsonify({"subscriptions": items, "count": len(items)})
