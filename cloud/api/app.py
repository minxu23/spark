"""Spark Server 接口进程的 Flask 应用（云端第 1 步方案 5.1–5.3 节；约定见 docs/cloud-api.md）。

create_app(data_root, domain) 做出应用。每个请求按这个顺序检查：
1. Host 必须是对外域名或旧域名（别名），不对回 400（不看路径）；
2. 网址参数里带 token、access_token，回 400（令牌只能放在 Authorization 头里）；
3. 路径不在 5.2 节的清单里回 404，方法不对回 405；
4. 除了 /health、/auth/register、/auth/login、/auth/password/forgot、/auth/password/reset，一律要有效的 Bearer 令牌，没有回 401。
   默认拒绝：以后新加的接口不在 PUBLIC_ENDPOINTS 里就自动要登录。
5. 请求体上限按接口分：登录后的 PUT /private/file 放大到私有区三类上限里最大的（默认 PDF 的 50 MB；
   按扩展名的上限由 cloud/api/private.py 在收请求体之前查），
   登录后的广场剪藏两条按 SQUARE_CLIP_BODY_MAX（正文 13 MB、图片 20 MB），
   别的接口一律 MAX_BODY_BYTES（64 KB）。超了回 413。

所有错误都是 {"error": {"code", "message"}}（core/api_v1/errors）。消息里不带路径、令牌、异常原文。
响应头：nosniff、no-referrer、Cache-Control: no-store、CSP（core/web_guard.build_csp，接口只回数据，全关）。
日志：每个请求一行「方法 路径 状态 来源」。路径不带网址参数；不记请求体、请求头。出错只记异常的类名。
数据库：每个请求开自己的连接（cloud/db/connection 的规矩：连接不跨线程），请求结束关掉。
"""

from __future__ import annotations

import logging
import sqlite3
import time

from flask import Flask, current_app, g, jsonify, request
from werkzeug.exceptions import HTTPException

from core import web_guard
from core.api_v1.errors import ApiError, error_response, for_http_status, from_api_error
from cloud.accounts import sessions, store
from cloud.api import guard
from cloud.db.connection import connect, db_path
from cloud.private import files as private_files

PREFIX = "/api/v1"
SERVER_NAME = "Spark Server"
SERVER_VERSION = "0.1.0"
FORMAT_VERSION = 1
# 接口兼容版本：GET /health 回 {"ok": true, "api": <它>}。接口有不兼容的改动时才加 1；不放提交号或别的版本字符串。只在这里定义。
API_COMPAT_VERSION = 1
MAX_BODY_BYTES = 64 * 1024

# 不登录也能用的接口（endpoint 名）。别的全要令牌。
# 注销中的账号能用的接口（v0.7 批 7c）：账号信息、导出、取消注销、退出、会话信息。其余一律 403 account_closing
CLOSING_ALLOWED = frozenset({"closing.get_account", "export.download", "closing.cancel_closing",
                             "auth.logout", "auth.session"})
PUBLIC_ENDPOINTS = frozenset({"health", "auth.register", "auth.login", "auth.forgot_password",
                              "auth.reset_password"})
# 请求体上限放大到私有区单个文件上限的唯一一条（cloud/api/private.PUT_ENDPOINT）
PRIVATE_PUT_ENDPOINT = "private.put_file"
# 广场剪藏（cloud/api/square_clips.py）：建草稿的正文、传图片。endpoint 名 → 请求体上限（字节）
FETCH_BODY_MAX = {"fetch.result": 2 * 1024 * 1024 + 1}     # v0.6 批 6d：补取回来的字幕（最多 2 MiB，多 1 字节好让接口自己报「太大」）
SQUARE_CLIP_BODY_MAX = {"square_clips.create": 13 * 1024 * 1024, "square_clips.put_image": 20 * 1024 * 1024}

CSP = web_guard.build_csp({
    "default-src": "'none'", "script-src": None, "style-src": None, "img-src": None, "connect-src": None,
    "form-action": "'none'", "sandbox": "",
})

log = logging.getLogger("cloud.api")


def _printable(text: str) -> str:
    """日志里的控制字符换成 \\xNN，免得路径里的换行伪造出一行假日志。"""
    return "".join(c if c.isprintable() else f"\\x{ord(c):02x}" for c in text)


def db() -> sqlite3.Connection:
    """这个请求的数据库连接（第一次用时打开，请求结束时关掉）。"""
    conn = g.get("conn")
    if conn is None:
        conn = g.conn = connect(db_path(current_app.config["SPARK_DATA_ROOT"]))
    return conn


def create_app(data_root: str, domain: str, *, aliases=(), source_limiter: guard.SourceLimiter | None = None,
               auth_gate: guard.AuthGate | None = None,
               private_limits: private_files.Limits | None = None,
               private_write_gate: guard.AuthGate | None = None,
               private_read_gate: guard.AuthGate | None = None,
               private_big_gate: guard.AuthGate | None = None,
               mail_enabled: bool = False) -> Flask:
    """data_root：数据根目录（库已经建好、迁移已经跑过）。domain：对外域名。
    private_limits：私有区的总量上限、三类单个文件上限、条目数上限（cloud/config.load_private 换算来的）；
    不给用默认的 2048 MB、.md 8 MB、图片 20 MB、PDF 50 MB、50000 个。
    private_big_gate：PUT /private/file 大文件（大于 8 MB，边收边写）的并发闸门（测试用；默认同时 2 个）。private_write_gate：PUT /private/file 写盘的并发闸门（测试用；默认同时 4 个）。
    private_read_gate：PUT /private/file 读请求体的并发闸门（测试用；默认同时 8 个）。
    aliases：旧域名，Host 检查也认。mail_enabled：cloud.json 的 mail.enabled（cloud/config.load_mail_file）。假时忘记密码的两个接口回 503。"""
    if not data_root or not domain:
        raise ValueError("要给数据根目录和对外域名")
    app = Flask(__name__, static_folder=None)
    app.config.update(
        MAX_CONTENT_LENGTH=MAX_BODY_BYTES,
        SPARK_DATA_ROOT=data_root,
        SPARK_DOMAIN=domain.lower(),
        SPARK_DOMAIN_ALIASES=tuple(a.lower() for a in aliases),
        PROPAGATE_EXCEPTIONS=False,
        TRAP_HTTP_EXCEPTIONS=False,
        SPARK_MAIL_ENABLED=bool(mail_enabled),
    )
    app.url_map.merge_slashes = False          # 「//api/v1/info」不跳转（308），按不认识的路径回 404
    app.json.ensure_ascii = False
    app.json.sort_keys = False
    app.extensions["spark_source_limiter"] = source_limiter or guard.SourceLimiter()
    app.extensions["spark_auth_gate"] = auth_gate or guard.AuthGate()
    app.extensions["spark_sha_cache"] = {}
    app.extensions["spark_private_limits"] = private_limits or private_files.Limits()
    app.extensions["spark_private_caches"] = private_files.CacheRegistry()   # 一个账号一份（方案 5.2 节第 4 条）
    app.extensions["spark_private_ensured"] = set()                          # 本进程里已经建过库骨架的账号
    app.extensions["spark_private_write_gate"] = private_write_gate or guard.AuthGate(guard.MAX_PRIVATE_WRITES_IN_FLIGHT)
    app.extensions["spark_private_read_gate"] = (private_read_gate
                                                 or guard.AuthGate(guard.MAX_PRIVATE_BODY_READS_IN_FLIGHT))
    app.extensions["spark_private_big_gate"] = (private_big_gate
                                                or guard.AuthGate(guard.MAX_PRIVATE_BIG_UPLOADS_IN_FLIGHT))

    @app.before_request
    def _check():
        g.source = guard.client_ip(request.remote_addr, request.headers.get("X-Forwarded-For"))
        if not guard.host_ok(request.headers.get("Host"), app.config["SPARK_DOMAIN"],
                             app.config["SPARK_DOMAIN_ALIASES"]):
            return error_response(400, "bad_host", "请求的域名不对")
        if guard.token_in_query(request.args):
            return error_response(400, "token_in_url", "令牌只能放在 Authorization 头里，不能放在网址里")
        if request.routing_exception is not None:
            return None                                    # 交给 404 / 405
        if request.endpoint in PUBLIC_ENDPOINTS:
            return None
        token = guard.bearer_token(request.headers.get("Authorization"))
        session = sessions.validate(db(), token) if token else None
        if session is not None and session.role not in store.APP_ROLES:   # 管理员不用接口令牌（editor 算普通用户）；set-role 已作废会话，这里兜底
            session = None
        if session is None:
            return error_response(401, "unauthorized", "需要有效的令牌", {"WWW-Authenticate": "Bearer"})
        g.session = session
        if request.endpoint not in CLOSING_ALLOWED:
            from cloud.accounts import closing       # v0.7 批 7c：注销中的账号只能用白名单里的接口（新接口默认拒绝）
            row = db().execute("SELECT closing_at FROM accounts WHERE id = ?", (session.account_id,)).fetchone()
            if row is not None and row["closing_at"] is not None:
                day = time.strftime("%Y-%m-%d", time.gmtime(int(row["closing_at"]) + closing.CLOSING_DAYS * closing.DAY))
                return error_response(403, "account_closing",
                                      f"账号将于 {day} 清除，可以导出数据或取消注销")
        if request.endpoint == PRIVATE_PUT_ENDPOINT:      # 只有明确列出的接口在登录后放大请求体上限
            request.max_content_length = app.extensions["spark_private_limits"].max_upload_bytes
        elif request.endpoint == workbench.TRANSCRIBE_ENDPOINT:
            request.max_content_length = audio.MAX_REQUEST_BYTES
        elif request.endpoint in FETCH_BODY_MAX:
            request.max_content_length = FETCH_BODY_MAX[request.endpoint]
        elif request.endpoint in SQUARE_CLIP_BODY_MAX:    # v0.3 第 c 批：剪藏正文、剪藏图片
            request.max_content_length = SQUARE_CLIP_BODY_MAX[request.endpoint]
        return None

    @app.after_request
    def _headers(resp):
        resp.headers["Content-Security-Policy"] = CSP
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        log.info("%s %s %s %s", _printable(request.method), _printable(request.path), resp.status_code,
                 g.get("source", "unknown"))
        return resp

    @app.teardown_request
    def _close(_exc):
        conn = g.pop("conn", None)
        if conn is not None:
            conn.close()

    @app.errorhandler(ApiError)
    def _api_error(e: ApiError):
        return from_api_error(e)

    @app.errorhandler(Exception)
    def _any_error(e: Exception):
        if isinstance(e, HTTPException):
            code, message = for_http_status(e.code or 500)
            if e.code == 404:
                message = "没有这个接口"
            return error_response(e.code or 500, code, message)
        if isinstance(e, sqlite3.OperationalError):
            log.warning("数据库忙：%s", type(e).__name__)
            return error_response(503, "busy", "服务忙，请稍后再试", {"Retry-After": "5"})
        log.error("请求出错：%s", type(e).__name__)     # 只记类名：异常原文可能带路径
        return error_response(500, "internal_error", "服务端出错")

    def health():
        return jsonify({"ok": True, "api": API_COMPAT_VERSION})

    def info():
        return jsonify({"server": SERVER_NAME, "version": SERVER_VERSION, "format_version": FORMAT_VERSION})

    app.add_url_rule(f"{PREFIX}/health", "health", health, methods=["GET"], provide_automatic_options=False)
    app.add_url_rule(f"{PREFIX}/info", "info", info, methods=["GET"], provide_automatic_options=False)

    from cloud.api import auth, public
    app.register_blueprint(auth.bp, url_prefix=f"{PREFIX}/auth")
    app.register_blueprint(public.bp, url_prefix=f"{PREFIX}/public")
    from cloud.api import catalog
    app.register_blueprint(catalog.bp, url_prefix=PREFIX)        # 第 2 步第 3 批：/catalog、/follows、/latest
    from cloud.api import account, square
    app.register_blueprint(account.bp, url_prefix=f"{PREFIX}/account")   # v0.3 第 b 批：昵称
    app.register_blueprint(square.bp, url_prefix=PREFIX)                 # v0.3 第 b 批：/recommend、/recommendations、/square
    from cloud.api import square_clips
    app.register_blueprint(square_clips.bp, url_prefix=PREFIX)           # v0.3 第 c 批：/square/clips
    if {square_clips.CREATE_ENDPOINT: square_clips.CREATE_BODY_MAX,
            square_clips.IMAGE_ENDPOINT: square_clips.IMAGE_BODY_MAX} != SQUARE_CLIP_BODY_MAX:
        raise RuntimeError("广场剪藏的 endpoint 名或请求体上限对不上")
    from cloud.api import suggestions
    app.register_blueprint(suggestions.bp, url_prefix=PREFIX)            # v0.6 批 6a：/suggestions
    from cloud.api import fetch
    app.register_blueprint(fetch.bp, url_prefix=PREFIX)                  # v0.6 批 6d：/fetch/claim、/fetch/<id>/result、/fetch/<id>/fail
    from cloud.api import public_notes
    app.register_blueprint(public_notes.bp, url_prefix=PREFIX)           # v0.7 批 7a：/public-notes、/account/social
    from cloud.api import personal_sync
    app.register_blueprint(personal_sync.bp, url_prefix=PREFIX)          # v0.8 批 8a：/follows/tree
    from cloud.api import closing as closing_api
    app.register_blueprint(closing_api.bp, url_prefix=PREFIX)            # v0.7 批 7c：/account、/account/closing
    from cloud.api import export as export_api
    app.register_blueprint(export_api.bp, url_prefix=PREFIX)             # v0.7 批 7b：/account/export
    from cloud.api import private, reading, workbench
    from cloud.private import audio, report_jobs
    app.extensions["spark_report_cipher"] = report_jobs.load_cipher()
    app.register_blueprint(workbench.bp, url_prefix=f"{PREFIX}/workbench")
    app.register_blueprint(reading.bp, url_prefix=f"{PREFIX}/reading")
    app.register_blueprint(private.bp, url_prefix=f"{PREFIX}/private")   # 第 2 步第 4 批：私有区
    if private.PUT_ENDPOINT != PRIVATE_PUT_ENDPOINT:
        raise RuntimeError("PUT /private/file 的 endpoint 名对不上，请求体上限会放大错接口")
    return app
