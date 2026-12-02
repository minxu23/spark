"""/api/v1/ 的 WSGI 应用（决定 8，D1）。

一份代码，按入口做出两个 Flask 应用：
- create_app("local")：挂在本机入口（127.0.0.1:8760）的 /api/v1 下。
  防护是现有的本机来源检查（core/web_guard.rejection），不要求令牌。
  理由：浏览器给图片、页面跳转带不了 Authorization 头；本机入口只监听 127.0.0.1。
- create_app("device")：设备入口（局域网、TLS）上唯一的应用。每个请求都要带对的令牌。

每个请求按这个顺序检查：
1. 入口防护（本机：来源检查；设备：令牌）；
2. 版本协商（X-Spark-Client-Version）；
3. 写请求的 Idempotency-Key。
所有错误都是 {"error": {"code", "message"}}。
"""

from __future__ import annotations

import hashlib
import logging

from flask import Flask, current_app, g, jsonify, request
from werkzeug.exceptions import HTTPException

from core import web_guard
from core.api_v1 import credentials, library, tasks
from core.api_v1 import sync as sync_api
from core.api_v1.errors import ApiError, error_response, for_http_status, from_api_error
from core.api_v1 import idempotency
from core.api_v1.idempotency import IdempotencyStore, valid_key

LOCAL = "local"
DEVICE = "device"

SERVER_NAME = "Spark"
SERVER_VERSION = "0.1.0"
# 接口格式版本：接口的请求或返回有不兼容的改动时加 1
FORMAT_VERSION = 1
# 写请求要求的最低客户端版本：低于它的写请求回 409
MIN_CLIENT_VERSION = 1

CLIENT_VERSION_HEADER = "X-Spark-Client-Version"
FORMAT_VERSION_HEADER = "X-Spark-Format-Version"
IDEMPOTENCY_HEADER = "Idempotency-Key"
REPLAYED_HEADER = "Idempotency-Replayed"

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# 整个应用的请求体上限：所有接口里最大的合法请求体（论文 PDF 50 MB，core/sources.PDF_MAX_BYTES）再留 1 MB。
# werkzeug 按它拦 Content-Length 和分块传输；各接口另有自己更小的上限
MAX_CONTENT_LENGTH = 51 * 1024 * 1024
# 幂等指纹要读整个请求体的写请求（接口函数没设 idempotency_body = False 的）：读之前先看 Content-Length，
# 超过就 413。接口函数可以用 max_body 属性另定
SMALL_BODY_MAX = 1024 * 1024
# 暂时性的结果：跟 5xx 一样不记，删掉登记，客户端可以用同一个键重试
TRANSIENT_STATUSES = {408, 409, 423, 425, 429}
# 重放时带回去的响应头；别的（Date、Content-Length 等）由服务器重新生成
_REPLAY_HEADERS = {"content-type", "location"}

log = logging.getLogger(__name__)


def _client_version() -> int | None:
    raw = request.headers.get(CLIENT_VERSION_HEADER)
    if raw is None:
        return None
    raw = raw.strip()
    if not raw.isdigit() or len(raw) > 9:
        raise ApiError(400, "bad_client_version", f"{CLIENT_VERSION_HEADER} 应该是一个正整数")
    return int(raw)


def _check_version() -> None:
    version = _client_version()
    if request.method not in WRITE_METHODS:
        return
    if version is None or version < MIN_CLIENT_VERSION:
        raise ApiError(409, "client_too_old",
                       "客户端版本太旧，不能修改数据。请先升级 App，再重试。")


def _check_token() -> None:
    auth = request.headers.get("Authorization", "")
    scheme, _, token = auth.partition(" ")
    if scheme.lower() != "bearer" or not credentials.token_matches(token.strip()):
        raise ApiError(401, "unauthorized", "需要有效的令牌", {"WWW-Authenticate": 'Bearer realm="spark"'})


def _check_local_origin() -> None:
    rejected = web_guard.rejection()
    if rejected is not None:
        resp, status = rejected
        message = (resp.get_json(silent=True) or {}).get("error") or "不允许这个请求"
        raise ApiError(status, "forbidden_origin", message)


def _fingerprint(view=None) -> str:
    """请求的指纹：方法、路径和查询、请求体。
    接口函数可以带两个属性（core/api_v1/sync.py 用）：
    - idempotency_headers：这几个请求头也算进指纹（If-Match 这类改变语义的头）；
    - idempotency_body = False：不读请求体（大文件流式上传），由 idempotency_headers 里客户端给的内容哈希代替。"""
    h = hashlib.sha256()
    h.update(request.method.encode())
    h.update(b"\0")
    h.update(request.full_path.encode("utf-8", "surrogateescape"))
    for name in getattr(view, "idempotency_headers", ()):
        h.update(b"\0")
        h.update(name.lower().encode())
        h.update(b"=")
        h.update(request.headers.get(name, "").encode("utf-8", "surrogateescape"))
    if getattr(view, "idempotency_body", True):
        h.update(b"\0")
        h.update(request.get_data(cache=True))
    return h.hexdigest()


def _check_small_body(limit: int) -> None:
    """算指纹前看请求体多大：只看请求头，不读请求体。"""
    length = request.content_length
    if length is None and request.headers.get("Transfer-Encoding"):
        raise ApiError(411, "length_required", "要带 Content-Length")
    if length is not None and length > limit:
        raise ApiError(413, "payload_too_large", f"请求体超过 {max(limit // 1024, 1)}KB 上限")


def _begin_idempotent(store: IdempotencyStore):
    """写请求：没带键 400；重复的键按状态处理。返回要直接回给客户端的响应，或 None 表示照常执行。"""
    if request.method not in WRITE_METHODS:
        return None
    key = request.headers.get(IDEMPOTENCY_HEADER)
    if key is None:
        raise ApiError(400, "idempotency_key_required", f"写请求要带 {IDEMPOTENCY_HEADER} 头")
    if not valid_key(key):
        raise ApiError(400, "bad_idempotency_key", f"{IDEMPOTENCY_HEADER} 应该是 1 到 200 个可见 ASCII 字符")
    view = current_app.view_functions.get(request.endpoint)
    if getattr(view, "idempotency_body", True):
        _check_small_body(getattr(view, "max_body", SMALL_BODY_MAX))
    fp = _fingerprint(view)
    state, entry = store.begin(key, fp)
    if state == "new":
        g.idem = (key, fp)
        return None
    if state == "mismatch":
        raise ApiError(422, "idempotency_key_reused", "这个幂等键已经用在另一个请求上了，请换一个键")
    if state == "pending":
        raise ApiError(409, "idempotency_in_progress", "同一个请求还在执行，请稍后再查")
    resp = Flask.response_class(entry.body, status=entry.status)
    for k, v in entry.headers:
        resp.headers[k] = v
    resp.headers[REPLAYED_HEADER] = "true"
    return resp


def create_app(entry: str, *, idempotency_store: IdempotencyStore | None = None) -> Flask:
    if entry not in (LOCAL, DEVICE):
        raise ValueError(f"不认识的入口：{entry}")
    app = Flask(f"spark_api_v1_{entry}", static_folder=None)
    app.config["SPARK_ENTRY"] = entry
    app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH
    # 不传就落盘：$SPARK_HOME/api-idempotency.sqlite3，按入口分开（E2，见 core/api_v1/idempotency.py）
    store = idempotency_store or IdempotencyStore(path=idempotency.default_path(), scope=entry)
    app.extensions["spark_idempotency"] = store

    @app.before_request
    def _guard():
        if entry == LOCAL:
            _check_local_origin()
        else:
            _check_token()
        _check_version()
        return _begin_idempotent(store)

    @app.after_request
    def _finish(resp):
        idem = g.pop("idem", None)
        if idem is not None:
            key, fp = idem
            # 接口可以改判（core/api_v1/sync.py）：
            # - g.idem_final：这个 409 是确定的结果（同步冲突已经存了冲突副本），照常记，重放不再执行；
            # - g.idem_transient：这个 4xx 是传输出错（请求体没传完、内容哈希对不上），不记，同一个键可以重试
            final = g.pop("idem_final", False)
            transient = g.pop("idem_transient", False)
            if (not transient and resp.status_code < 500
                    and (resp.status_code not in TRANSIENT_STATUSES or final)
                    and not resp.is_streamed):
                headers = [(k, v) for k, v in resp.headers.items() if k.lower() in _REPLAY_HEADERS]
                store.finish(key, fp, resp.status_code, headers, resp.get_data())
            else:
                store.abandon(key, fp)
        resp.headers[FORMAT_VERSION_HEADER] = str(FORMAT_VERSION)
        resp.headers.setdefault("Cache-Control", "no-store")
        resp.headers["Content-Security-Policy"] = web_guard.build_csp()
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

    @app.teardown_request
    def _cleanup(_exc):
        # after_request 没跑到（例如响应生成时抛错）：登记还在执行中，删掉让客户端能重试
        idem = g.pop("idem", None)
        if idem is not None:
            store.abandon(*idem)

    @app.errorhandler(ApiError)
    def _api_error(e: ApiError):
        return from_api_error(e)

    @app.errorhandler(HTTPException)
    def _http_error(e: HTTPException):
        code, message = for_http_status(e.code or 500)
        return error_response(e.code or 500, code, message)

    @app.errorhandler(Exception)
    def _unexpected(e: Exception):
        log.exception("api/v1 未处理的异常：%s %s", request.method, request.path)
        return error_response(500, "internal_error", "服务端出错")

    @app.get("/health")
    def health():
        return jsonify({"ok": True})

    @app.get("/info")
    def info():
        return jsonify({
            "server": SERVER_NAME,
            "server_version": SERVER_VERSION,
            "format_version": FORMAT_VERSION,
            "min_client_version": MIN_CLIENT_VERSION,
            "entry": entry,
        })

    tasks.register(app)   # 任务接口（D2）
    library.register(app)   # D4：订阅、标签、相关推荐（只读）
    sync_api.register(app)   # D3：同步接口

    return app
