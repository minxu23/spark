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
Cache-Control: no-store；nosniff；Referrer-Policy: same-origin；X-Frame-Options: DENY；COOP、CORP 都是 same-origin。
模板开自动转义（.html），外来文字一律当文字输出。
公网模式（v0.3 第 d 批，方案 6a）：Caddy 把 https://<域名>/admin/* 转到这里，并覆盖请求头 X-Spark-Via: public
（开关 SPARK_CONSOLE_PUBLIC=1 在 /etc/spark/site.env；没开时 Caddy 没有这条规则，/admin/ 回 404）。
- 带了 X-Spark-Via（不管什么值，空值也算）就是公网模式：宁可收紧，不会放宽。WSGI 外层 _public_wsgi 只放行 /admin/ 开头的
  路径，去掉前缀交给 Flask；别的路径直接 404。
- Host 要是站点设置里的主域名或旧域名（public_hosts）；没配就一律 400。Origin 要是 https://<Host>；Cookie 加 Secure、Path=/admin。
- 白名单（LIMITED_ENDPOINTS，只放行列出的，不是黑名单）：登录、退出、样式表、首页（跳到订阅页）、订阅（列出、加、
  拿掉、立刻检查、默认关注、简介）、广场审核、任务（只读）、费用（只读）。别的 endpoint、不认识的路径、方法不对：
  一律 404，登没登录都一样。
- 两种管理员（方案 6a.6）：admin 经隧道全开；editor 经隧道也只有 LIMITED_ENDPOINTS（多余的 404）；公网上两种都受限。
- 登录要邮箱、密码、6 位动态码（auth.login_public）。只认公网登录发的会话；隧道发的会话在公网上无效，反过来也一样。
- 进程里的总数上限另用一个键（LIMIT_KEY_PUBLIC），公网上的尝试不占隧道登录的名额。
- 每个改动的审计详情带 via=public 和来源 IP（web.audit_note）。

日志：每个请求一行「方法 路径 状态」。不带网址参数、请求体、Cookie。出错只记异常的类名。
数据库：每个请求开自己的连接，请求结束关掉。
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time

from flask import Flask, current_app, g, make_response, redirect, render_template, request
from werkzeug.exceptions import HTTPException

from cloud.accounts import passwords
from cloud.accounts.common import now
from cloud.accounts.ratelimit import RETRY_MESSAGE
from cloud.accounts import totp
from cloud.api import guard as api_guard
from cloud.api.guard import AuthGate, SourceLimiter
from cloud.console import accounts as accounts_pages
from cloud.console import auth, guard, web
from cloud.console import invites as invites_pages
from cloud.console import jobs as jobs_pages
from cloud.console import spend as spend_pages
from cloud.console import square as square_pages
from cloud.console import fetch as fetch_pages
from cloud.console import closing as closing_pages
from cloud.console import suggestions as suggestions_pages
from cloud.console import subscriptions as subscriptions_pages
from cloud.public import admin_requests

MAX_BODY_BYTES = 16 * 1024
MAX_EMAIL = 254
# 进程里的总数上限：15 分钟内登录最多这么多次，不分成败、不分邮箱。经隧道进来的来源都是 127.0.0.1，
# 按来源分没有意义；这一层挡「换着邮箱试同一个密码」。按邮箱的 5 次在 cloud/accounts/ratelimit 里算。
LOGIN_MAX_ATTEMPTS = 20
LOGIN_WINDOW_SECONDS = 15 * 60
LIMIT_KEY = "console"
LIMIT_KEY_PUBLIC = "console-public"
# 进程里的总数上限满了：每个来源 IP 在一个窗口里只写一条审计（step=throttled），审计表不会被刷满。最多记这么多个来源。
THROTTLE_AUDIT_MAX_SOURCES = 1024
# 公网登录按来源 IP 的上限（审查 12-07）：先查它，再查进程里的总数上限，一个 IP 用不完大家共用的那 20 次。
# 都只在内存里：spark-console 重启就清零。
PUBLIC_IP_MAX_ATTEMPTS = 10
PUBLIC_IP_WINDOW_SECONDS = 15 * 60
MAX_CODE = 16

PUBLIC_ENDPOINTS = frozenset({"login_form", "login_submit", "stylesheet"})
# 受限白名单：方案 6a.6 表里 editor 那一列（方案 6a.1 的订阅、任务、只读费用，加广场审核）。只有这一份，两处共用：
# - 公网模式（不管是 admin 还是 editor 登录）；
# - 隧道里的 editor。
# 只放行列出的 endpoint（不是黑名单）：新加的页面默认不在里面，受限的人访问是 404。
LIMITED_ENDPOINTS = frozenset({
    "index", "login_form", "login_submit", "logout", "stylesheet",
    "subscriptions_list", "subscriptions_add", "subscriptions_remove", "subscriptions_check",
    "subscriptions_default", "subscriptions_description",
    "square_list", "square_hide", "square_unhide", "recommend_hide", "recommend_unhide",
    "jobs_list", "spend_page",
})
PUBLIC_MODE_ENDPOINTS = LIMITED_ENDPOINTS
FULL_ROLE = "admin"           # 只有这个角色、经隧道来，才不受限（别的一律受限：fail closed）
VIA_ENV = "HTTP_X_SPARK_VIA"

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
    """公网模式下浏览器到 Caddy 是 HTTPS（Caddy 到这里是本机 HTTP），按 HTTPS 算。"""
    return web.is_public() or request.is_secure


def _drop_session_cookie(resp):
    opts = guard.cookie_options(_secure(), path=web.root() or "/")
    resp.delete_cookie(guard.SESSION_COOKIE, path=opts["path"], secure=opts["secure"], httponly=True,
                       samesite=opts["samesite"])
    return resp


def _not_found(start_response):
    body = "没有这个页面\n".encode("utf-8")
    start_response("404 NOT FOUND", [("Content-Type", "text/plain; charset=utf-8"),
                                     ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                                     ("X-Content-Type-Options", "nosniff")])
    return [body]


def _public_wsgi(inner):
    """WSGI 外层：带 X-Spark-Via 的请求是公网模式。路径要是 /admin/ 开头，去掉 /admin 交给 Flask；不是就 404。
    不带这个头的：照旧（隧道），并且把公网标记清掉（标记只由这里写）。"""
    prefix = web.PUBLIC_PREFIX

    def app(environ, start_response):
        environ.pop(web.PUBLIC_ENV_KEY, None)
        if VIA_ENV in environ:
            path = environ.get("PATH_INFO", "")
            if not path.startswith(prefix + "/") or environ.get("SCRIPT_NAME", ""):
                return _not_found(start_response)
            environ["SCRIPT_NAME"] = prefix
            environ["PATH_INFO"] = path[len(prefix):]
            environ[web.PUBLIC_ENV_KEY] = True
        return inner(environ, start_response)
    return app


def create_app(data_root: str, *, limiter: SourceLimiter | None = None, gate: AuthGate | None = None,
               public_hosts: tuple = (), totp_key: bytes | None = None,
               ip_limiter: SourceLimiter | None = None) -> Flask:
    """data_root：数据根目录（库已经建好、迁移已经跑过）。
    public_hosts：公网模式认的 Host（主域名、旧域名）；空的话公网请求一律 400。
    totp_key：两步验证密钥的加密钥匙（32 字节）；None 时公网登录一律失败（隧道不受影响）。"""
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
    app.extensions["spark_console_totp_key"] = totp_key
    app.extensions["spark_console_ip_limiter"] = ip_limiter or SourceLimiter(
        max_attempts=PUBLIC_IP_MAX_ATTEMPTS, window=PUBLIC_IP_WINDOW_SECONDS)
    throttle_seen: dict[str, float] = {}
    throttle_lock = threading.Lock()

    def _throttle_audit_due(ip: str) -> bool:
        """这个来源在本窗口里还没写过 throttled 审计：记下并返回 True。"""
        t = time.monotonic()
        with throttle_lock:
            for k in [k for k, v in throttle_seen.items() if v <= t - LOGIN_WINDOW_SECONDS]:
                del throttle_seen[k]
            if ip in throttle_seen or len(throttle_seen) >= THROTTLE_AUDIT_MAX_SOURCES:
                return False
            throttle_seen[ip] = t
            return True
    hosts = tuple(h for h in (public_hosts or ()) if isinstance(h, str) and h)
    app.wsgi_app = _public_wsgi(app.wsgi_app)
    with open(STYLESHEET, "rb") as f:
        css_bytes = f.read()

    @app.before_request
    def _check():
        g.admin = None
        g.token = None
        g.limited = True
        public = web.is_public()
        if public:
            if not hosts or not api_guard.host_ok(request.headers.get("Host"), hosts[0], hosts[1:]):
                return _plain(400, "域名不对")
            if request.routing_exception is not None or request.endpoint not in LIMITED_ENDPOINTS:
                return _page(404, "没有这个页面")
        elif not guard.host_ok(request.headers.get("Host")):
            return _plain(400, "只接受本机地址（127.0.0.1、localhost）访问")
        if request.method not in guard.SAFE_METHODS:
            origin_good = (guard.public_origin_ok(request.headers.get("Origin"), request.headers.get("Host")) if public
                           else guard.origin_ok(request.headers.get("Origin"), request.headers.get("Host"), _secure()))
            if not (origin_good and guard.fetch_site_ok(request.headers.get("Sec-Fetch-Site"))):
                return _plain(403, "拒绝来自别的网页的请求")
        token = request.cookies.get(guard.SESSION_COOKIE)
        if guard.token_shape_ok(token):
            admin = auth.current_admin(db(), token, public=public)
            if admin is not None:
                g.admin, g.token = admin, token
        g.limited = public or g.admin is None or g.admin.role != FULL_ROLE
        if g.admin is not None and g.limited and (request.routing_exception is not None
                                                   or request.endpoint not in LIMITED_ENDPOINTS):
            return _page(404, "没有这个页面")         # 隧道里的 editor：白名单以外一律 404
        if request.endpoint in PUBLIC_ENDPOINTS and request.routing_exception is None:
            return None
        if g.admin is None:
            if request.method in guard.SAFE_METHODS:
                resp = redirect(web.to("/login"), code=303)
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
        # 普通表单提交需要保留同源 Origin，才能通过来源校验。
        resp.headers["Referrer-Policy"] = "same-origin"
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

    def _login_cookie_path() -> str:
        return web.to(guard.LOGIN_COOKIE_PATH)

    def _login_page(status: int, nonce: str, *, error: str = "", email: str = ""):
        resp = make_response(render_template("login.html", login_csrf=nonce, error=error, email=email,
                                             admin_email=None, csrf=""), status)
        resp.set_cookie(guard.LOGIN_COOKIE, nonce, max_age=guard.LOGIN_COOKIE_MAX_AGE,
                        **guard.cookie_options(_secure(), path=_login_cookie_path()))
        return resp

    def index():
        if g.limited:                           # 受限（公网、editor）没有首页的账号、邀请码统计：直接去订阅页
            return redirect(web.to("/subscriptions"), code=303)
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
            return redirect(web.to("/"), code=303)
        current = request.cookies.get(guard.LOGIN_COOKIE)
        nonce = current if guard.token_shape_ok(current) else guard.new_login_nonce()
        return _login_page(200, nonce)

    def login_submit():
        nonce = request.cookies.get(guard.LOGIN_COOKIE)
        if not guard.token_shape_ok(nonce) or not guard.same_secret(request.form.get(guard.CSRF_FIELD), nonce):
            return _login_page(403, guard.new_login_nonce(), error="登录页已过期，请重新登录")
        if web.is_public():
            return _login_public(nonce)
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
        return _logged_in(issued)

    def _logged_in(issued):
        if g.admin is not None:                 # 已登录时再登录：旧会话作废，只留新的
            auth.logout(db(), g.admin, note=web.audit_note())   # 公网模式带 via=public 和来源 IP
        resp = redirect(web.to("/"), code=303)
        resp.set_cookie(guard.SESSION_COOKIE, issued.token, **guard.cookie_options(_secure(), path=web.root() or "/"))
        opts = guard.cookie_options(_secure(), path=_login_cookie_path())
        resp.delete_cookie(guard.LOGIN_COOKIE, path=opts["path"], secure=opts["secure"], httponly=True,
                           samesite=opts["samesite"])
        return resp

    def _login_public(nonce: str):
        """公网登录（方案 6a.3）。进程里的总数上限用 LIMIT_KEY_PUBLIC；过了它的每次失败都写审计（auth.login_public）。"""
        email = request.form.get("email", "")
        password = request.form.get("password", "")
        code = request.form.get("code", "")
        email = email if isinstance(email, str) else ""
        shown_email = email[:MAX_EMAIL]
        ip = web.client_ip()
        gate = current_app.extensions["spark_console_gate"]
        if not gate.try_enter():
            resp = _plain(503, "服务忙，请稍后再试")
            resp.headers["Retry-After"] = "2"
            return resp
        try:
            wait = current_app.extensions["spark_console_ip_limiter"].hit(api_guard.rate_source(ip))
            if wait is None:                  # 这个 IP 没超，才去占大家共用的总数
                wait = current_app.extensions["spark_console_limiter"].hit(LIMIT_KEY_PUBLIC)
            if wait is not None:              # 按 IP 或总数的上限：每个来源每个窗口写一条审计，别的只记日志
                log.warning("公网登录：次数上限已满")
                if _throttle_audit_due(ip):
                    auth.audit_failure(db(), email, ip, "throttled")
                resp = _login_page(429, nonce, error=RETRY_MESSAGE, email=shown_email)
                resp.headers["Retry-After"] = str(wait)
                return resp
            if (not email or not isinstance(password, str) or not password or len(email) > MAX_EMAIL
                    or len(password) > passwords.MAX_LENGTH or not isinstance(code, str) or len(code) > MAX_CODE):
                auth.audit_failure(db(), email, ip, "form")
                return _login_page(401, nonce, error=auth.PUBLIC_FAILED_MESSAGE, email=shown_email)
            try:
                _aid, issued = auth.login_public(db(), email, password, code.strip(),
                                                 current_app.extensions["spark_console_totp_key"],
                                                 source=api_guard.rate_source(ip), source_ip=ip)
            except auth.RateLimited as e:
                resp = _login_page(429, nonce, error=RETRY_MESSAGE, email=shown_email)
                resp.headers["Retry-After"] = str(e.retry_after)
                return resp
            except auth.LoginFailed as e:
                return _login_page(401, nonce, error=e.message, email=shown_email)
        finally:
            gate.leave()
        return _logged_in(issued)

    def logout():
        auth.logout(db(), g.admin, note=web.audit_note())
        return _drop_session_cookie(redirect(web.to("/login"), code=303))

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
    for module in (invites_pages, accounts_pages, subscriptions_pages, jobs_pages, spend_pages, square_pages, suggestions_pages, fetch_pages, closing_pages):
        rules += module.ROUTES
    for rule, endpoint, view, methods in rules:
        app.add_url_rule(rule, endpoint, view, methods=methods, provide_automatic_options=False)
    return app
