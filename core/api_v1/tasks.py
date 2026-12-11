"""/api/v1/tasks：提交、列表、详情、暂停、续跑、取消（D2；约定见 docs/api-v1.md）。

不重复实现：
- 提交走 core/services/direct.DIRECT，跟手机任务（core/remote_tasks.Runner）调的是同一批服务函数，
  拿到的 (状态码, 内容) 跟走旧路由一样，这里只换成统一格式；
- 详情的进度走各类任务的状态服务函数（meeting_run.status、subscription_run.track_status、
  notes_run.progress、review_run.progress）；
- 暂停、续跑、取消走 core/services/job_control，旧路由也调它。
列表问 core/jobs.REGISTRY.list_jobs()。幂等键由 app.py 的公共检查处理，这里不管。
提交的 params 先过 core/api_v1/task_params（白名单、路径沙箱）。详情和错误话里的本机路径由 _scrub 换掉。

E3 加的（手机直连服务端）：
- 组合任务 link、check、report、image_cleanup（REMOTE_KINDS）：在 core/services/remote_run 里跑，复用 core/remote_tasks 的
  校验和执行；落在注册表的 remote 类。进度字段同数据线任务结果（cable_sync.PROGRESS_KEYS）加 child。
- transcribe：开始一批转写（core/services/transcribe_run.start），落在 transcribe 类；语音识别没配好时回 400 asr_unavailable。
- GET /transcribe-queue：等转写的条数和总时长。
新类型的进度放在 MORE_PROGRESS，不进 PROGRESS（D2 的那 4 类单独钉着）。

智能体整理（docs/方案-Spark智能体与折叠综述.md 第 3 节，core/organize_remote）：
- ORGANIZE_KINDS：organize_plan、organize_undo（手机上执行、撤销的整理指令），agent_name（改智能体的名字）、
  fold_digest（手机写好的折叠组综述）。提交时就同步执行完，落在注册表的 organize 类，状态已结束，详情的 progress 带结果。
  内容不对回 400 invalid_request（手机别再交）；写文件出错回 503 store_unavailable（稍后再交）。
"""

from __future__ import annotations

import os
from typing import Any, Callable

from flask import Flask, jsonify, request

from core import jobs
from core import services as core_services
from core import vault as core_vault
from core.api_v1 import task_params
from core.api_v1.errors import ApiError
from core.errors import ServiceError
from core import agent_remote, organize_remote, remarks_remote, vault_remote
from core.services import direct, job_control, remote_run, to_response, transcribe_run

# 提交的 kind → (DirectServices 的方法名, 任务落在注册表的哪一类)。手机任务用到的启动类接口都在这里。
# 方法按名字现取：测试换掉服务函数（meeting_run.start 等）时，这里调到的也是换过的。
SUBMIT_KINDS: dict[str, tuple[str, str]] = {
    "summit": ("run_meeting", "summit"),             # 会议、节目链接的批量处理（/summit/api/run）
    "podcast_update": ("update_podcast", "summit"),  # 播客订阅更新（/summit/api/subscriptions/<id>/update）
    "track": ("track_run", "track"),                 # 信息跟进（/summit/api/track/run）
    "notes": ("notes_run", "notes"),                 # 用勾选的笔记写报告（/insight/api/run）
    "notes_search": ("notes_search", "notes"),       # 按主题检索笔记（/insight/api/search）
    "review": ("review_run", "review"),              # 复盘（/review/api/run）
}

# E3：手机组合任务。提交的 kind → core/remote_tasks.parse_task 的 type。都落在注册表的 remote 类。
# 清理叫 image_cleanup：cleanup 是注册表里数据清理自己的计数类型（只计数、不能从这里提交）
REMOTE_KINDS: dict[str, str] = {
    "link": "link",                # 处理一个链接
    "check": "check",              # 检查订阅，新的直接处理
    "report": "report",            # 按主题自动选材料出报告
    "image_cleanup": "cleanup",    # 数据清理：扫描、按人的选择清理
}
TRANSCRIBE_KIND = "transcribe"     # 开始一批转写（没有字幕的节目）

# 智能体整理：提交即执行完（core/organize_remote.submit），落在注册表的 organize 类
ORGANIZE_KINDS: tuple[str, ...] = (*organize_remote.TYPES, *vault_remote.TYPES, *remarks_remote.TYPES,
                                   *agent_remote.TYPES)
# 保险箱的四种（core/vault_remote）：同样提交即执行完、落在 organize 类；请求体可以带整篇密文，上限见 MAX_VAULT_BODY
VAULT_KINDS: tuple[str, ...] = vault_remote.TYPES
MAX_VAULT_BODY = 50 * 1024 * 1024
SMALL_BODY_MAX = 1024 * 1024   # 同 core/api_v1/app.SMALL_BODY_MAX（app 导入本模块，不能反过来导入）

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

# E3 加的类型：注册表里的类型 → (查进度的 DirectServices 方法名, 给的字段)
MORE_PROGRESS: dict[str, tuple[str, tuple[str, ...]]] = {
    remote_run.JOB_KIND: ("remote_progress", (*remote_run.PROGRESS_KEYS, "child")),
    transcribe_run.JOB_KIND: ("transcribe_status", transcribe_run.STATUS_KEYS),
}


def submit_kinds() -> list[str]:
    return [*SUBMIT_KINDS, *REMOTE_KINDS, TRANSCRIBE_KIND, *ORGANIZE_KINDS]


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


def services_call(fn: Callable[[], Any]) -> tuple[int, Any]:
    """没有请求体的服务函数：返回跟走路由时一样的 (状态码, 内容)。"""
    return core_services.call_direct(lambda _body: fn(), None, body_mode="silent")


def _organize_submit(kind: str, params: dict) -> dict:
    mod = (vault_remote if kind in VAULT_KINDS else remarks_remote if kind in remarks_remote.TYPES
           else agent_remote if kind in agent_remote.TYPES else organize_remote)
    try:
        return mod.submit(kind, params)
    except (organize_remote.PlanError, vault_remote.PlanError, remarks_remote.PlanError) as e:
        raise ApiError(400, "invalid_request", _scrub(str(e))) from None
    except (organize_remote.StoreFailed, vault_remote.StoreFailed, remarks_remote.StoreFailed) as e:
        raise ApiError(503, "store_unavailable", _scrub(str(e))) from None


def _transcribe_start() -> Any:
    """开始一批转写。语音识别没配好回 400 asr_unavailable（话是识别后端给的那句），别的错误同 _call。"""
    status, body = direct.DIRECT.transcribe_start(None)
    if status == 400 and isinstance(body, dict):
        problem = _asr_problem()
        if problem and body.get("error") == problem:
            raise ApiError(400, "asr_unavailable", _scrub(problem))
    if status >= 400:
        _raise_for(status, body)
    return body


def _asr_problem() -> str:
    try:
        return transcribe_run.HOST.get().asr_problem()
    except Exception:  # noqa: BLE001  查不到原因就按普通的 400 回
        return ""


def register(app: Flask) -> None:
    """把任务接口挂到 create_app 做出的应用上（本机入口、设备入口都挂）。"""

    @app.post("/tasks")
    def submit_task():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ApiError(400, "bad_request", "请求体应该是 JSON 对象：{\"kind\": ..., \"params\": {...}}")
        kind, params = data.get("kind"), data.get("params", {})
        if not isinstance(kind, str) or kind not in submit_kinds():
            raise ApiError(400, "unknown_kind", "不认识的任务类型，可用的有：" + "、".join(submit_kinds()))
        if not isinstance(params, dict):
            raise ApiError(400, "bad_request", "params 应该是 JSON 对象")
        if kind not in VAULT_KINDS and (request.content_length or 0) > SMALL_BODY_MAX:
            raise ApiError(413, "payload_too_large", f"请求体超过 {SMALL_BODY_MAX // 1024}KB 上限")
        params = task_params.check(kind, params)   # 白名单 + 路径沙箱，先于服务函数
        if kind in ORGANIZE_KINDS:
            job_kind = organize_remote.JOB_KIND
            body = _organize_submit(kind, params)
        elif kind in REMOTE_KINDS:
            job_kind = remote_run.JOB_KIND
            body = _call("remote_start", REMOTE_KINDS[kind], params)
        elif kind == TRANSCRIBE_KIND:
            job_kind = transcribe_run.JOB_KIND
            body = _transcribe_start()
        else:
            method, job_kind = SUBMIT_KINDS[kind]
            body = _call(method, *_submit_args(kind, params))
        job_id = body.get("job_id") if isinstance(body, dict) else None
        if not isinstance(job_id, str) or not job_id:
            raise ApiError(500, "internal_error", "服务端出错")
        out = {"kind": job_kind, "id": job_id}
        if kind in ORGANIZE_KINDS:
            out["result"] = _scrub(body.get("result"))   # 已经执行完：结果直接带回，不用再查详情
        resp = jsonify(out)
        resp.status_code = 202
        resp.headers["Location"] = f"{request.script_root}/tasks/{job_kind}/{job_id}"
        return resp

    submit_task.max_body = MAX_VAULT_BODY   # 幂等检查放行到这个大小；不是保险箱的任务上面照旧按 1 MB 拦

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
        keys: tuple = PROGRESS_KEYS.get(kind, ())
        if not method and kind in MORE_PROGRESS:
            method, keys = MORE_PROGRESS[kind]
        if kind == organize_remote.JOB_KIND:
            out["progress"] = organize_remote.progress_of(job)
        elif method:
            progress = _call(method, job_id)
            out["progress"] = {k: progress[k] for k in keys if isinstance(progress, dict) and k in progress}
        else:
            out["progress"] = None
        return jsonify(_scrub(out))

    @app.get("/transcribe-queue")
    def transcribe_queue():
        """等转写的条数和总时长：{count, seconds, unknown, text, job_id}。text 是「N 条等转写，共 X 小时」。
        带 detail=1 时另给 items、truncated、asr（transcribe_run.queue_detail，Mac 的原生转写队列用）；不带时跟以前一样。"""
        detail = request.args.get("detail") == "1"
        status, info = services_call(transcribe_run.queue_detail if detail else transcribe_run.queue)
        if status >= 400 or not isinstance(info, dict):
            raise ApiError(500, "internal_error", "服务端出错")
        running = next((j["id"] for j in jobs.REGISTRY.list_jobs()
                        if j["kind"] == transcribe_run.JOB_KIND and not j["done"]), None)
        keys = ("count", "seconds", "unknown", "text") + (("items", "truncated", "asr") if detail else ())
        return jsonify({k: info.get(k) for k in keys} | {"job_id": running})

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
