"""/api/v1/recommend、/recommendations、/square：推荐公共条目和广场（Spark Cloud v0.3 第 b 批）。

都要登录（app.py 默认拒绝）。账号一律取自令牌。

可推荐的 path：出现在某个「在目录里」的订阅里的条目主文件（cloud/api/catalog.public_items），
或广场里已经 active 的剪藏副本（square_items；第 c 批写入，这一批只读）。别的一律 404 not_found
「没有这个条目」，不区分文件不在、不是条目、私有库的路径。检查只在公共库里做，不碰私有库。

POST /recommend {path, note}：先查没昵称（403 nickname_required，不占名额），再查附言（400 bad_note）、
  path（404），然后占一次限速名额（每账号滚动 24 小时 20 次，键 recommend_key，剪藏推荐共用）；
  之后被 409（recommend_hidden、too_many_recommendations）拒绝的退回名额。
DELETE /recommend?path=：撤回自己的推荐，没推荐过也成功，只动自己的行。不计数。
  返回的 count：条目还可推荐时是显示的推荐人数，不可推荐了（订阅拿掉等）是 0。
GET /recommendations?path=：一个条目的全部显示的推荐（最多 200），只有昵称、附言、时刻、是不是本人。
GET /square?cursor=：按最近一次推荐的时刻从新到旧，每页 50。游标是上一页最后一条的 (last_at, path)。
  翻页期间有新推荐的条目会移到最前面，这一轮翻页可能漏掉它；客户端按 path 去重，下次从头取时补上。

昵称之外不回任何别人的信息（邮箱、账号 id）。路径和附言不进访问日志（日志不记网址参数和请求体）。
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import sqlite3
from typing import Optional

from flask import Blueprint, current_app, g, jsonify, request

from core.api_v1.errors import ApiError
from cloud.accounts import recommend
from cloud.accounts.ratelimit import RateLimited
from cloud.api.app import db
from cloud.api.auth import _body, _rate_limited
from cloud.api.catalog import _fetchable, public_items
from cloud.public.library import locate as locate_library

bp = Blueprint("square", __name__)

PAGE_SIZE = 50
MAX_PATH = 1024
MAX_CURSOR = 512
NOT_FOUND = "没有这个条目"


def _clip_items(conn: sqlite3.Connection, paths: list[str]) -> dict[str, dict]:
    """广场里已经 active 的剪藏副本：{path: 条目}。第 c 批把剪藏写进 square_items，这里就会出现；
    这一批表是空的。文件在公共库里要能按 /public/file 的规则下载，否则不算。"""
    out: dict[str, dict] = {}
    if not paths:
        return out
    vault = locate_library(current_app.config["SPARK_DATA_ROOT"]).vault_root
    for i in range(0, len(paths), 400):
        chunk = paths[i:i + 400]
        marks = ",".join("?" * len(chunk))
        for r in conn.execute(f"SELECT path, kind, title, source, date FROM square_items"
                              f" WHERE status = 'active' AND path IN ({marks})", chunk):
            if _fetchable(vault, r["path"]):
                out[r["path"]] = {"kind": r["kind"], "title": r["title"], "source": r["source"], "date": r["date"],
                                  "sub_id": "", "sub_name": ""}
    return out


def _lookup(conn: sqlite3.Connection, path) -> Optional[dict]:
    """可推荐的条目的信息；不可推荐返回 None。"""
    if not isinstance(path, str) or not path or len(path) > MAX_PATH or "\x00" in path:
        return None
    meta = public_items(conn).get(path)
    if meta is not None:
        return meta
    return _clip_items(conn, [path]).get(path)


def _target(conn: sqlite3.Connection, path) -> dict:
    """可推荐的条目的信息；不可推荐一律 404。"""
    meta = _lookup(conn, path)
    if meta is None:
        raise ApiError(404, "not_found", NOT_FOUND)
    return meta


def _one_path() -> str:
    values = request.args.getlist("path")
    if len(values) != 1:
        raise ApiError(400, "bad_request", "要给一个 path 参数")
    return values[0]


@bp.route("/recommend", methods=["POST"], provide_automatic_options=False)
def post_recommend():
    body = _body("path", optional=("note",))
    conn = db()
    me = g.session.account_id
    nick = conn.execute("SELECT nickname FROM accounts WHERE id = ?", (me,)).fetchone()
    if nick is None or nick["nickname"] is None:
        raise ApiError(403, "nickname_required", "先在设置里填昵称，再推荐")
    try:
        note = recommend.clean_note(body["note"])
    except ValueError as e:
        raise ApiError(400, "bad_note", str(e)) from None
    path = body["path"]
    _target(conn, path)
    try:
        slot = recommend.reserve(conn, me)
    except RateLimited as e:
        raise _rate_limited(e.retry_after) from None
    try:
        from cloud.api import square_clips
        if square_clips.store.is_clip_path(conn, path):
            # 第 c 批：广场里的剪藏副本在广场锁里查它还是 active 再记（不是就 409 recommend_hidden）。
            # 只认 active/hidden 的行：落到已有文章的草稿行（draft/removed）不算，见 is_clip_path
            created = square_clips.post_on_clip(conn, path, note)
        else:
            created = recommend.post(conn, me, path, note)
    except recommend.NicknameRequired:
        recommend.release_slot(conn, slot)
        raise ApiError(403, "nickname_required", "先在设置里填昵称，再推荐") from None
    except recommend.Hidden:
        recommend.release_slot(conn, slot)
        raise ApiError(409, "recommend_hidden", "这条推荐被管理员下架了") from None
    except recommend.TooMany:
        recommend.release_slot(conn, slot)
        raise ApiError(409, "too_many_recommendations", "推荐太多了，先撤回一些") from None
    except BaseException:
        recommend.release_slot(conn, slot)
        raise
    count = recommend.counts(conn, [path])[path]
    return jsonify({"path": path, "recommended": True, "created": created, "note": note, "count": count})


@bp.route("/recommend", methods=["DELETE"], provide_automatic_options=False)
def delete_recommend():
    path = _one_path()
    conn = db()
    recommend.withdraw(conn, g.session.account_id, path)
    from cloud.api import square_clips          # 第 c 批：剪藏的最后一个推荐人撤回，副本移进 public/trash/
    square_clips.after_withdraw(conn, path)
    # 不再可推荐的条目（订阅拿掉了等）广场不显示：count 回 0，跟 /square、/latest 一致
    count = recommend.counts(conn, [path]).get(path, 0) if _lookup(conn, path) is not None else 0
    return jsonify({"path": path, "recommended": False, "count": count})


@bp.route("/recommendations", methods=["GET"], provide_automatic_options=False)
def get_recommendations():
    path = _one_path()
    conn = db()
    _target(conn, path)
    total, items = recommend.listing(conn, path, g.session.account_id)
    return jsonify({"path": path, "count": total, "items": items})


# ---------------------------------------------------------------- 广场

def _encode_cursor(last_at: int, path: str) -> str:
    raw = json.dumps([last_at, path], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(text: str) -> tuple[int, str]:
    bad = ApiError(400, "bad_cursor", "cursor 写法不对：要原样带回上一页的 next_cursor")
    if not text or len(text) > MAX_CURSOR or not re.fullmatch(r"[A-Za-z0-9_-]+", text):
        raise bad
    try:
        value = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError, RecursionError):
        raise bad from None
    if (not isinstance(value, list) or len(value) != 2 or not isinstance(value[0], int)
            or isinstance(value[0], bool) or not isinstance(value[1], str) or not value[1]):
        raise bad
    return value[0], value[1]


@bp.route("/square", methods=["GET"], provide_automatic_options=False)
def get_square():
    values = request.args.getlist("cursor")
    if len(values) > 1:
        raise ApiError(400, "bad_request", "cursor 只能给一个")
    cursor = _decode_cursor(values[0]) if values and values[0] != "" else None
    conn = db()
    groups = recommend.visible_groups(conn)
    meta = public_items(conn)
    unknown = [p for p, _, _ in groups if p not in meta]
    clips = _clip_items(conn, unknown)               # 第 c 批：广场里的剪藏；这一批没有
    ordered = sorted(((last, p, n) for p, last, n in groups if p in meta or p in clips), reverse=True)
    if cursor is not None:
        ordered = [x for x in ordered if (x[0], x[1]) < cursor]
    page = ordered[:PAGE_SIZE]
    more = len(ordered) > PAGE_SIZE
    paths = [p for _, p, _ in page]
    who = recommend.recommenders(conn, paths)
    items = []
    for last, p, n in page:
        m = meta.get(p) or clips[p]
        items.append({"path": p, "kind": m["kind"], "title": m["title"], "source": m.get("source", ""),
                      "date": m["date"], "sub_name": m.get("sub_name", ""), "rec_count": n,
                      "recommenders": who[p], "last_at": last})
    nxt = _encode_cursor(page[-1][0], page[-1][1]) if more else None
    return jsonify({"items": items, "next_cursor": nxt})
