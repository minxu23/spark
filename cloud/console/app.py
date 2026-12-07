"""管理后台的 Flask 应用（云端第 2 步方案 4.1–4.3 节。第 6 批：登录页、退出、首页；
第 7 批：邀请码、账号、公共订阅、任务四个页面，路由在各自的模块里：invites.py、accounts.py、
subscriptions.py、jobs.py，这里统一挂上；第 8 批：费用页 spend.py，首页加预算告警条）。

create_app(data_root) 做出应用。每个请求按这个顺序检查（before_request）：
1. Host 必须是回环的写法（guard.host_ok），不对回 400，不看路径。挡 DNS 重绑定。
2. 除 GET、HEAD 以外：Origin 必须跟本次请求同源，Sec-Fetch-Site 带了就必须是 same-origin，不对回 403。
3. 默认拒绝：endpoint 不在 PUBLIC_ENDPOINTS（登录页、样式表）里的，一律要有效的管理员会话
   （auth.current_admin：console 种类、有效、账号当下是 active 的 admin，每次请求查库）。
   没有的：GET、HEAD 跳到登录页（303），别的回 403。不认识的路径也一样，没登录的人看不出路由表。
4. 登录以后的 POST 要带跟会话绑定的 CSRF 令牌（guard.csrf_for），不对回 403。
   登录表单用另一个随机值（双重提交，见 guard.py）。

不认接口令牌：会话只从 Cookie spark_console 读，而且只认 kind = 'console' 的会话。
GET 不改任何管理状态（只顺延会话的到期时间、发登录页用的随机值）。

响应头：CSP 不许脚本（script-src 'none'），样式只许同源，form-action 只许同源，frame-ancestors 'none'；
Cache-Control: no-store；nosniff；no-referrer；X-Frame-Options: DENY；COOP、CORP 都是 same-origin。
模板开自动转义（.html），外来文字一律当文字输出。
日志：每个请求一行「方法 路径 状态」。不带网址参数、请求体、Cookie。出错只记异常的类名。
数据库：每个请求开自己的连接，请求结束关掉。
"""

from __future__ import annotations

import logging
import os
import sqlite3

from flask import Flask, current_app, g, make_response, redirect, render_template, request
from werkzeug.exceptions import HTTPException

from cloud.accounts import passwords
from cloud.accounts.common import now
from cloud.accounts.ratelimit import RETRY_MESSAGE
from cloud.api.guard import AuthGate, SourceLimiter
from cloud.console import accounts as accounts_pages
from cloud.console import auth, guard, web
from cloud.console import invites as invites_pages
from cloud.console import jobs as jobs_pages
from cloud.console import spend as spend_pages
from cloud.console import square as square_pages
from cloud.console import subscriptions as subscriptions_pages
from cloud.public import admin_requests

MAX_BODY_BYTES = 16 * 1024
MAX_EMAIL = 254
# 进程里的总数上限：15 分钟内登录最多这么多次，不分成败、不分邮箱。经隧道进来的来源都是 127.0.0.1，
# 按来源分没有意义；这一层挡「换着邮箱试同一个密码」。按邮箱的 5 次在 cloud/accounts/ratelimit 里算。
LOGIN_MAX_ATTEMPTS = 20
LOGIN_WINDOW_SECONDS = 15 * 60
LIMIT_KEY = "console"

PUBLIC_ENDPOINTS = frozenset({"login_form", "login_submit", "stylesheet"})

CSP = "; ".join((
    "default-src 'none'", "script-src 'none'", "style-src 'self'", "img-src 'self'", "form-action 'self'",
    "frame-ancestors 'none'", "base-uri 'none'", "object-src 'none'",
))

HERE = os.path.dirname(os.path.abspath(__file__))
STYLESHEET = os.path.join(HERE, "static", "console.css")

log = logging.getLogger("cloud.console")


def _printable(text: str) -> str:
    return "".join(c if c.isprintable() else f"\\x{ord(c):02x}" for c in text)


db = web.db


def _plain(status: int, text: str):
    resp = make_response(text + "\n", status)
    resp.mimetype = "text/plain"
    return resp


def _page(status: int, message: str):
    return make_response(render_template("error.html", status=status, message=message), status)


def _secure() -> bool:
    return request.is_secure


def _drop_session_cookie(resp):
    opts = guard.cookie_options(_secure())
    resp.delete_cookie(guard.SESSION_COOKIE, path=opts["path"], secure=opts["secure"], httponly=True,
                       samesite=opts["samesite"])
    return resp


def create_app(data_root: str, *, limiter: SourceLimiter | None = None, gate: AuthGate | None = None) -> Flask:
    """data_root：数据根目录（库已经建好、迁移已经跑过）。"""
    if not data_root:
        raise ValueError("要给数据根目录")
    app = Flask(__name__, static_folder=None, template_folder="templates")
    app.config.update(
        MAX_CONTENT_LENGTH=MAX_BODY_BYTES,
        MAX_FORM_MEMORY_SIZE=MAX_BODY_BYTES,
        SPARK_DATA_ROOT=data_root,
        PROPAGATE_EXCEPTIONS=False,
        TRAP_HTTP_EXCEPTIONS=False,
        SESSION_COOKIE_NAME="spark_console_flask_unused",   # 不用 Flask 自带的 session；名字跟我们的错开
    )
    app.jinja_env.autoescape = True
    web.install_filters(app)
    app.url_map.merge_slashes = False
    app.extensions["spark_console_limiter"] = limiter or SourceLimiter(
        max_attempts=LOGIN_MAX_ATTEMPTS, window=LOGIN_WINDOW_SECONDS)
    app.extensions["spark_console_gate"] = gate or AuthGate()
    app.extensions["spark_console_codes"] = invites_pages.OneTimeCodes()
    with open(STYLESHEET, "rb") as f:
        css_bytes = f.read()

    @app.before_request
    def _check():
        g.admin = None
        g.token = None
        if not guard.host_ok(request.headers.get("Host")):
            return _plain(400, "只接受本机地址（127.0.0.1、localhost）访问")
        if request.method not in guard.SAFE_METHODS:
            if not (guard.origin_ok(request.headers.get("Origin"), request.headers.get("Host"), _secure())
                    and guard.fetch_site_ok(request.headers.get("Sec-Fetch-Site"))):
                return _plain(403, "拒绝来自别的网页的请求")
        token = request.cookies.get(guard.SESSION_COOKIE)
        if guard.token_shape_ok(token):
            admin = auth.current_admin(db(), token)
            if admin is not None:
                g.admin, g.token = admin, token
        if request.endpoint in PUBLIC_ENDPOINTS and request.routing_exception is None:
            return None
        if g.admin is None:
            if request.method in guard.SAFE_METHODS:
                resp = redirect("/login", code=303)
            else:
                resp = _plain(403, "要先登录")
            return _drop_session_cookie(resp) if token is not None else resp
        if request.method not in guard.SAFE_METHODS:
            if not guard.same_secret(request.form.get(guard.CSRF_FIELD), guard.csrf_for(g.token)):
                return _page(403, "表单已过期，请回首页重新操作")
        return None

    @app.after_request
    def _headers(resp):
        resp.headers["Content-Security-Policy"] = CSP
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        resp.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        log.info("%s %s %s", _printable(request.method), _printable(request.path), resp.status_code)
        return resp

    @app.teardown_request
    def _close(_exc):
        conn = g.pop("conn", None)
        if conn is not None:
            conn.close()

    @app.errorhandler(Exception)
    def _any_error(e: Exception):
        if isinstance(e, HTTPException):
            code = e.code or 500
            messages = {404: "没有这个页面", 405: "不支持这种请求方法", 413: "提交的内容太大"}
            return _page(code, messages.get(code, "请求不对"))
        if isinstance(e, sqlite3.OperationalError):
            log.warning("数据库忙：%s", type(e).__name__)
            resp = _plain(503, "服务忙，请稍后再试")
            resp.headers["Retry-After"] = "5"
            return resp
        log.error("请求出错：%s", type(e).__name__)     # 只记类名：异常原文可能带路径
        return _plain(500, "服务端出错")

    # ------------------------------------------------------------ 页面

    def _common() -> dict:
        admin = g.get("admin")
        if admin is None:
            return {"admin_email": None, "csrf": ""}
        return {"admin_email": admin.email, "csrf": guard.csrf_for(g.token)}

    def _login_page(status: int, nonce: str, *, error: str = "", email: str = ""):
        resp = make_response(render_template("login.html", login_csrf=nonce, error=error, email=email,
                                             admin_email=None, csrf=""), status)
        resp.set_cookie(guard.LOGIN_COOKIE, nonce, max_age=guard.LOGIN_COOKIE_MAX_AGE,
                        **guard.cookie_options(_secure(), path=guard.LOGIN_COOKIE_PATH))
        return resp

    def index():
        conn = db()
        counts = {
            "unused_invites": conn.execute("SELECT COUNT(*) FROM invites WHERE used_at IS NULL"
                                           " AND revoked_at IS NULL AND expires_at > ?", (now(),)).fetchone()[0],
            "accounts": conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0],
            "subs": conn.execute("SELECT COUNT(*) FROM public_catalog WHERE status = 'active'").fetchone()[0],
            "open_requests": admin_requests.open_count(conn),
            "failed_jobs": conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('failed', 'interrupted')"
                                        ).fetchone()[0],
        }
        return render_template("index.html", **_common(), counts=counts, beat=jobs_pages.heartbeat(conn),
                               st=spend_pages.summary(conn), usd=spend_pages.spend_store.micros_to_usd)

    def login_form():
        if g.admin is not None:
            return redirect("/", code=303)
        current = request.cookies.get(guard.LOGIN_COOKIE)
        nonce = current if guard.token_shape_ok(current) else guard.new_login_nonce()
        return _login_page(200, nonce)

    def login_submit():
        nonce = request.cookies.get(guard.LOGIN_COOKIE)
        if not guard.token_shape_ok(nonce) or not guard.same_secret(request.form.get(guard.CSRF_FIELD), nonce):
            return _login_page(403, guard.new_login_nonce(), error="登录页已过期，请重新登录")
        email = request.form.get("email", "")
        password = request.form.get("password", "")
        shown_email = email[:MAX_EMAIL]
        if not email or not password or len(email) > MAX_EMAIL or len(password) > passwords.MAX_LENGTH:
            return _login_page(401, nonce, error=auth.LOGIN_FAILED_MESSAGE, email=shown_email)
        gate = current_app.extensions["spark_console_gate"]
        if not gate.try_enter():
            resp = _plain(503, "服务忙，请稍后再试")
            resp.headers["Retry-After"] = "2"
            return resp
        try:
            wait = current_app.extensions["spark_console_limiter"].hit(LIMIT_KEY)
            if wait is not None:
                resp = _login_page(429, nonce, error=RETRY_MESSAGE, email=shown_email)
                resp.headers["Retry-After"] = str(wait)
                return resp
            try:
                _aid, issued = auth.login(db(), email, password, source=request.remote_addr or "")
            except auth.RateLimited as e:
                resp = _login_page(429, nonce, error=RETRY_MESSAGE, email=shown_email)
                resp.headers["Retry-After"] = str(e.retry_after)
                return resp
            except auth.LoginFailed:
                return _login_page(401, nonce, error=auth.LOGIN_FAILED_MESSAGE, email=shown_email)
        finally:
            gate.leave()
        if g.admin is not None:                 # 已登录时再登录：旧会话作废，只留新的
            auth.logout(db(), g.admin)
        resp = redirect("/", code=303)
        resp.set_cookie(guard.SESSION_COOKIE, issued.token, **guard.cookie_options(_secure()))
        opts = guard.cookie_options(_secure(), path=guard.LOGIN_COOKIE_PATH)
        resp.delete_cookie(guard.LOGIN_COOKIE, path=opts["path"], secure=opts["secure"], httponly=True,
                           samesite=opts["samesite"])
        return resp

    def logout():
        auth.logout(db(), g.admin)
        return _drop_session_cookie(redirect("/login", code=303))

    def stylesheet():
        resp = make_response(css_bytes)
        resp.mimetype = "text/css"
        return resp

    rules = [
        ("/", "index", index, ["GET"]),
        ("/login", "login_form", login_form, ["GET"]),
        ("/login", "login_submit", login_submit, ["POST"]),
        ("/logout", "logout", logout, ["POST"]),
        ("/static/console.css", "stylesheet", stylesheet, ["GET"]),
    ]
    for module in (invites_pages, accounts_pages, subscriptions_pages, jobs_pages, spend_pages, square_pages):
        rules += module.ROUTES
    for rule, endpoint, view, methods in rules:
        app.add_url_rule(rule, endpoint, view, methods=methods, provide_automatic_options=False)
    return app
