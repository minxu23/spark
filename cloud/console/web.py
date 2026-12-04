"""管理后台各页面共用的小工具（第 7 批）。app.py 和各页面模块（invites、accounts、subscriptions、jobs）都用。

- db()：本次请求的数据库连接（请求结束由 app.py 关掉）。
- admin()：本次请求的管理员会话（before_request 已核对过；页面函数里一定有）。
- page()：渲染模板，带上页头要的管理员邮箱和 CSRF 令牌。
- error_page()：出错页。
- form_text()：从表单取一项文字，只认字符串、去两头空白、限长。
- 模板过滤器 when（UTC 时间）、size（字节数）、scrub（把数据根目录换成「<数据根目录>」，
  外来文字里万一带了主机上的路径也不露出来）。

规矩：页面上只放白名单里的字段。外来文字（订阅名、错误原因、邮箱）一律经模板自动转义，不加 |safe。
"""

from __future__ import annotations

import datetime as _dt
import os
import sqlite3

from flask import current_app, g, make_response, render_template, request

from cloud.console import guard
from cloud.db.connection import connect, db_path

ROOT_PLACEHOLDER = "<数据根目录>"


def db() -> sqlite3.Connection:
    conn = g.get("conn")
    if conn is None:
        conn = g.conn = connect(db_path(current_app.config["SPARK_DATA_ROOT"]))
    return conn


def data_root() -> str:
    return current_app.config["SPARK_DATA_ROOT"]


def admin():
    """本次请求的管理员会话（cloud.accounts.sessions.Session）。只在受保护的页面里调。"""
    s = g.get("admin")
    if s is None:                      # before_request 已经挡过；这里再保险一次
        raise RuntimeError("没有管理员会话")
    return s


def common() -> dict:
    s = g.get("admin")
    if s is None:
        return {"admin_email": None, "csrf": ""}
    return {"admin_email": s.email, "csrf": guard.csrf_for(g.token)}


def page(template: str, code: int = 200, **ctx):
    return make_response(render_template(template, **common(), **ctx), code)


def error_page(status: int, message: str):
    return page("error.html", status, status=status, message=message)


def form_text(name: str, limit: int) -> str:
    """表单里的一项文字。没有、不是文字都当空。超长的截掉以后由调用方的校验拒。"""
    v = request.form.get(name, "")
    if not isinstance(v, str):
        return ""
    return v.strip()[: limit + 1]


# ---------------------------------------------------------------- 模板过滤器

def when(ts) -> str:
    if ts is None or ts == "":
        return "—"
    try:
        t = _dt.datetime.fromtimestamp(int(ts), tz=_dt.timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return "—"
    return t.strftime("%Y-%m-%d %H:%M UTC")


def size(n) -> str:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "—"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return "—"


def scrub(text) -> str:
    out = "" if text is None else str(text)
    root = current_app.config.get("SPARK_DATA_ROOT") or ""
    if root:
        forms = {root, os.path.abspath(root), os.path.realpath(root)}
        for p in sorted((f.rstrip("/") for f in forms if f.rstrip("/")), key=len, reverse=True):
            out = out.replace(p, ROOT_PLACEHOLDER)
    return out


def install_filters(app) -> None:
    app.jinja_env.filters["when"] = when
    app.jinja_env.filters["size"] = size
    app.jinja_env.filters["scrub"] = scrub
