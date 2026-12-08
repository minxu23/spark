"""/api/v1/catalog、/follows、/latest：公共目录、关注、我的最新（云端第 2 步方案 3.1–3.3 节、2.5 节）。

都要登录（app.py 默认拒绝）。账号一律取自令牌 g.session.account_id：路径、网址参数、请求体、请求头里
都没有「账号」这个参数，这里也不读。

公共目录（GET /catalog）：
- 「在目录里」= public_catalog 里是 active，而且 subscriptions.json 里也有它。两边由 catalog.reconcile 对齐；
  对齐之前 JSON 里新加的不显示，JSON 里已经没有、表里还是 active 的当作已拿掉。
- 列出在目录里的全部订阅，再加上我正关注着、已经拿掉的（removed: true）。按表里的先后（added_at、id）排。
- 字段：subscriptions.json 里白名单的字段（同 cloud/api/public.SUBSCRIPTION_FIELDS，不回 folder、output_dir），
  加表里的 description、is_default，加本人的 following、removed。已拿掉的只有表里存的 id、name、kind。
- 不回关注人数。

关注：
- PUT /follows/<sub_id>：订阅要在目录里，否则 404（不存在和已拿掉一样）。重复调结果一样。
- DELETE /follows/<sub_id>：没关注过也回成功。重复调结果一样。
- 两个写接口不接幂等记录：操作本身幂等。

我的最新（GET /latest?before=&limit=）：
- 范围：本人正关注着的订阅（含已拿掉的：旧内容还看得到）。每条带 scope: "public"。
- 条目用 core/catalog.scan 从订阅文件夹的处理记录推导，只取 items（处理记录里成功、文件在的行），
  不取散文档、未归档。path 是这一条的主文件（小结、整理稿、文字记录、文章、英文整理稿里第一个在的），
  相对公共库根目录。只回按 GET /public/file 的规则能下载的 path（同一套沙箱和过滤）。
- 订阅文件夹：subscriptions.json 里的 folder（要是绝对路径，不是就当没写）；没写的和已拿掉的（JSON 里没有了）按名字和种类用
  core/subscriptions_store.default_folder 推（已拿掉的看表里存的名字和种类；管理员改过 folder 的推不准，那时这个订阅的旧内容不出现）。
  解开符号链接以后必须在公共库的 Spark/ 下面，否则跳过。
- 处理记录读不出来、文件夹不在的订阅：跳过，别的照常返回。日志只记异常的类名。
- 顺序：按 (date, path) 从大到小。date 是 YYYY-MM-DD，没有日期的是空串，排在最后。path 全局唯一
  （两个订阅指向同一个文件夹时只留一份），所以这是全序：翻页不重不漏。
- 分页：limit 默认 50，最多 200（超了按 200）；before 是上一页返回的 next_before，原样带回。
  next_before 是这一页最后一条的 (date, path) 编成的不透明字符串；没有下一页时是 null。
- 每条带 rec_count：这一条现在显示的推荐人数（cloud/accounts/recommend），没有是 0。订阅不在目录里的条目一律 0（跟 /square 一致）。
- 缓存：按订阅文件夹缓存推导结果，键里带处理记录的 (大小, 修改时刻, inode) 和文件夹、notes/ speech/ transcripts/
  的修改时刻。这是公共数据，跟账号无关；各人的范围在取出来以后再按关注过滤。
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import stat
import threading
from typing import Optional

from flask import Blueprint, current_app, g, jsonify, request

from core import catalog as core_catalog
from core import manifest as core_manifest
from core.api_v1 import sandbox
from core.api_v1.errors import ApiError
from core.filenames import sanitize_filename
from core.subscriptions_store import default_folder

from cloud.accounts import follows, recommend
from cloud.api.app import db
from cloud.api.public import SUBSCRIPTION_FIELDS, _real_ok, _skipped
from cloud.public import catalog as public_catalog
from cloud.public import subscriptions as public_subs
from cloud.public.library import locate as locate_library

bp = Blueprint("catalog", __name__)
log = logging.getLogger("cloud.api")

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
MAX_SUB_ID = 200
MAX_CURSOR = 4096
CACHE_MAX_FOLDERS = 1024
SCOPE_PUBLIC = "public"
_DAY = re.compile(r"^([0-9]{4}-[0-9]{2}-[0-9]{2})?$")
_SUB_DIRS = (core_manifest.NOTES_DIR, core_manifest.SPEECH_DIR, core_manifest.TRANSCRIPTS_DIR)
_EPISODE_ROLES = ("note", "speech", "transcript")
_FolderItem = tuple[str, str, str, str, dict[str, str]]
_cache_lock = threading.Lock()


# ---------------------------------------------------------------- 读订阅列表和目录表

def _read_subscriptions() -> dict[str, dict]:
    """subscriptions.json 里的订阅：{id: 原样的条目}。同一个 id 只取第一条。文件不存在当作空。"""
    path = locate_library(current_app.config["SPARK_DATA_ROOT"]).subscriptions_path
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        raise ApiError(503, "subscriptions_unavailable", "公共订阅列表读不出来") from None
    if not isinstance(data, list):
        raise ApiError(503, "subscriptions_unavailable", "公共订阅列表读不出来")
    out: dict[str, dict] = {}
    for item in data:
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"] and item["id"] not in out:
            out[item["id"]] = item
    return out


def _listed(row: dict, subs: dict[str, dict]) -> bool:
    """在目录里：表里 active，JSON 里也有。"""
    return row["status"] == "active" and row["sub_id"] in subs


def _sub_id(raw: str) -> str:
    if not isinstance(raw, str) or not raw or len(raw) > MAX_SUB_ID:
        raise ApiError(404, "not_found", "没有这个订阅")
    return raw


# ---------------------------------------------------------------- 公共目录、关注

@bp.route("/catalog", methods=["GET"], provide_automatic_options=False)
def get_catalog():
    subs = _read_subscriptions()
    conn = db()
    mine = set(follows.following(conn, g.session.account_id))
    out = []
    for row in public_catalog.list_all(conn):
        listed = _listed(row, subs)
        following = row["sub_id"] in mine
        if not listed and not following:
            continue
        if listed:
            item = {k: subs[row["sub_id"]][k] for k in SUBSCRIPTION_FIELDS if k in subs[row["sub_id"]]}
            item["kind"] = public_subs.catalog_kind(subs[row["sub_id"]]) or item.get("kind", "")   # 会议、论文取 cloud_kind
        else:
            item = {"id": row["sub_id"], "kind": row["kind"], "name": row["name"]}
        item.update({"description": row["description"], "is_default": row["is_default"],
                     "following": following, "removed": not listed})
        out.append(item)
    return jsonify({"subscriptions": out, "count": len(out)})


@bp.route("/follows", methods=["GET"], provide_automatic_options=False)
def get_follows():
    ids = follows.following(db(), g.session.account_id)
    return jsonify({"follows": ids, "count": len(ids)})


@bp.route("/follows/<sub_id>", methods=["PUT"], provide_automatic_options=False)
def put_follow(sub_id: str):
    sid = _sub_id(sub_id)
    conn = db()
    row = public_catalog.get(conn, sid)
    if row is None or not _listed(row, _read_subscriptions()):
        raise ApiError(404, "not_found", "没有这个订阅")
    try:
        follows.follow(conn, g.session.account_id, sid)
    except follows.NotFollowable:
        raise ApiError(404, "not_found", "没有这个订阅") from None
    return jsonify({"sub_id": sid, "following": True})


@bp.route("/follows/<sub_id>", methods=["DELETE"], provide_automatic_options=False)
def delete_follow(sub_id: str):
    sid = _sub_id(sub_id)
    follows.unfollow(db(), g.session.account_id, sid)
    return jsonify({"sub_id": sid, "following": False})


# ---------------------------------------------------------------- 我的最新：每个订阅文件夹的条目

def _folder_of(lib, item: Optional[dict], row: dict) -> Optional[str]:
    """订阅文件夹解开符号链接以后的真实位置。不在公共库的 Spark/ 下面、不是文件夹：None。"""
    src = item if item else {"name": row["name"], "kind": row["kind"]}
    folder = src.get("folder")
    if not isinstance(folder, str) or not os.path.isabs(folder) or "\x00" in folder:
        name, kind = src.get("name"), public_subs.catalog_kind(src)
        if not isinstance(name, str) or not name.strip():
            return None
        try:
            if kind in public_subs.CLOUD_KINDS:   # 会议、论文：放在自己的文件夹下
                folder = os.path.join(lib.spark_dir, public_subs.CLOUD_KIND_FOLDERS[kind], sanitize_filename(name))
            else:
                folder = default_folder(lib.spark_dir, name, kind if kind == "podcast" else "track")
        except (OSError, ValueError):
            return None
    spark_real = os.path.realpath(lib.spark_dir)
    real = os.path.realpath(folder)
    if not real.startswith(spark_real.rstrip(os.sep) + os.sep) or not os.path.isdir(real):
        return None
    return real


def _stamp(folder: str) -> tuple:
    """缓存键：处理记录的 (大小, 修改时刻, inode)，文件夹和三个子文件夹的修改时刻。"""
    def mtime(p: str):
        try:
            return os.stat(p).st_mtime_ns
        except OSError:
            return None
    try:
        st = os.stat(core_manifest.path(folder))
        man = (st.st_size, st.st_mtime_ns, st.st_ino)
    except OSError:
        man = None
    return (man, mtime(folder), *(mtime(os.path.join(folder, d)) for d in _SUB_DIRS))


def _fetchable(vault: str, rel: str) -> bool:
    """按 GET /public/file 的规则这个路径能不能下载（同一套沙箱、过滤、普通文件）。"""
    try:
        full = sandbox.resolve(vault, rel)
    except ApiError:
        return False
    if _skipped(rel.rsplit("/", 1)[-1]) or not _real_ok(vault, full):
        return False
    try:
        return stat.S_ISREG(os.lstat(full).st_mode)
    except OSError:
        return False


def _encodable(text: str) -> bool:
    """能按 UTF-8 写出去（处理记录里孤立的代理项转义会让整个响应 500）。"""
    try:
        text.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


_FOLDER_ITEM_KINDS = {public_subs.CLOUD_KIND_FOLDERS[ck]: ik for ck, ik in public_subs.CLOUD_KIND_ITEM_KINDS.items()}


def _item_kind(base: str, scanned: str) -> str:
    """条目的种类：Spark/会议/ 下的是 meeting，Spark/论文/ 下的是 paper，别的照 core/catalog 认出来的（article、episode）。
    按文件夹认：订阅被拿掉以后旧内容仍然看得到，种类不变。base 是订阅文件夹相对公共库根目录的路径（Spark/<第一层>/<名>）。"""
    parts = base.split("/")
    return _FOLDER_ITEM_KINDS.get(parts[1], scanned) if len(parts) >= 3 and parts[0] == "Spark" else scanned


def _derive(lib, folder: str) -> list[_FolderItem]:
    """订阅条目的主文件和可读的播客稿件。路径相对公共库根目录。"""
    vault_real = os.path.realpath(lib.vault_root)
    base = os.path.relpath(folder, vault_real).replace(os.sep, "/")
    spark_real = os.path.realpath(lib.spark_dir)
    found = core_catalog.scan(folder, spark_real)
    out = []
    for it in found.items:
        main = next((it.files[r] for r in core_catalog.ROLES if r in it.files), None)
        if not main:
            continue
        rel = f"{base}/{main}"
        if not _encodable(rel) or not _fetchable(lib.vault_root, rel):
            continue
        title = it.title if _encodable(it.title) else it.title.encode("utf-8", "replace").decode("utf-8")
        kind = _item_kind(base, it.kind)
        episode_files = {}
        if kind == "episode":
            for role in _EPISODE_ROLES:
                if role not in it.files:
                    continue
                companion = f"{base}/{it.files[role]}"
                if companion == rel or (_encodable(companion) and _fetchable(lib.vault_root, companion)):
                    episode_files[role] = companion
        out.append((it.date if _DAY.match(it.date or "") else "", rel, title, kind, episode_files))
    return out


def _items_of(lib, folder: str, cache: dict) -> list[_FolderItem]:
    key = _stamp(folder)
    with _cache_lock:
        hit = cache.get(folder)
    if hit is not None and hit[0] == key:
        return hit[1]
    try:
        items = _derive(lib, folder)
    except Exception as e:      # 处理记录写坏了等：跳过这个订阅。只记类名：原文里有主机路径
        log.warning("我的最新：跳过一个订阅文件夹（%s）", type(e).__name__)
        items = []
    with _cache_lock:
        if len(cache) >= CACHE_MAX_FOLDERS and folder not in cache:
            cache.clear()
        cache[folder] = (key, items)
    return items


# ---------------------------------------------------------------- 我的最新：游标和分页

def _encode_cursor(date: str, path: str) -> str:
    raw = json.dumps([date, path], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(text: str) -> tuple[str, str]:
    bad = ApiError(400, "bad_cursor", "before 写法不对：要原样带回上一页的 next_before")
    if not text or len(text) > MAX_CURSOR or not re.fullmatch(r"[A-Za-z0-9_-]+", text):
        raise bad
    try:
        value = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError, RecursionError):
        raise bad from None
    if (not isinstance(value, list) or len(value) != 2 or not all(isinstance(v, str) for v in value)
            or not _DAY.match(value[0]) or not value[1]):
        raise bad
    return value[0], value[1]


def _one_arg(name: str) -> Optional[str]:
    values = request.args.getlist(name)
    if len(values) > 1:
        raise ApiError(400, "bad_request", f"{name} 只能给一个")
    return values[0] if values else None


def _limit() -> int:
    raw = _one_arg("limit")
    if raw is None or raw == "":
        return DEFAULT_LIMIT
    if not re.fullmatch(r"[0-9]{1,6}", raw) or int(raw) < 1:
        raise ApiError(400, "bad_request", f"limit 要是 1 到 {MAX_LIMIT} 的整数")
    return min(int(raw), MAX_LIMIT)


def _merge_items(conn, sids, subs: dict[str, dict], listed_paths: Optional[set] = None) -> dict[str, dict]:
    """这些订阅的全部条目，按 path 合并（同一个 path 只留先遇到的）：{path: 条目}。
    已拿掉的订阅（JSON 里没有）按表里的名字和种类推文件夹，旧内容照样出现。
    listed_paths：给了就把「在目录里的订阅」的条目 path 收进去（/latest 的 rec_count 只算这些）。"""
    lib = locate_library(current_app.config["SPARK_DATA_ROOT"])
    cache = current_app.extensions.setdefault("spark_latest_cache", {})
    merged: dict[str, dict] = {}
    for sid in sids:
        row = public_catalog.get(conn, sid)
        if row is None:
            continue
        item = subs.get(sid) if _listed(row, subs) else None
        folder = _folder_of(lib, item, row)
        if folder is None:
            continue
        name = item.get("name") if item and isinstance(item.get("name"), str) else row["name"]
        for date, path, title, kind, episode_files in _items_of(lib, folder, cache):
            if listed_paths is not None and item is not None:
                listed_paths.add(path)
            if path in merged:
                continue
            merged[path] = {"sub_id": sid, "sub_name": name, "kind": kind, "title": title, "date": date,
                            "path": path, "scope": SCOPE_PUBLIC}
            if len(set(episode_files.values())) > 1 and path in episode_files.values():
                merged[path]["episode_files"] = episode_files
    return merged


def public_items(conn) -> dict[str, dict]:
    """在目录里的全部订阅的条目：{path: 条目}。推荐、广场用它判断「这个 path 是不是可推荐的公共条目」：
    只有出现在某个在目录里的订阅里的主文件才算；图片、散文档、已拿掉的订阅的文件都不算。"""
    subs = _read_subscriptions()
    sids = [r["sub_id"] for r in public_catalog.list_all(conn) if _listed(r, subs)]
    return _merge_items(conn, sids, subs)


@bp.route("/latest", methods=["GET"], provide_automatic_options=False)
def latest():
    limit = _limit()
    before_raw = _one_arg("before")
    before = _decode_cursor(before_raw) if before_raw not in (None, "") else None
    conn = db()
    ids = follows.following(conn, g.session.account_id)
    if not ids:
        return jsonify({"items": [], "next_before": None})
    listed_paths: set = set()
    merged = _merge_items(conn, ids, _read_subscriptions(), listed_paths)
    ordered = sorted(merged.values(), key=lambda x: (x["date"], x["path"]), reverse=True)
    if before is not None:
        ordered = [x for x in ordered if (x["date"], x["path"]) < before]
    page = ordered[:limit]
    more = len(ordered) > limit
    nxt = _encode_cursor(page[-1]["date"], page[-1]["path"]) if more else None
    # 只加字段，不影响排序和分页。订阅不在目录里（已拿掉）的条目不可推荐、广场也不显示：rec_count 回 0，跟 /square 一致
    recs = recommend.counts(conn, [x["path"] for x in page if x["path"] in listed_paths])
    for x in page:
        x["rec_count"] = recs.get(x["path"], 0)
    return jsonify({"items": page, "next_before": nxt})
