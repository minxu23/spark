"""/api/v1/public-notes：公共文章上的划线、批注、读后感，和「N 人划过」（v0.7 批 7a，docs/云端规格/v0.7-社交与数据主权.md）。

- GET    /public-notes?path=      一篇文章的社交信息：人数区间、我的笔记、别人公开的批注和读后感
- POST   /public-notes            {path, kind, quote?, before?, text?} → 201
- PUT    /public-notes/<id>       {text?, visibility?}
- DELETE /public-notes/<id>
- GET    /public-notes/mine       我所有的笔记，分页（?before=游标）
- PUT    /account/social          {count_highlights: bool}

文章不在、被隐藏、不是 .md 一律 404。别人的笔记、不存在的 id 一律 404。
对外永远没有账号 id、邮箱；别人的划线不出现，只有人数。
"""

from __future__ import annotations

from flask import Blueprint, g, jsonify, request

from cloud.accounts import public_notes as notes
from cloud.accounts import ratelimit
from cloud.api import public as public_api
from cloud.api.app import db
from cloud.api.auth import _rate_limited
from core.api_v1 import sandbox
from core.api_v1.errors import ApiError

bp = Blueprint("public_notes", __name__)

MAX_DOC_BYTES = 4 * 1024 * 1024
WRITES_PER_MINUTE = 60
NOT_FOUND = "没有这篇文章"


def _error(e: notes.NoteError) -> ApiError:
    return ApiError(e.status, e.code, e.message)


def _document(path) -> tuple[str, str, str]:
    """公共文章的 (路径, blob sha, 正文)。"""
    if not isinstance(path, str) or not path or len(path) > 1024 or not path.lower().endswith(".md"):
        raise ApiError(404, "not_found", NOT_FOUND)
    root = public_api._root()
    full = sandbox.resolve(root, path)
    name = path.rsplit("/", 1)[-1]
    if public_api._skipped(name) or not public_api._real_ok(root, full) or public_api._is_hidden(root, path, full):
        raise ApiError(404, "not_found", NOT_FOUND)
    opened = public_api._open_regular(full)
    if opened is None:
        raise ApiError(404, "not_found", NOT_FOUND)
    f, st = opened
    with f:
        if st.st_size > MAX_DOC_BYTES:
            raise ApiError(409, "document_too_large", "这篇文章太大，不能划线")
        sha = public_api._blob_sha(f, st.st_size)
        f.seek(0)
        raw = f.read(st.st_size)
    try:
        return path, sha, raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ApiError(409, "bad_text_encoding", "这篇文章不是 UTF-8 文本") from None


def _write_slot() -> None:
    try:
        ratelimit.reserve(db(), ratelimit.key("public-notes", g.session.account_id, ""), limit=WRITES_PER_MINUTE, window=60)
    except ratelimit.RateLimited as e:
        raise _rate_limited(e.retry_after) from None


def _json() -> dict:
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError(400, "bad_request", "请求体要是 JSON 对象")
    return data


@bp.route("/public-notes", methods=["GET"], provide_automatic_options=False)
def get_notes():
    values = request.args.getlist("path")
    if len(values) != 1:
        raise ApiError(400, "bad_request", "要给一个 path 参数")
    path, sha, md = _document(values[0])
    return jsonify(notes.view(db(), g.session.account_id, path, sha, md))


@bp.route("/public-notes", methods=["POST"], provide_automatic_options=False)
def post_note():
    data = _json()
    path, sha, md = _document(data.get("path"))
    _write_slot()
    try:
        out = notes.create(db(), g.session.account_id, path, sha, md, data.get("kind"), quote=data.get("quote"),
                           before=data.get("before") or "", text=data.get("text"))
    except notes.NoteError as e:
        raise _error(e) from None
    resp = jsonify(out)
    resp.status_code = 201
    return resp


@bp.route("/public-notes/mine", methods=["GET"], provide_automatic_options=False)
def mine():
    try:
        return jsonify(notes.mine_page(db(), g.session.account_id, request.args.get("before") or None))
    except notes.NoteError as e:
        raise _error(e) from None


@bp.route("/public-notes/highlights", methods=["PUT"], provide_automatic_options=False)
def put_highlights():
    """个人版连接（v0.8 8a）：整篇替换这个账号在这篇文章上的划线。只动划线，不动批注和读后感。"""
    data = _json()
    path, sha, md = _document(data.get("path"))
    _write_slot()
    try:
        return jsonify(notes.replace_highlights(db(), g.session.account_id, path, sha, md, data.get("highlights")))
    except notes.NoteError as e:
        raise _error(e) from None


@bp.route("/public-notes/<note_id>", methods=["PUT"], provide_automatic_options=False)
def put_note(note_id: str):
    data = _json()
    _write_slot()
    try:
        return jsonify(notes.update(db(), g.session.account_id, note_id, text=data.get("text"),
                                    visibility=data.get("visibility")))
    except notes.NoteError as e:
        raise _error(e) from None


@bp.route("/public-notes/<note_id>", methods=["DELETE"], provide_automatic_options=False)
def delete_note(note_id: str):
    _write_slot()
    try:
        notes.delete(db(), g.session.account_id, note_id)
    except notes.NoteError as e:
        raise _error(e) from None
    return "", 204


@bp.route("/account/social", methods=["GET"], provide_automatic_options=False)
def get_social():
    return jsonify({"count_highlights": notes.counting(db(), g.session.account_id)})


@bp.route("/account/social", methods=["PUT"], provide_automatic_options=False)
def put_social():
    data = _json()
    value = data.get("count_highlights")
    if not isinstance(value, bool):
        raise ApiError(400, "bad_request", "count_highlights 要是 true 或 false")
    notes.set_counting(db(), g.session.account_id, value)
    return jsonify({"count_highlights": value})
