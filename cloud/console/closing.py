"""管理后台：注销页（v0.7 批 7c，docs/云端规格/v0.7-社交与数据主权.md 5.6）。

- GET  /closing          注销中的账号：邮箱、发起人类型、发起时间、清除日期、剩余天数
- POST /closing/request  表单：邮箱、确认勾选。管理员不能给自己发起。写审计 account.closing.request
- POST /closing/cancel   表单：账号 id。清除开始后不能取消。写审计 account.closing.cancel
只有隧道里的 admin 能用。邮箱只在这里显示。
"""

from __future__ import annotations

from flask import redirect, request

from cloud.accounts import closing, store
from cloud.console.web import admin, db, error_page, form_text, page, to

MESSAGES = {"requested": "已发起注销，30 天后清除", "cancelled": "已取消注销"}


def _page(code: int = 200, *, error: str = "", message: str = ""):
    import time
    conn = db()
    rows = closing.listing(conn)
    now = int(time.time())
    for r in rows:
        r["days_left"] = max(0, -(-(r["purge_at"] - now) // closing.DAY))
    return page("closing.html", code, rows=rows, days=closing.CLOSING_DAYS, error=error,
                message=message or MESSAGES.get(request.args.get("msg", ""), ""))


def show():
    return _page()


def request_():
    me = admin()
    email = form_text("email", 200)
    if request.form.get("confirm") != "yes":
        return _page(400, error="要勾选确认才能注销")
    conn = db()
    row = store.get_row(conn, email)
    if row is None or row["closed_at"] is not None:
        return _page(404, error="没有这个账号")
    if row["id"] == me.account_id:
        return _page(400, error="不能给自己发起注销")
    try:
        closing.request(conn, row["id"], actor_id=me.account_id)
    except closing.ClosingError as e:
        return _page(e.status, error=e.message)
    return redirect(to("/closing?msg=requested"), code=303)


def cancel():
    me = admin()
    account_id = form_text("id", 64)
    conn = db()
    try:
        closing.cancel(db(), account_id, actor_id=me.account_id)
    except closing.ClosingError as e:
        return _page(e.status, error=e.message)
    return redirect(to("/closing?msg=cancelled"), code=303)


ROUTES = [
    ("/closing", "closing_show", show, ["GET"]),
    ("/closing/request", "closing_request", request_, ["POST"]),
    ("/closing/cancel", "closing_cancel", cancel, ["POST"]),
]
