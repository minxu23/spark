"""Authenticated users queue document processing against their own private vault."""

import json
from urllib.parse import urlsplit

from flask import Blueprint, current_app, g, jsonify, request

from cloud.api.app import db
from cloud.api.private import limits, private_root
from cloud.private import audio, feeds, files, report_jobs
from cloud.public import subscriptions as public_subscriptions
from core.api_v1.errors import ApiError

bp = Blueprint("workbench", __name__)
TRANSCRIBE_ENDPOINT = "workbench.submit_transcription"


def _cipher():
    cipher = current_app.extensions["spark_report_cipher"]
    if cipher is None:
        raise ApiError(503, "workbench_unavailable", "云端工作台暂未启用")
    return cipher


def _title(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 100 or not value.isprintable():
        raise ApiError(400, "bad_request", "请填写 100 字以内的标题")
    return value.strip()


def _api_key(value, provider):
    if not isinstance(value, str) or not report_jobs.API_KEY_PATTERN.fullmatch(value):
        raise ApiError(400, "bad_request", f"请填写有效的 {provider} API 密钥")
    return value


def _enqueue(cipher, kind, title, sources, api_key):
    try:
        return report_jobs.enqueue(db(), cipher, g.session.account_id, kind, title, sources, api_key)
    except report_jobs.Busy as e:
        raise ApiError(409, "workbench_busy", str(e)) from None


@bp.route("/reports", methods=["GET"], provide_automatic_options=False)
def reports():
    return jsonify({
        "enabled": current_app.extensions["spark_report_cipher"] is not None,
        "jobs": report_jobs.list_for_account(db(), g.session.account_id),
        "max_sources": report_jobs.MAX_SOURCES,
        "audio_max_bytes": audio.MAX_BYTES,
        "audio_formats": list(audio.TYPES),
    })


@bp.route("/reports", methods=["POST"], provide_automatic_options=False)
def submit_report():
    cipher = _cipher()
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("consent") is not True:
        raise ApiError(400, "bad_request", "请确认本次使用 OpenRouter 处理所选材料")
    kind, sources = data.get("kind"), data.get("sources")
    if kind not in ("insight", "review", "meeting"):
        raise ApiError(400, "bad_request", "请选择洞察分析、综合复盘或会议整理")
    title = _title(data.get("title"))
    api_key = _api_key(data.get("api_key"), "OpenRouter")
    transcript = data.get("transcript")
    if kind == "meeting" and transcript is not None:
        if not isinstance(transcript, str) or not transcript.strip() or len(transcript) > report_jobs.MEETING_MAX_CHARS or sources:
            raise ApiError(400, "bad_request", "请选择一份私有记录或粘贴 18,000 字以内的会议记录")
        try:
            transcript.encode("utf-8")
        except UnicodeEncodeError:
            raise ApiError(400, "bad_request", "会议记录需要是有效的 UTF-8 文本") from None
        job = _enqueue(cipher, kind, title, {"pasted": True},
                       json.dumps({"key": api_key, "transcript": transcript.strip()}, ensure_ascii=False))
        return jsonify(job), 202

    max_sources = 1 if kind == "meeting" else report_jobs.MAX_SOURCES
    if not isinstance(sources, list) or not 1 <= len(sources) <= max_sources:
        raise ApiError(400, "bad_request", "请选择一份会议记录" if kind == "meeting" else f"请选择 1–{max_sources} 篇 Markdown 笔记")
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
    return jsonify(_enqueue(cipher, kind, title, list(validated.items()), api_key)), 202


@bp.route("/transcriptions", methods=["POST"], provide_automatic_options=False)
def submit_transcription():
    cipher = _cipher()
    gate = current_app.extensions["spark_private_big_gate"]
    if not gate.try_enter():
        raise ApiError(503, "busy", "正在接收的录音太多，请稍后重试", {"Retry-After": "5"})
    try:
        if request.form.get("consent") != "true":
            raise ApiError(400, "bad_request", "请确认将本次录音交给 OpenAI 转写")
        title = _title(request.form.get("title"))
        api_key = _api_key(request.form.get("api_key"), "OpenAI")
        upload = request.files.get("audio")
        if upload is None:
            raise ApiError(400, "bad_request", "请选择录音文件")
        pv, cache = private_root()
        name, ext = audio.stage(pv, cache, upload, limits())
        try:
            job = _enqueue(cipher, "transcribe", title, {"audio": name, "ext": ext}, api_key)
        except BaseException:
            audio.remove(pv, name)
            raise
        return jsonify(job), 202
    finally:
        gate.leave()


@bp.route("/subscriptions", methods=["GET"], provide_automatic_options=False)
def private_subscriptions():
    return jsonify({"items": feeds.listing(db(), g.session.account_id), "interval_seconds": feeds.INTERVAL})


@bp.route("/subscriptions", methods=["POST"], provide_automatic_options=False)
def add_subscription():
    cipher = _cipher()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError(400, "bad_request", "请填写私人订阅")
    title = _title(data.get("title"))
    kind, url = data.get("kind"), data.get("url")
    if kind not in ("podcast", "track") or not isinstance(url, str) or len(url) > 2048 or not url.isprintable():
        raise ApiError(400, "bad_request", "请选择播客或信息订阅，并填写 RSS/Atom 地址")
    try:
        url = public_subscriptions.check_url(url)
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.fragment or parts.port not in (None, 443):
            raise ValueError()
    except ValueError:
        raise ApiError(400, "bad_request", "请输入 HTTPS 的 RSS/Atom 地址") from None
    model_key, asr_key = data.get("model_key", ""), data.get("asr_key", "")
    if model_key:
        model_key = _api_key(model_key, "OpenRouter")
    if asr_key:
        if kind != "podcast":
            raise ApiError(400, "bad_request", "只有播客订阅可以自动转写")
        asr_key = _api_key(asr_key, "OpenAI")
    if (model_key or asr_key) and data.get("consent") is not True:
        raise ApiError(400, "bad_request", "请确认托管密钥及处理新条目的授权")
    try:
        item = feeds.add(db(), cipher, g.session.account_id, title=title, host=parts.hostname,
                         kind=kind, url=url, model_key=model_key or "", asr_key=asr_key or "")
    except feeds.Full:
        raise ApiError(409, "subscriptions_full", f"最多可添加 {feeds.MAX_PER_ACCOUNT} 个私人订阅") from None
    except feeds.Duplicate:
        raise ApiError(409, "duplicate_subscription", "这个私人订阅已存在") from None
    return jsonify(item), 201


@bp.route("/subscriptions/<feed_id>", methods=["PUT", "DELETE"], provide_automatic_options=False)
def change_subscription(feed_id):
    if not report_jobs.ID_PATTERN.fullmatch(feed_id):
        raise ApiError(404, "not_found", "没有这个私人订阅")
    account_id = g.session.account_id
    if request.method == "DELETE":
        if not feeds.remove(db(), account_id, feed_id):
            raise ApiError(404, "not_found", "没有这个私人订阅")
        return jsonify({"ok": True})
    _cipher()
    body = request.get_json(silent=True)
    action = body.get("action") if isinstance(body, dict) else None
    if action not in ("check", "pause", "resume"):
        raise ApiError(400, "bad_request", "请选择检查、暂停或继续")
    result = feeds.change(db(), account_id, feed_id, action)
    if result is None:
        raise ApiError(404, "not_found", "没有这个私人订阅")
    if action == "check" and not result["enabled"]:
        raise ApiError(409, "subscription_paused", "请先恢复这个私人订阅")
    return jsonify(result)
