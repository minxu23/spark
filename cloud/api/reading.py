"""Account-scoped reading lists for public and private Markdown documents."""

import re

from flask import Blueprint, g, jsonify, request

from cloud.api.app import db
from cloud.private import reading
from core.api_v1 import sandbox
from core.api_v1.errors import ApiError

bp = Blueprint("reading", __name__)
_SHA = re.compile(r"[0-9a-f]{40}")


def _document(scope, path):
    if scope not in reading.SCOPES or not isinstance(path, str) or not path.lower().endswith(".md"):
        raise ApiError(400, "bad_request", "请选择一篇笔记")
    if len(path.encode("utf-8", errors="replace")) > 2048 or not path.isprintable():
        raise ApiError(400, "bad_path", "笔记路径不合规")
    sandbox.check_relative(path)


@bp.route("/flags", methods=["GET"], provide_automatic_options=False)
def flags():
    flag, scope, path = (request.args.get(name) for name in ("flag", "scope", "path"))
    account_id = g.session.account_id
    if flag in reading.FLAGS and scope is None and path is None:
        return jsonify({"entries": reading.list_items(db(), account_id, flag)})
    if flag is not None:
        raise ApiError(400, "bad_request", "请选择一个阅读列表")
    _document(scope, path)
    return jsonify(reading.document(db(), account_id, scope, path))


@bp.route("/flags", methods=["PUT"], provide_automatic_options=False)
def update_flag():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError(400, "bad_request", "请求体要是 JSON 对象")
    scope, path = data.get("scope"), data.get("path")
    _document(scope, path)
    flag, enabled, title = data.get("flag"), data.get("enabled"), data.get("title")
    if flag not in reading.FLAGS or not isinstance(enabled, bool):
        raise ApiError(400, "bad_request", "请选择阅读标记")
    if not isinstance(title, str) or len(title) > 200 or not title.isprintable():
        raise ApiError(400, "bad_request", "笔记标题不合规")
    try:
        return jsonify(reading.set_flag(db(), g.session.account_id, scope, path, flag, title, enabled))
    except reading.Full:
        raise ApiError(409, "reading_list_full", f"此列表已达到 {reading.MAX_FLAGS} 条上限") from None


def _jotting_text(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ApiError(409, "bad_text_encoding", "这条笔记不是 UTF-8 文本") from None


def _jotting_path(path):
    from core import jottings
    if not jottings.is_path(path):
        raise ApiError(400, "bad_path", "请选择一条随手记")


@bp.route("/jottings", methods=["GET"], provide_automatic_options=False)
def read_jotting():
    from cloud.api.private import private_root
    from cloud.private import files
    from core import jottings

    path = request.args.get("path")
    _jotting_path(path)
    pv, cache = private_root()
    raw, sha = files.read(pv, cache, path)
    text = _jotting_text(raw)
    return jsonify({"title": jottings.parse(text, path.rsplit("/", 1)[-1])["title"],
                    "body": jottings.editable_body(text), "sha": sha})


@bp.route("/jottings", methods=["POST", "PUT"], provide_automatic_options=False)
def save_jotting():
    from datetime import datetime, timezone
    from unicodedata import normalize

    from cloud.accounts.common import new_id
    from cloud.api.private import limits, private_root
    from cloud.private import files
    from core import jottings

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError(400, "bad_request", "请求体要是 JSON 对象")
    title, body = data.get("title"), data.get("body")
    if not isinstance(title, str) or not isinstance(body, str) or len(title) > jottings.MAX_TITLE:
        raise ApiError(400, "bad_request", "请输入有效的标题和正文")
    body = jottings.normalize_body(body)
    if not body and not title.strip():
        raise ApiError(400, "bad_request", "请至少填写标题或正文")

    pv, cache = private_root()
    current = datetime.now(timezone.utc)
    creating = request.method == "POST"
    if creating:
        stem = jottings.file_name(normalize("NFC", jottings.title_of(title, body)[:32]), current)[:-3]
        path = f"{jottings.DIR}/{stem}-{new_id()[:10]}.md"
        content = jottings.render(title, body, current)
        base = None
    else:
        path, base = data.get("path"), data.get("sha")
        _jotting_path(path)
        if not isinstance(base, str) or not _SHA.fullmatch(base):
            raise ApiError(400, "bad_request", "请先重新打开随手记")
        raw, actual = files.read(pv, cache, path)
        if actual != base:
            raise files.PreconditionFailed(actual)
        content = jottings.updated(_jotting_text(raw), title, body, current)

    try:
        encoded = content.encode("utf-8")
        path.encode("utf-8")
    except UnicodeEncodeError:
        raise ApiError(400, "bad_text_encoding", "标题和正文需要是有效的 UTF-8 文本") from None
    result = files.write(pv, cache, path, encoded,
                         if_none_match=creating, if_match=base, limits=limits())
    return jsonify(result), 201 if creating else 200



@bp.route("/annotations", methods=["GET", "PUT"], provide_automatic_options=False)
def annotations():
    from cloud.api.private import limits, private_root
    from cloud.private import files
    from core import annotations as notes

    data = request.get_json(silent=True) if request.method == "PUT" else None
    if request.method == "PUT" and not isinstance(data, dict):
        raise ApiError(400, "bad_request", "请选择要更新的读后感")
    path = data.get("path") if data is not None else request.args.get("path")
    _document("private", path)
    pv, cache = private_root()
    raw, sha = files.read(pv, cache, path)
    text = _jotting_text(raw)
    if data is not None:
        expected, body = data.get("sha"), data.get("reflection")
        if not isinstance(expected, str) or not _SHA.fullmatch(expected):
            raise ApiError(400, "bad_request", "请重新打开这篇笔记")
        if expected != sha:
            raise files.PreconditionFailed(sha)
        if not isinstance(body, str) or len(body) > 6000:
            raise ApiError(400, "bad_request", "读后感最多 6000 字")
        text = notes.with_reflection(text, body)
        try:
            encoded = text.encode("utf-8")
        except UnicodeEncodeError:
            raise ApiError(400, "bad_text_encoding", "读后感需要是有效的 UTF-8 文本") from None
        sha = files.write(pv, cache, path, encoded, if_match=sha, limits=limits())["sha"]
    note = notes.reading_note(text)
    items = [{"section": item["section"][:120], "mark": item["mark"][:1000],
              "notes": [entry[:1000] for entry in item["notes"][:20]]} for item in note["items"][:60]]
    return jsonify({"sha": sha, "reflection": note["reflection"][:6000], "items": items,
                    "loose": [item[:1000] for item in note["loose"][:40]]})
