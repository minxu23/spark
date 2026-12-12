"""Authenticated users queue document processing against their own private vault."""

import json
import re
from urllib.parse import urlsplit

from flask import Blueprint, current_app, g, jsonify, request

from cloud.accounts import ratelimit
from cloud.api.app import db
from cloud.api.auth import _rate_limited
from cloud.api.private import limits, private_root
from cloud.private import audio, feeds, files, meeting_previews, report_jobs, workbench_settings
from cloud.public import subscriptions as public_subscriptions
from core import model_catalog
from core.api_v1.errors import ApiError
from core.sources import extract_urls
MEETING_OUTPUTS = ("transcript", "summary", "speech", "overall")

bp = Blueprint("workbench", __name__)
TRANSCRIBE_ENDPOINT = "workbench.submit_transcription"
MAX_LINKS = 6
SETTINGS_WRITES_PER_MINUTE = 20
MODEL_PATTERN = re.compile(r"[A-Za-z0-9_./~:-]{1,160}")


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


def _task_key(cipher, value, provider):
    if value is None or value == "":
        value = workbench_settings.credential(db(), cipher, g.session.account_id, provider)
    return _api_key(value, workbench_settings.PROVIDERS[provider])


@bp.route("/settings", methods=["PUT"], provide_automatic_options=False)
def update_settings():
    cipher = _cipher()
    try:
        ratelimit.reserve(db(), ratelimit.key("workbench-settings", g.session.account_id, ""),
                          limit=SETTINGS_WRITES_PER_MINUTE, window=60)
    except ratelimit.RateLimited as e:
        raise _rate_limited(e.retry_after) from None
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) - {"provider", "key", "model"}:
        raise ApiError(400, "bad_request", "请选择要保存的服务设置")
    provider = data.get("provider")
    if not isinstance(provider, str) or provider not in workbench_settings.PROVIDERS:
        raise ApiError(400, "bad_request", "请选择有效的服务")
    changes = {}
    if "key" in data:
        changes["key"] = None if data["key"] is None else _api_key(data["key"], workbench_settings.PROVIDERS[provider])
    if "model" in data:
        model = data["model"]
        if (provider != "openrouter" or not isinstance(model, str)
                or model and not MODEL_PATTERN.fullmatch(model)):
            raise ApiError(400, "bad_request", "请填写有效的 OpenRouter 模型")
        changes["model"] = model
    if not changes:
        raise ApiError(400, "bad_request", "请填写要保存的设置")
    return jsonify(workbench_settings.update(db(), cipher, g.session.account_id, provider, changes))


def _https_url(value):
    if not isinstance(value, str) or len(value) > 2048 or not value.isascii() or not value.isprintable():
        raise ApiError(400, "bad_link", "请输入有效的 HTTPS 链接")
    try:
        url = public_subscriptions.check_url(value)
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.fragment or parts.port not in (None, 443):
            raise ValueError()
    except ValueError:
        raise ApiError(400, "bad_link", "请输入有效的 HTTPS 链接") from None
    return url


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
        "max_links": MAX_LINKS,
        "meeting_preview": meeting_previews.PREVIEW_LIMIT,
        "workbench_tools": True,
        "settings": workbench_settings.status(db(), g.session.account_id),
        "openrouter_models": model_catalog.openrouter_options(),
        "transcription_queue": report_jobs.transcription_queue(db(), g.session.account_id),
    })


def _meeting_links(value):
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_LINKS:
        raise ApiError(400, "bad_request", f"会议整理可导入 1–{MAX_LINKS} 条链接")
    return list(dict.fromkeys(_https_url(link) for link in value))


def _extract_link_text(value):
    if not isinstance(value, str) or len(value) > 18_000:
        raise ApiError(400, "bad_request", "请粘贴包含有效链接的文字")
    return extract_urls(value)


def _meeting_options(raw):
    if not isinstance(raw, dict):
        raise ApiError(400, "bad_request", "会议生成选项无效")
    outputs = raw.get("outputs")
    summary_length = raw.get("summary_length", "medium")
    speech_language = raw.get("speech_language", "original")
    subtitle = raw.get("subtitle", "auto")
    model = raw.get("model", "")
    if not isinstance(model, str) or model and not MODEL_PATTERN.fullmatch(model):
        raise ApiError(400, "bad_request", "请选择有效的 OpenRouter 模型")
    if (not isinstance(outputs, list) or not outputs or len(outputs) > len(MEETING_OUTPUTS)
            or any(output not in MEETING_OUTPUTS for output in outputs)
            or summary_length not in ("short", "medium", "detailed")
            or speech_language not in ("original", "zh", "bilingual", "separate")
            or subtitle not in ("auto", "zh", "en")):
        raise ApiError(400, "bad_request", "请选择有效的稿件类型、语言和小结篇幅")
    return {"outputs": list(dict.fromkeys(outputs)), "summary_length": summary_length,
            "speech_language": speech_language, "subtitle": subtitle, "model": model}


@bp.route("/meeting-topics", methods=["POST"], provide_automatic_options=False)
def meeting_topics():
    cipher = _cipher()
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise ApiError(400, "bad_request", "请填写会议链接")
    links = _meeting_links(_extract_link_text(body.get("link_text")))
    agenda = _https_url(body["agenda_url"]) if body.get("agenda_url") else None
    try:
        return jsonify(meeting_previews.submit(db(), cipher, g.session.account_id, links, agenda)), 202
    except report_jobs.Busy as e:
        raise ApiError(409, "workbench_busy", str(e)) from None


@bp.route("/meeting-topics/<preview_id>", methods=["GET"], provide_automatic_options=False)
def meeting_topics_result(preview_id):
    if not report_jobs.ID_PATTERN.fullmatch(preview_id):
        raise ApiError(404, "not_found", "找不到会议议题任务")
    state = meeting_previews.get(db(), _cipher(), g.session.account_id, preview_id)
    if state is None:
        raise ApiError(404, "not_found", "找不到会议议题任务")
    return jsonify(state)


@bp.route("/reports", methods=["POST"], provide_automatic_options=False)
def submit_report():
    cipher = _cipher()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError(400, "bad_request", "提交的工作台任务无效")
    kind, sources = data.get("kind"), data.get("sources")
    if kind not in ("insight", "review", "meeting"):
        raise ApiError(400, "bad_request", "请选择洞察分析、综合复盘或会议整理")
    title = _title(data.get("title"))
    options = None
    if "meeting_options" in data:
        if kind != "meeting":
            raise ApiError(400, "bad_request", "这些选项仅适用于会议整理")
        options = _meeting_options(data["meeting_options"])
    report_options = None
    if "report_options" in data:
        if kind == "meeting" or not isinstance(data["report_options"], dict):
            raise ApiError(400, "bad_request", "生成选项无效")
        raw = data["report_options"]
        variant, depth = raw.get("variant", "picked"), raw.get("depth", "brief")
        focus, selected_model = raw.get("focus", ""), raw.get("model", "")
        days, months = raw.get("days", 30), raw.get("months", 6)
        if (variant not in ("reading", "topic", "claims", "clips", "picked", "discuss")
                or depth not in ("brief", "standard", "deep")
                or not isinstance(focus, str) or len(focus) > 1500
                or not isinstance(selected_model, str) or selected_model and not MODEL_PATTERN.fullmatch(selected_model)
                or type(days) is not int or not 1 <= days <= 365
                or type(months) is not int or not 1 <= months <= 60):
            raise ApiError(400, "bad_request", "请选择有效的复盘类型、模型和时间范围")
        report_options = {"variant": variant, "depth": depth, "focus": focus, "model": selected_model,
                          "days": days, "months": months}
    if options and options["outputs"] == ["transcript"]:
        api_key = ""
    else:
        if data.get("consent") is not True:
            raise ApiError(400, "bad_request", "请确认本次使用 OpenRouter 处理所选材料")
        api_key = _task_key(cipher, data.get("api_key"), "openrouter")
    links = data.get("links")
    link_text = data.get("link_text")
    if link_text is not None:
        if links is not None:
            raise ApiError(400, "bad_request", "请选择议题或粘贴链接")
        links = _extract_link_text(link_text)
    if links is not None:
        if kind != "meeting" or sources or data.get("transcript") is not None or not isinstance(links, list) \
                or not 1 <= len(links) <= MAX_LINKS:
            raise ApiError(400, "bad_request", f"会议整理可导入 1–{MAX_LINKS} 条链接")
        links = _meeting_links(links)
        job = _enqueue(cipher, kind, title, {"linked": True, **({"meeting_options": options} if options else {})},
                       json.dumps({"key": api_key, "links": links}, ensure_ascii=False))
        return jsonify(job), 202

    transcript = data.get("transcript")
    if kind == "meeting" and transcript is not None:
        if not isinstance(transcript, str) or not transcript.strip() or len(transcript) > report_jobs.MEETING_MAX_CHARS or sources:
            raise ApiError(400, "bad_request", "请选择一份私有记录或粘贴 18,000 字以内的会议记录")
        try:
            transcript.encode("utf-8")
        except UnicodeEncodeError:
            raise ApiError(400, "bad_request", "会议记录需要是有效的 UTF-8 文本") from None
        job = _enqueue(cipher, kind, title, {"pasted": True, **({"meeting_options": options} if options else {})},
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
    sources = list(validated.items())
    if options:
        sources = {"notes": sources, "meeting_options": options}
    elif report_options:
        return jsonify(_enqueue(cipher, kind, title, {"notes": sources, "report_options": True},
                                json.dumps({"key": api_key, "settings": report_options}, ensure_ascii=False))), 202
    return jsonify(_enqueue(cipher, kind, title, sources, api_key)), 202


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
        api_key = _task_key(cipher, request.form.get("api_key"), "openai")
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


@bp.route("/transcriptions", methods=["PUT"], provide_automatic_options=False)
def change_transcription_queue():
    _cipher()
    body = request.get_json(silent=True)
    action = body.get("action") if isinstance(body, dict) else None
    if action not in ("pause", "resume", "stop"):
        raise ApiError(400, "bad_request", "请选择暂停、续跑或停止")
    return jsonify(report_jobs.set_paused(db(), g.session.account_id, action != "resume", stopped=action == "stop"))


@bp.route("/transcriptions/<job_id>", methods=["DELETE"], provide_automatic_options=False)
def cancel_transcription(job_id):
    if not report_jobs.ID_PATTERN.fullmatch(job_id):
        raise ApiError(404, "not_found", "没有这项转写任务")
    try:
        source = report_jobs.cancel_transcription(db(), g.session.account_id, job_id)
    except report_jobs.AlreadyStarted:
        raise ApiError(409, "conflict", "这项任务已经开始或结束") from None
    if source is None:
        raise ApiError(404, "not_found", "没有这项转写任务")
    if "audio" in source:
        pv, cache = private_root()
        audio.remove(pv, source["audio"])
        with cache.lock:
            cache.usage = None
    return jsonify({"ok": True})


@bp.route("/transcription-links", methods=["POST"], provide_automatic_options=False)
def submit_transcription_link():
    cipher = _cipher()
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or body.get("consent") is not True:
        raise ApiError(400, "bad_request", "请确认将本次录音交给 OpenAI 转写")
    url = _https_url(body.get("url"))
    ext = audio.extension(urlsplit(url).path)
    title = _title(body.get("title"))
    key = _task_key(cipher, body.get("api_key"), "openai")
    return jsonify(_enqueue(cipher, "transcribe", title, {"linked": True, "ext": ext},
                            json.dumps({"url": url, "key": key}))), 202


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
    kind = data.get("kind")
    if kind not in ("podcast", "track"):
        raise ApiError(400, "bad_request", "请选择播客或信息订阅")
    url = _https_url(data.get("url"))
    parts = urlsplit(url)
    run_mode = data.get("run_mode", "auto")
    summary_length = data.get("summary_length", "medium")
    if run_mode not in ("auto", "manual", "once") or summary_length not in ("short", "medium", "detailed"):
        raise ApiError(400, "bad_request", "请选择处理模式和小结篇幅")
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
                         kind=kind, url=url, model_key=model_key or "", asr_key=asr_key or "",
                         run_mode=run_mode, summary_length=summary_length)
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
    if action not in ("check", "pause", "resume", "rename", "mode"):
        raise ApiError(400, "bad_request", "请选择管理操作")
    run_mode = body.get("run_mode") if action == "mode" else None
    if action == "mode" and run_mode not in ("auto", "manual"):
        raise ApiError(400, "bad_request", "请选择自动或手动导入")
    title = _title(body.get("title")) if action == "rename" else None
    try:
        result = feeds.change(db(), account_id, feed_id, action, title, run_mode)
    except ValueError as e:
        raise ApiError(409, "conflict", str(e)) from None
    if result is None:
        raise ApiError(404, "not_found", "没有这个私人订阅")
    if action == "check" and not result["enabled"]:
        raise ApiError(409, "subscription_paused", "请先恢复这个私人订阅")
    return jsonify(result)


@bp.route("/subscriptions/<feed_id>/items", methods=["GET"], provide_automatic_options=False)
def subscription_items(feed_id):
    if not report_jobs.ID_PATTERN.fullmatch(feed_id):
        raise ApiError(404, "not_found", "没有这个私人订阅")
    items = feeds.items(db(), g.session.account_id, feed_id)
    if items is None:
        raise ApiError(404, "not_found", "没有这个私人订阅")
    return jsonify({"items": items})



@bp.route("/subscription-library", methods=["GET"], provide_automatic_options=False)
def subscription_library():
    kind = request.args.get("kind")
    if kind not in ("podcast", "track"):
        raise ApiError(400, "bad_request", "请选择播客或信息")
    return jsonify({"items": feeds.library_items(db(), g.session.account_id, kind)})


@bp.route("/subscriptions/<feed_id>/candidates", methods=["GET", "POST"], provide_automatic_options=False)
def subscription_candidates(feed_id):
    if not report_jobs.ID_PATTERN.fullmatch(feed_id):
        raise ApiError(404, "not_found", "没有这个私人订阅")
    account_id = g.session.account_id
    if request.method == "GET":
        items = feeds.candidates(db(), account_id, feed_id)
        if items is None:
            raise ApiError(404, "not_found", "没有这个私人订阅")
        return jsonify({"items": items})
    _cipher()
    body = request.get_json(silent=True)
    ids = body.get("items") if isinstance(body, dict) else None
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 30
            or any(not isinstance(i, str) or not re.fullmatch(r"[a-f0-9]{64}", i) for i in ids)):
        raise ApiError(400, "bad_request", "请选择 1–30 条内容")
    try:
        feeds.select_candidates(db(), account_id, feed_id, list(dict.fromkeys(ids)))
    except LookupError:
        raise ApiError(404, "not_found", "没有这个私人订阅") from None
    except ValueError as e:
        raise ApiError(409, "conflict", str(e)) from None
    return jsonify({"queued": len(set(ids))}), 202



@bp.route("/subscription-inbox", methods=["GET"], provide_automatic_options=False)
def subscription_inbox():
    kind = request.args.get("kind")
    if kind not in ("podcast", "track"):
        raise ApiError(400, "bad_request", "请选择播客或信息")
    return jsonify({"items": feeds.pending_items(db(), g.session.account_id, kind)})
