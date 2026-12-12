"""GET /api/v1/account/export：把自己的数据导成 Markdown 笔记库压缩包（v0.7 批 7b，docs/云端规格/v0.7-社交与数据主权.md 第四节）。

流式下载，不落盘。每账号同时一个（409 export_running）；全服务同时最多 2 个（503 export_busy）；24 小时最多 3 次（429）。
注销中的账号也能导出（注销门的白名单里有它）。日志不记文件名和内容。
"""

from __future__ import annotations

from datetime import datetime, timezone

from flask import Blueprint, Response, current_app, g

from cloud.accounts import export_data, ratelimit
from cloud.api.app import db
from cloud.api.auth import _rate_limited
from cloud.api.private import private_root
from cloud.db.connection import connect, db_path
from core.api_v1.errors import ApiError

bp = Blueprint("export", __name__)


@bp.route("/account/export", methods=["GET"], provide_automatic_options=False)
def download():
    me = g.session.account_id
    conn = db()
    pv, cache = private_root()                       # 第一次访问会建骨架；放在占租约之前，失败不占名额
    try:
        started = export_data.acquire(conn, me)
    except export_data.Running:
        raise ApiError(409, "export_running", "你已经有一个导出在进行") from None
    except export_data.Busy:
        raise ApiError(503, "export_busy", "现在导出的人太多，请稍后再试", {"Retry-After": "60"}) from None
    except ratelimit.RateLimited as e:
        raise _rate_limited(e.retry_after) from None
    root = current_app.config["SPARK_DATA_ROOT"]

    def done() -> None:                              # 请求的连接此时已关，另开一个
        c = connect(db_path(root))
        try:
            export_data.release(c, me, started)
        finally:
            c.close()

    try:
        data = export_data.collect(conn, me)
    except BaseException:
        done()
        raise
    now = datetime.now(timezone.utc)
    resp = Response(export_data.stream(pv, cache, data, exported=now.strftime("%Y-%m-%d %H:%M UTC"), on_done=done),
                    mimetype="application/zip")
    resp.call_on_close(done)                         # 生成器还没开始就断线时，生成器的 finally 不会跑；这里兜底（释放只删自己这一个租约）
    resp.headers["Content-Disposition"] = f'attachment; filename="spark-export-{now.strftime("%Y%m%d")}.zip"'
    return resp
