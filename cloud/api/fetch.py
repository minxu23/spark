"""/api/v1/fetch：YouTube 补取（v0.6 批 6d，docs/云端规格/v0.6-内容流转.md 第六节）。

只给管理员授权过的账号用；别人（含没授权的 editor）一律 404，不告诉它有这个功能。

- POST /fetch/claim              领一个任务（写 10 分钟租约）→ 200 {id, video_id, want, lease_until}；没有任务 204；
                                 24 小时内领满 50 个 429
- PUT  /fetch/<id>/result?video_id=…&lang=…   请求体是 VTT 或 SRT 字幕（最多 2 MiB）。字幕格式不对 400；
                                 视频 id 对不上 409；不是你租着的、租约到期、已经收过 409；别人的任务 404；
                                 订阅已经不在了 410。通过后任务记 done，字幕写进该订阅的字幕缓存，下一轮正常处理时用上
- POST /fetch/<id>/fail  {reason}  取不到：次数没满放回 open，满了记 failed

第一版只收字幕。音频要等云端支持转写，现在没有音频任务。账号只取自令牌。
"""

from __future__ import annotations

from flask import Blueprint, current_app, g, jsonify, request

from cloud.accounts import fetch_tasks
from cloud.api.app import db
from cloud.public import subtitles
from cloud.public.library import locate as locate_library
from core.api_v1.errors import ApiError

bp = Blueprint("fetch", __name__)


def _gone():
    return ApiError(404, "not_found", "没有这个功能或任务")


@bp.route("/fetch/claim", methods=["POST"], provide_automatic_options=False)
def claim():
    try:
        task = fetch_tasks.claim(db(), g.session.account_id)
    except fetch_tasks.NotGranted:
        raise _gone() from None
    except fetch_tasks.DailyLimit:
        raise ApiError(429, "daily_limit", f"24 小时内最多领 {fetch_tasks.DAILY_LIMIT} 个任务") from None
    if task is None:
        return "", 204
    return jsonify(task)


@bp.route("/fetch/<task_id>/result", methods=["PUT"], provide_automatic_options=False, endpoint="result")
def result(task_id: str):
    if len(task_id) > 64:
        raise _gone()
    data = request.get_data(cache=False, parse_form_data=False)
    lib = locate_library(current_app.config["SPARK_DATA_ROOT"])
    try:
        fetch_tasks.submit(db(), lib, g.session.account_id, task_id, video_id=request.args.get("video_id", ""),
                           lang=request.args.get("lang", ""), data=data)
    except (fetch_tasks.NotGranted, fetch_tasks.NotFound):
        raise _gone() from None
    except fetch_tasks.NotLeased:
        raise ApiError(409, "not_leased", "这个任务不是你租着的，或租约已到期，或已经有结果了") from None
    except fetch_tasks.VideoMismatch:
        raise ApiError(409, "video_mismatch", "视频 id 和任务对不上") from None
    except subtitles.BadSubtitle as e:
        raise ApiError(400, "bad_subtitle", str(e)) from None
    except fetch_tasks.Gone:
        raise ApiError(410, "gone", "这个订阅已经不在了，任务已取消") from None
    return jsonify({"id": task_id, "status": "done"})


@bp.route("/fetch/<task_id>/fail", methods=["POST"], provide_automatic_options=False)
def fail(task_id: str):
    body = request.get_json(silent=True)
    reason = body.get("reason", "") if isinstance(body, dict) else ""
    if not isinstance(reason, str) or len(task_id) > 64:
        raise ApiError(400, "bad_request", "要写 reason（文字）")
    try:
        status = fetch_tasks.fail(db(), g.session.account_id, task_id, reason)
    except (fetch_tasks.NotGranted, fetch_tasks.NotFound):
        raise _gone() from None
    except fetch_tasks.NotLeased:
        raise ApiError(409, "not_leased", "这个任务不是你租着的，或租约已到期，或已经有结果了") from None
    return jsonify({"id": task_id, "status": status})
