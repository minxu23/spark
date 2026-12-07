"""/api/v1/square/clips：把本地剪藏推荐进广场（Spark Cloud v0.3 第 c 批；temp/cloud-分类订阅和广场-spec.md 4.3 节）。

三步，都要登录，账号一律取自令牌：
- POST /square/clips {markdown, note, images: [{name, sha256, size}]} → {id, path, need, existing}
- PUT  /square/clips/<id>/images/<name>（图片原始字节）→ {name, sha256}
- POST /square/clips/<id>/publish → {path, rec_count}
规则、存放、锁见 cloud/public/square_clips.py。

限速：建草稿时占一次推荐名额（跟 POST /recommend 共用 recommend.limit_key，24 小时 20 次）。一次剪藏推荐只占这一次：
publish 不再占。建草稿被拒（400、403、409、413、429）的退回名额；建好了没发布的草稿不退（算一次尝试）。
每个账号同时最多 3 个没发布的草稿（429 too_many_drafts）。
同一账号、同一原链接已有没过期的草稿时复用它（v0.3.1）：回同一个 id，不占新名额、不算 429；名额满了也照样复用。建草稿和传图都过读请求体的闸门（spark_private_read_gate）。
没昵称 403 nickname_required，不占名额。
请求体上限：POST /square/clips 放大到 CREATE_BODY_MAX（正文 2 MB，JSON 转义后可能变大几倍，解出来再按 2 MB 比），
PUT 图片放大到 20 MB；都在登录检查之后才放大（cloud/api/app.py）。
"""

from __future__ import annotations

import os
import re
import sqlite3
from typing import Optional

from flask import Blueprint, current_app, g, jsonify, request

from core import clips as core_clips
from core.api_v1.errors import ApiError, error_response
from cloud.accounts import recommend
from cloud.accounts.ratelimit import RateLimited
from cloud.api.app import db
from cloud.api.auth import _body, _rate_limited
from cloud.api.catalog import public_items
from cloud.public import square_clips as store
from cloud.public.library import locate as locate_library

bp = Blueprint("square_clips", __name__)

CREATE_ENDPOINT = "square_clips.create"
IMAGE_ENDPOINT = "square_clips.put_image"
CREATE_BODY_MAX = 13 * store.MB
IMAGE_BODY_MAX = store.MAX_IMAGE
HEAD_BYTES = 16 * 1024
_URL_LINE = re.compile(r"^- 原文链接：(\S+)\s*$", re.M)


@bp.app_errorhandler(store.ClipError)
def _clip_error(e: store.ClipError):
    body = {"error": {"code": e.code, "message": e.message}}
    if e.need is not None:
        body["need"] = e.need
    resp = jsonify(body)
    resp.status_code = e.status
    return resp


@bp.app_errorhandler(store.LockTimeout)
def _busy(_e):
    return error_response(503, "busy", "服务忙，请稍后再试", {"Retry-After": "5"})


def _lib():
    return locate_library(current_app.config["SPARK_DATA_ROOT"])


def _link_in(full: str) -> str:
    """公共文章文件的原链接：文件头 url，没有看「- 原文链接：」一行。读不出来回空串。"""
    try:
        with open(full, "rb") as f:
            head = f.read(HEAD_BYTES).decode("utf-8", "ignore")
    except OSError:
        return ""
    url = core_clips.frontmatter(head).get("url") or ""
    if not url:
        m = _URL_LINE.search(head)
        url = m.group(1) if m else ""
    return url if isinstance(url, str) else ""


def _lookup(conn: sqlite3.Connection):
    """{link_identity: path}：在目录里的订阅里带原链接的条目。按 (修改时刻, 大小) 缓存每个文件读出来的链接。"""
    vault = _lib().vault_root
    cache = current_app.extensions.setdefault("spark_square_links", {})
    table: dict[str, str] = {}
    for path in sorted(public_items(conn)):
        full = os.path.join(vault, *path.split("/"))
        try:
            st = os.stat(full)
        except OSError:
            continue
        stamp = (st.st_mtime_ns, st.st_size)
        hit = cache.get(path)
        if hit is None or hit[0] != stamp:
            url = _link_in(full)
            hit = (stamp, core_clips.link_identity(url) if url else "")
            cache[path] = hit
        if hit[1] and hit[1] not in table:
            table[hit[1]] = path
    return table.get


def _nickname_or_403(conn: sqlite3.Connection, me: str) -> None:
    row = conn.execute("SELECT nickname FROM accounts WHERE id = ?", (me,)).fetchone()
    if row is None or row["nickname"] is None:
        raise ApiError(403, "nickname_required", "先在设置里填昵称，再推荐")


@bp.route("/square/clips", methods=["POST"], provide_automatic_options=False)
def create():
    read_gate = current_app.extensions["spark_private_read_gate"]     # 请求体最大 13 MB：跟传图共用读请求体的闸门
    if not read_gate.try_enter():
        raise ApiError(503, "busy", "同时在传的文件太多，请稍后再试", {"Retry-After": "2"})
    try:
        request.get_data(cache=True, parse_form_data=False)
    finally:
        read_gate.leave()
    body = _body("markdown", optional=("note",))
    images = (request.get_json(silent=True) or {}).get("images")
    conn = db()
    me = g.session.account_id
    _nickname_or_403(conn, me)
    try:
        note = recommend.clean_note(body["note"])
    except ValueError as e:
        raise ApiError(400, "bad_note", str(e)) from None
    try:
        slot = recommend.reserve(conn, me)
    except RateLimited as e:
        # 名额满了：重试同一篇（复用本人的草稿）照样放行，不新建
        out = store.create_draft(conn, _lib(), me, body["markdown"], note, images, _lookup(conn), reuse_only=True)
        if out is None:
            raise _rate_limited(e.retry_after) from None
        out.pop("reused", None)
        return jsonify(out)
    try:
        out = store.create_draft(conn, _lib(), me, body["markdown"], note, images, _lookup(conn))
    except BaseException:
        recommend.release_slot(conn, slot)
        raise
    if out.pop("reused", False):        # 复用草稿是同一次尝试的重试：不占新名额
        recommend.release_slot(conn, slot)
    return jsonify(out)


@bp.route("/square/clips/<draft_id>/images/<name>", methods=["PUT"], provide_automatic_options=False)
def put_image(draft_id: str, name: str):
    read_gate = current_app.extensions["spark_private_read_gate"]
    if not read_gate.try_enter():
        raise ApiError(503, "busy", "同时在传的文件太多，请稍后再试", {"Retry-After": "2"})
    try:
        data = request.get_data(cache=False, parse_form_data=False)
    finally:
        read_gate.leave()
    return jsonify(store.put_image(db(), _lib(), g.session.account_id, draft_id, name, data))


@bp.route("/square/clips/<draft_id>/publish", methods=["POST"], provide_automatic_options=False)
def publish(draft_id: str):
    conn = db()
    me = g.session.account_id
    _nickname_or_403(conn, me)
    return jsonify(store.publish(conn, _lib(), me, draft_id, _lookup(conn)))


def post_on_clip(conn: sqlite3.Connection, path: str, note: str) -> bool:
    """POST /recommend 推荐广场里的剪藏副本（cloud/api/square.py 调）。"""
    return store.post_on_clip(conn, _lib(), g.session.account_id, path, note)


def after_withdraw(conn: sqlite3.Connection, path: str) -> Optional[bool]:
    """DELETE /recommend 撤回以后调（cloud/api/square.py）：剪藏的最后一个推荐人撤回，副本进 public/trash/。"""
    return store.after_withdraw(conn, _lib(), path)
