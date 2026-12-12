"""管理后台：补取页（v0.6 批 6d，docs/云端规格/v0.6-内容流转.md 第六节）。

- GET  /fetch          各状态任务数（开放、租出、完成、失败）、最近的任务（含每份结果是谁交的）、已授权的账号
- POST /fetch/grant    授权（表单里带邮箱）。写审计 fetch.grant
- POST /fetch/revoke   收回（表单里带账号 id）。它租着的任务放回去。写审计 fetch.revoke

只有隧道里的 admin 能用。邮箱只在这里显示。外来文字经模板自动转义。
"""

from __future__ import annotations

from flask import redirect

from cloud.accounts import fetch_tasks
from cloud.console.web import admin, db, error_page, form_text, page, to
from cloud.db.connection import transaction

MESSAGES = {"granted": "已授权", "revoked": "已收回"}


def _page(code: int = 200, *, error: str = "", message: str = ""):
    from flask import request
    conn = db()
    return page("fetch.html", code, counts=fetch_tasks.counts(conn), recent=fetch_tasks.recent(conn),
                grants=fetch_tasks.grants(conn), daily=fetch_tasks.DAILY_LIMIT,
                error=error, message=message or MESSAGES.get(request.args.get("msg", ""), ""))


def show():
    return _page()


def grant():
    me = admin()
    email = form_text("email", 200)
    conn = db()
    try:
        with transaction(conn):
            fetch_tasks.grant(conn, me.account_id, email)
    except fetch_tasks.NotFound:
        return _page(404, error="没有这个在用的账号")
    return redirect(to("/fetch?msg=granted"), code=303)


def revoke():
    me = admin()
    account_id = form_text("id", 64)
    conn = db()
    with transaction(conn):
        fetch_tasks.revoke(conn, me.account_id, account_id)
    return redirect(to("/fetch?msg=revoked"), code=303)


ROUTES = [
    ("/fetch", "fetch_show", show, ["GET"]),
    ("/fetch/grant", "fetch_grant", grant, ["POST"]),
    ("/fetch/revoke", "fetch_revoke", revoke, ["POST"]),
]
