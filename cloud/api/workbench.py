"""An authenticated account queues reports from its own Markdown files."""

from flask import Blueprint, current_app, g, jsonify, request

from cloud.api.app import db
from cloud.private import files, report_jobs
from core.api_v1.errors import ApiError

bp = Blueprint("workbench", __name__)


@bp.route("/reports", methods=["GET"], provide_automatic_options=False)
def reports():
    return jsonify({
        "enabled": current_app.extensions["spark_report_cipher"] is not None,
        "jobs": report_jobs.list_for_account(db(), g.session.account_id),
        "max_sources": report_jobs.MAX_SOURCES,
    })


@bp.route("/reports", methods=["POST"], provide_automatic_options=False)
def submit_report():
    cipher = current_app.extensions["spark_report_cipher"]
    if cipher is None:
        raise ApiError(503, "workbench_unavailable", "云端报告暂未启用")
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("consent") is not True:
        raise ApiError(400, "bad_request", "请确认本次使用 OpenRouter 处理所选笔记")
    kind, title, sources = data.get("kind"), data.get("title"), data.get("sources")
    api_key = data.get("api_key")
    if not isinstance(kind, str) or kind not in report_jobs.KINDS:
        raise ApiError(400, "bad_request", "请选择洞察分析或综合复盘")
    if not isinstance(title, str) or not title.strip() or len(title) > 100 or not title.isprintable():
        raise ApiError(400, "bad_request", "请填写 100 字以内的标题")
    if not isinstance(api_key, str) or not report_jobs.API_KEY_PATTERN.fullmatch(api_key):
        raise ApiError(400, "bad_request", "请填写有效的 OpenRouter API 密钥")
    if not isinstance(sources, list) or not 1 <= len(sources) <= report_jobs.MAX_SOURCES:
        raise ApiError(400, "bad_request", f"请选择 1–{report_jobs.MAX_SOURCES} 篇 Markdown 笔记")
    validated = {}
    for source in sources:
        if not isinstance(source, dict):
            raise ApiError(400, "bad_request", "笔记参数无效")
        path, sha = source.get("path"), source.get("sha")
        if (not isinstance(path, str) or not path.lower().endswith(".md")
                or not isinstance(sha, str) or not report_jobs.SHA_PATTERN.fullmatch(sha)
                or path in validated):
            raise ApiError(400, "bad_request", "请选择不同的 Markdown 笔记")
        files.check_write_path(path)
        validated[path] = sha
    try:
        job = report_jobs.enqueue(conn=db(), cipher=cipher, account_id=g.session.account_id, kind=kind,
                                  title=title.strip(), sources=list(validated.items()), api_key=api_key)
    except report_jobs.Busy as e:
        raise ApiError(409, "workbench_busy", str(e)) from None
    return jsonify(job), 202
