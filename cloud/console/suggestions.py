"""管理后台：订阅建议页（v0.6 批 6a，docs/云端规格/v0.6-内容流转.md 3.5 节）。

- GET  /suggestions            等着处理的建议（提交人、名字、链接、理由、时间、探测结果）和最近处理过的。
- POST /suggestions/approve    批准（表单里带 id）。探测通过才行。写审计 suggestion.approve，并提交一条 sub_add 请求，
                               两件事同一个写事务。上线要等 worker 执行那条请求，到「公共订阅」页看结果。
- POST /suggestions/reject     拒绝（表单里带 id 和处理意见，必填）。审计 suggestion.reject。
- POST /suggestions/reprobe    让 worker 再探一次（链接修好了）。

只有隧道里的 admin 能用（不在受限白名单里：editor 和公网模式访问是 404）。邮箱、昵称只在这里显示。
审计详情只记建议 id 和种类，不记链接（链接里可能有私密参数）。本进程不联网，探测在 worker 里做。
外来文字（名字、理由、链接）经模板自动转义。
"""

from __future__ import annotations

from flask import redirect

from cloud.accounts import suggestions
from cloud.console.web import admin, audit_note, db, error_page, form_text, page, to
from cloud.db.connection import transaction
from cloud.public import admin_requests

MESSAGES = {"approved": "已批准，已排队加成公共订阅（到「公共订阅」页看结果）", "rejected": "已拒绝",
            "reprobe": "已排队，worker 会再探一次"}


def _list_page(code: int = 200, *, error: str = "", message: str = ""):
    from flask import request
    msg = message or MESSAGES.get(request.args.get("msg", ""), "")
    conn = db()
    return page("suggestions.html", code, items=suggestions.admin_list(conn), decided=suggestions.admin_recent_decided(conn),
                error=error, message=msg)


def list_suggestions():
    return _list_page()


def _id() -> str:
    return form_text("id", 64)


def approve():
    sid = _id()
    me = admin()
    conn = db()
    row = suggestions.get(conn, sid) if sid else None
    if row is None:
        return _list_page(404, error="没有这条建议")
    payload = {"url": row["url"], "kind": row["kind"], "name": row["title"]}
    try:
        admin_requests.normalize("sub_add", payload)       # 写法不对在开事务之前就拒
        with transaction(conn):
            req_id = admin_requests.submit(conn, "sub_add", payload, me.account_id, in_transaction=True)
            suggestions.approve(conn, sid, me.account_id, req_id, audit_detail=f"kind={row['kind']}" + audit_note())
    except admin_requests.RequestError as e:
        return _list_page(400, error=f"没有批准：{e}")
    except suggestions.NotDecidable as e:
        return _list_page(409, error=str(e))
    except suggestions.NotFound:
        return _list_page(404, error="没有这条建议")
    return redirect(to("/suggestions?msg=approved"), code=303)


def reject():
    sid = _id()
    me = admin()
    conn = db()
    try:
        with transaction(conn):
            suggestions.reject(conn, sid, me.account_id, form_text("note", suggestions.MAX_NOTE),
                               audit_detail=audit_note().strip())
    except suggestions.Invalid as e:
        return _list_page(400, error=str(e))
    except suggestions.NotDecidable as e:
        return _list_page(409, error=str(e))
    except suggestions.NotFound:
        return _list_page(404, error="没有这条建议")
    return redirect(to("/suggestions?msg=rejected"), code=303)


def reprobe():
    sid = _id()
    if not sid:
        return error_page(400, "缺建议的 id")
    try:
        suggestions.reprobe(db(), sid)
    except suggestions.NotFound:
        return _list_page(404, error="没有这条建议，或已经处理过")
    return redirect(to("/suggestions?msg=reprobe"), code=303)


ROUTES = [
    ("/suggestions", "suggestions_list", list_suggestions, ["GET"]),
    ("/suggestions/approve", "suggestions_approve", approve, ["POST"]),
    ("/suggestions/reject", "suggestions_reject", reject, ["POST"]),
    ("/suggestions/reprobe", "suggestions_reprobe", reprobe, ["POST"]),
]
