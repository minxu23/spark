"""/api/v1/tasks：提交、列表、详情、暂停、续跑、取消（D2；约定见 docs/api-v1.md）。

不重复实现：
- 提交走 core/services/direct.DIRECT，跟手机任务（core/remote_tasks.Runner）调的是同一批服务函数，
  拿到的 (状态码, 内容) 跟走旧路由一样，这里只换成统一格式；
- 详情的进度走各类任务的状态服务函数（meeting_run.status、subscription_run.track_status、
  notes_run.progress、review_run.progress）；
- 暂停、续跑、取消走 core/services/job_control，旧路由也调它。
列表问 core/jobs.REGISTRY.list_jobs()。幂等键由 app.py 的公共检查处理，这里不管。
提交的 params 先过 core/api_v1/task_params（白名单、路径沙箱）。详情和错误话里的本机路径由 _scrub 换掉。
"""

from __future__ import annotations

import os
from typing import Any, Callable

from flask import Flask, jsonify, request

from core import jobs
from core import vault as core_vault
from core.api_v1 import task_params
from core.api_v1.errors import ApiError
from core.errors import ServiceError
from core.services import direct, job_control, to_response

# 提交的 kind → (DirectServices 的方法名, 任务落在注册表的哪一类)。手机任务用到的启动类接口都在这里。
# 方法按名字现取：测试换掉服务函数（meeting_run.start 等）时，这里调到的也是换过的。
SUBMIT_KINDS: dict[str, tuple[str, str]] = {
    "summit": ("run_meeting", "summit"),             # 会议、节目链接的批量处理（/summit/api/run）
    "podcast_update": ("update_podcast", "summit"),  # 播客订阅更新（/summit/api/subscriptions/<id>/update）
    "track": ("track_run", "track"),                 # 信息跟进（/summit/api/track/run）
    "notes": ("notes_run", "notes"),                 # 用勾选的笔记写报告（/notes/api/run）
    "notes_search": ("notes_search", "notes"),       # 按主题检索笔记（/notes/api/search）
    "review": ("review_run", "review"),              # 复盘（/review/api/run）
}

# 注册表里的类型 → 查进度的 DirectServices 方法名。没有的类型，详情只给摘要。
PROGRESS = {
    "summit": "meeting_status",
    "track": "track_status",
    "notes": "notes_progress",
    "review": "review_progress",
}

# 详情里 progress 只给这些字段（白名单，不整条转发）。去掉的有 log_file、materials、config 这类带本机路径的。
# 留下的字符串里的本机路径再由 _scrub 换成相对笔记库的写法。
PROGRESS_KEYS = {
    "summit": ("log", "stage", "current", "total", "done", "error", "result", "paused", "pause_after_current"),
    "track": ("log", "stage", "current", "total", "done", "error", "result", "stop_requested", "paused", "brief",
              "selections"),
    "notes": ("kind", "stage", "current", "total", "message", "log", "done", "ok", "error", "result", "topic",
              "focus", "note_count"),
    "review": ("kind", "stage", "done", "ok", "error", "result"),
}

# 服务函数回的状态码 → 统一格式的 code
_CODES = {400: "invalid_request", 404: "task_not_found", 409: "conflict", 429: "busy"}


def _path_prefixes() -> list[tuple[str, str]]:
    """本机路径 → 换成什么。笔记库里的换成相对笔记库的路径，主目录里的换成 ~。长的先换。"""
    pairs: dict[str, str] = {}
    try:
        root = core_vault.vault_root()
    except Exception:  # noqa: BLE001  拿不到笔记库就只换主目录
        root = ""
    home = os.path.expanduser("~")
    for base, short in ((home, "~"), (root, ".")):
        if not base or base == os.sep:
            continue
        for b in {base.rstrip(os.sep), os.path.realpath(base).rstrip(os.sep)}:
            pairs[b + os.sep] = "" if short == "." else short + os.sep
            pairs[b] = short
    return sorted(pairs.items(), key=lambda kv: len(kv[0]), reverse=True)


def _scrub(value: Any, prefixes: list[tuple[str, str]] | None = None) -> Any:
    """回给客户端的内容里去掉本机绝对路径（D1：接口不返回路径）。递归处理 dict、list 里的字符串。"""
    if prefixes is None:
        prefixes = _path_prefixes()
    if isinstance(value, str):
        for old, new in prefixes:
            if old in value:
                value = value.replace(old, new)
        return value
    if isinstance(value, dict):
        return {k: _scrub(v, prefixes) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v, prefixes) for v in value]
    return value


def _raise_for(status: int, body: Any, *, code_400: str = "invalid_request") -> None:
    """服务函数回了错误（状态码 >= 400）：换成统一格式抛出。5xx 不带原话。"""
    if status >= 500:
        raise ApiError(500, "internal_error", "服务端出错")
    message = body.get("error") if isinstance(body, dict) else None
    if not isinstance(message, str) or not message:
        message = "请求出错"
    if message.startswith("请求参数格式不对"):
        message = "请求参数格式不对"   # call_direct 的这句话后面跟着异常原文，不往外带
    code = code_400 if status == 400 else _CODES.get(status, "request_failed")
    raise ApiError(status, code, _scrub(message))


def _call(method: str, *args: Any) -> Any:
    status, body = getattr(direct.DIRECT, method)(*args)
    if status >= 400:
        _raise_for(status, body)
    return body


def _handle(kind: str, job_id: str) -> jobs.JobHandle:
    try:
        return jobs.REGISTRY.handle(kind, job_id)
    except jobs.UnknownJobKind:
        raise ApiError(404, "task_not_found", "没有这个任务") from None


def _summary(kind: str, job_id: str, job: dict) -> dict:
    return {"kind": kind, "id": job_id, "stage": job.get("stage", job.get("phase")),
            "done": bool(job.get("done")), "paused": bool(job.get("paused")),
            "created_at": job.get("created_at")}


def _submit_args(kind: str, params: dict) -> tuple:
    if kind == "podcast_update":
        sub_id = params.get("sub_id")
        if not isinstance(sub_id, str) or not sub_id:
            raise ApiError(400, "invalid_request", "podcast_update 要在 params 里给 sub_id")
        return sub_id, {k: v for k, v in params.items() if k != "sub_id"}
    return (params,)


def register(app: Flask) -> None:
    """把任务接口挂到 create_app 做出的应用上（本机入口、设备入口都挂）。"""

    @app.post("/tasks")
    def submit_task():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ApiError(400, "bad_request", "请求体应该是 JSON 对象：{\"kind\": ..., \"params\": {...}}")
        kind, params = data.get("kind"), data.get("params", {})
        if not isinstance(kind, str) or kind not in SUBMIT_KINDS:
            raise ApiError(400, "unknown_kind", "不认识的任务类型，可用的有：" + "、".join(SUBMIT_KINDS))
        if not isinstance(params, dict):
            raise ApiError(400, "bad_request", "params 应该是 JSON 对象")
        method, job_kind = SUBMIT_KINDS[kind]
        params = task_params.check(kind, params)   # 白名单 + 路径沙箱，先于服务函数
        body = _call(method, *_submit_args(kind, params))
        job_id = body.get("job_id") if isinstance(body, dict) else None
        if not isinstance(job_id, str) or not job_id:
            raise ApiError(500, "internal_error", "服务端出错")
        resp = jsonify({"kind": job_kind, "id": job_id})
        resp.status_code = 202
        resp.headers["Location"] = f"{request.script_root}/tasks/{job_kind}/{job_id}"
        return resp

    @app.get("/tasks")
    def list_tasks():
        return jsonify({"tasks": jobs.REGISTRY.list_jobs()})

    @app.get("/tasks/<kind>/<job_id>")
    def task_detail(kind: str, job_id: str):
        job = _handle(kind, job_id).snapshot()
        if not job:
            raise ApiError(404, "task_not_found", "没有这个任务")
        out = _summary(kind, job_id, job)
        method = PROGRESS.get(kind)
        if method:
            progress = _call(method, job_id)
            keys = PROGRESS_KEYS[kind]
            out["progress"] = {k: progress[k] for k in keys if isinstance(progress, dict) and k in progress}
        else:
            out["progress"] = None
        return jsonify(_scrub(out))

    def _control(action: str) -> Callable[[str, str], Any]:
        def view(kind: str, job_id: str):
            _handle(kind, job_id)
            if not job_control.supports(kind, action):
                raise ApiError(400, "unsupported_action", "这类任务不支持这个操作")
            try:
                getattr(job_control, action)(kind, job_id)   # 现取：跟旧路由调的是同一个函数
            except ServiceError as e:
                body, status = to_response(e)
                _raise_for(status, body, code_400="invalid_state")
            return jsonify({"ok": True})
        view.__name__ = f"task_{action}"
        return view

    for action in job_control.ACTIONS:
        app.add_url_rule(f"/tasks/<kind>/<job_id>/{action}", view_func=_control(action), methods=["POST"])
