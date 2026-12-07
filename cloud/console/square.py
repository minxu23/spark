"""管理后台：广场和推荐页（Spark Cloud v0.3 第 b 批）。

- GET  /square             广场里有推荐的条目（人数、最近一次推荐）、被整篇隐藏的条目、最近的推荐（带昵称、附言、状态）。
- POST /square/hide        整篇不显示（表单里带 path）。审计 square.hide。
- POST /square/unhide      恢复。审计 square.unhide。
- POST /recommend/hide     只藏一条推荐（表单里带 rec_id）。审计 recommend.hide。
- POST /recommend/unhide   恢复。审计 recommend.unhide。
审计的 actor 是当前管理员的账号 id。v0.3 第 d 批（方案 6a.6）：广场审核是内容管理员（editor）的本职，
这几条进了受限白名单（app.LIMITED_ENDPOINTS）：editor 和公网模式都能用，公网时审计详情带 via=public 和来源 IP。
页面只放白名单里的字段：路径、昵称、附言、状态；邮箱只给隧道里的 admin 看（受限模式不显示）。外来文字经模板自动转义。
"""

from __future__ import annotations

from flask import redirect

from cloud.accounts import recommend
from cloud.console.web import admin, audit_note, db, error_page, form_text, page, to

MESSAGES = {"square_hidden": "已整篇隐藏，这个条目的推荐都不再显示", "square_shown": "已恢复",
            "rec_hidden": "这条推荐已下架", "rec_shown": "这条推荐已恢复"}
MAX_PATH = 1024


def _list_page(code: int = 200, *, error: str = "", message: str = ""):
    from flask import request
    msg = message or MESSAGES.get(request.args.get("msg", ""), "")
    conn = db()
    return page("square.html", code, items=recommend.square_summary(conn), recs=recommend.admin_list(conn, limit=100),
                error=error, message=msg)


def list_square():
    return _list_page()


def _path() -> str:
    return form_text("path", MAX_PATH)


def hide_square():
    path = _path()
    if not path or len(path) > MAX_PATH:
        return error_page(400, "缺条目的 path")
    recommend.block_path(db(), path, actor=admin().account_id, note=audit_note())
    return redirect(to("/square?msg=square_hidden"), code=303)


def unhide_square():
    path = _path()
    if not path or len(path) > MAX_PATH:
        return error_page(400, "缺条目的 path")
    recommend.unblock_path(db(), path, actor=admin().account_id, note=audit_note())
    return redirect(to("/square?msg=square_shown"), code=303)


def _rec(kind: str):
    rid = form_text("rec_id", 64)
    if not rid:
        return error_page(400, "缺推荐的 id")
    try:
        (recommend.hide if kind == "hide" else recommend.unhide)(db(), rid, actor=admin().account_id, note=audit_note())
    except recommend.NotFound:
        return _list_page(404, error="没有这条推荐")
    return redirect(to(f"/square?msg={'rec_hidden' if kind == 'hide' else 'rec_shown'}"), code=303)


def hide_recommend():
    return _rec("hide")


def unhide_recommend():
    return _rec("unhide")


ROUTES = [
    ("/square", "square_list", list_square, ["GET"]),
    ("/square/hide", "square_hide", hide_square, ["POST"]),
    ("/square/unhide", "square_unhide", unhide_square, ["POST"]),
    ("/recommend/hide", "recommend_hide", hide_recommend, ["POST"]),
    ("/recommend/unhide", "recommend_unhide", unhide_recommend, ["POST"]),
]
