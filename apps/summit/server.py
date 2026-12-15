"""
会议整理本地 GUI 服务。

平时由仓库根目录的 spark.py 统一挂在 /summit 下启动（python3 spark.py）。
只调试这一个 app 时在仓库根目录跑：
    python3 -m apps.summit.server
然后打开浏览器访问 http://127.0.0.1:8765
"""

from __future__ import annotations

import contextlib
import html
import html.entities
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, Response, jsonify, request, send_from_directory

from . import pipeline  # noqa: F401  （同时负责把仓库根目录放进 import 路径）
from core import subscriptions_store
from . import tracking
from . import pending_tasks
from . import recording_guide
from . import recording_summaries, recording_groups
from . import recording_grouping, recording_organizer
from . import recording_batch, session_types
from . import output_plan
from . import transcribe_batch
from core import series_fold
from core import sources as core_sources
from core import layout
from core import vault as core_vault
from core import fs_browse
from core import vault_events
from core import web_guard
from core import common_static
from core import jobs as jobs_util
from core import llm as core_llm
from core import llm_config
from core import llm_gate
from core import manifest as core_manifest
from core import model_catalog
from core import settings as core_settings
from core import services
from core.errors import ServiceError
from core.services import item_save
from core.services import job_control
from core.services import meeting_run
from core.services import subscription_run
from core.services import transcribe_run

APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(APP_DIR, "static")
# 默认写进笔记库的 Spark 目录（core/vault.py 统一定义）；笔记库不可用时退回 app 目录。
# 这是没有设置时的内置默认；设置页可以给 Summit / Podcast 跟进 / 信息跟进各设一个
# 输出根目录，运行时用 _default_output_dir() 取。
APP_OUTPUT_FALLBACK = os.path.join(APP_DIR, "output")
DEFAULT_OUTPUT_DIR = core_vault.default_output_dir(APP_OUTPUT_FALLBACK)


def _default_output_dir(module: str = "summit") -> str:
    """请求里没带 output_dir 时用的目录：设置里这个模块的输出目录 > 内置默认。
    module 是 summit / podcast / track（信息跟进的上级目录，下面再建「信息跟进/」）。"""
    return core_settings.output_dir(module, APP_OUTPUT_FALLBACK)


def _kind_module(kind: str) -> str:
    return "podcast" if kind == "podcast" else "track"

app = Flask(__name__, static_folder=None)
web_guard.install(app)
common_static.register(app)

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
ACTIVE_OUTPUT_DIRS: dict[str, str] = {}
# 任务注册表（core/jobs.REGISTRY）：这个 app 的 4 张任务表各登记成一类，/api/activity 从那里数。
# 会议/节目（summit，JOBS）、信息跟进（track，TRACK_JOBS）、转写批次（transcribe，TRANSCRIBE_JOBS）
# 共用 JOBS_LOCK；轻量任务（summit_simple，SIMPLE_JOBS）用 SIMPLE_JOBS_LOCK。
# table 每次现取（测试会 patch.dict 或整个换掉表）；锁别整个替换，登记时就固定了。
jobs_util.REGISTRY.register("summit", table=lambda: JOBS, lock=JOBS_LOCK)


class _Refused(Exception):
    """REGISTRY.start 的 admit 不让启动：带着返回给页面的 (内容, 状态码)。"""

    def __init__(self, body: dict, status: int) -> None:
        super().__init__(body.get("error", ""))
        self.body = body
        self.status = status


def _serve(fn, *args):
    """路由调服务函数（core/services）：成功 jsonify 返回值；ServiceError 按 kind 转回原状态码。
    别的异常照旧交给本 app 的错误处理（字段类型不对回 400 等）。"""
    try:
        return jsonify(fn(*args))
    except ServiceError as e:
        body, status = services.to_response(e)
        return jsonify(body), status


def _conflicting_output_locked(path):
    """Conference-wide filing must exclude writers in any child theme directory."""
    path = os.path.normcase(os.path.realpath(path))
    for active, job in ACTIVE_OUTPUT_DIRS.items():
        if os.path.commonpath((path, active)) in (path, active):
            return job
    return None
JOB_RETENTION_SECONDS = 24 * 3600
MAX_COMPLETED_JOBS = 50
# 会议/节目批量处理（/api/run、podcast 更新）和信息跟进批量处理一路要抓字幕、
# 转写、调模型，同时最多跑这么多个；多了只会互相抢模型额度和网络。主题总结这类
# 单次模型调用的轻量任务不占名额。Podcast 跟进一次勾几个节目就同时起几个任务
# （每个节目一个），名额要够日常一次勾一批节目。
MAX_RUNNING_JOBS = 16
HEAVY_JOBS = jobs_util.JobSlots(MAX_RUNNING_JOBS)
# 单个任务最多处理多少条：一场大会一两百个议题、一个节目几百期都够用，只挡住
# 误把几千条一次塞进来、一跑就是几天还停不下来的情况。
MAX_ENTRIES_PER_JOB = 1000
# 信息跟进一次勾的条数没有上限（逐条处理、逐条保存，随时能停）；超过这么多条时，本批简报只用
# 发表时间最近的这么多篇（tracking.run_batch 的 brief_limit）：几千条塞不进一次模型调用
MAX_TRACK_ITEMS_PER_JOB = 500


@app.errorhandler(TypeError)
@app.errorhandler(ValueError)
@app.errorhandler(AttributeError)
def _bad_request_shape(e):
    """请求 JSON 里字段类型不对（该是字符串的传了数组、该是对象的传了数组）时，
    各处的 .strip() / .items() / .split() 会抛这几种异常。给页面一个能读的 JSON 400，
    而不是一页 HTML 500 让前端的 r.json() 报 Unexpected token；真正的服务端 bug 也走
    这里，所以照常记到日志。"""
    if not request.path.startswith("/api/"):
        raise e
    app.logger.exception("请求处理失败：%s %s", request.method, request.path)
    return jsonify({"error": f"请求参数格式不对：{type(e).__name__}: {str(e)[:200]}"}), 400


@app.errorhandler(subscriptions_store.StoreCorrupt)
def _store_corrupt(e):
    return jsonify({"error": str(e)}), 500


def _prune_jobs_locked(now: float | None = None, table: dict | None = None) -> None:
    """限制内存中的历史任务数量；调用方必须持有 JOBS_LOCK。table 不给就是 JOBS。"""
    jobs_util.prune_finished(JOBS if table is None else table, retention_seconds=JOB_RETENTION_SECONDS,
                             max_completed=MAX_COMPLETED_JOBS, now=now)


def _summit_job(job_id: str) -> jobs_util.JobHandle:
    return jobs_util.REGISTRY.handle("summit", job_id)


def _edit_found(handle: jobs_util.JobHandle, fn, default=None):
    """状态、停止这类接口用：记录不在表里或是空的（同改前的 `if not job`）返回 default，否则在锁里调 fn(记录)。"""
    sentinel = object()
    got = handle.edit(lambda job: fn(job) if job else sentinel, sentinel)
    return default if got is sentinel else got


# ---------------------------------------------------------------------------
# 主题总结 / 手选议题聚焦总结用的轻量任务：跟上面 /api/run 那套 JOBS 比，不需要
# 日志文件、也不需要"同一输出目录同时只能跑一个"这种互斥——就是给一次顶多几十
# 秒的单次 LLM 调用配一个能"停止"的任务壳子，好让界面不用死等一个同步请求。
# ---------------------------------------------------------------------------
SIMPLE_JOBS: dict[str, dict] = {}
SIMPLE_JOBS_LOCK = threading.Lock()
SIMPLE_JOB_RETENTION_SECONDS = 3600
jobs_util.REGISTRY.register("summit_simple", table=lambda: SIMPLE_JOBS, lock=SIMPLE_JOBS_LOCK)


def _prune_simple_jobs_locked(now: float | None = None, table: dict | None = None) -> None:
    jobs_util.prune_finished(SIMPLE_JOBS if table is None else table,
                             retention_seconds=SIMPLE_JOB_RETENTION_SECONDS, now=now)


def _start_simple_job(target, /, *, reserve_dir: str | None = None, **kwargs) -> str | None:
    """启动一个轻量任务：target 是 pipeline 里那种接受 stop_flag 关键字参数的生成函数。
    只支持"停止"，不支持"暂停"——这类操作本质是一次模型调用，暂停了再恢复跟重新
    发一次没有区别，不给这个假选项。

    reserve_dir：任务会写这个目录的 .manifest.json（主题总结要记下标签），跑的期间
    跟 /api/run 一样占住它，免得两边各存一份 manifest 互相覆盖。目录已被占用时
    返回 None。
    """
    job_id = uuid.uuid4().hex
    job = {"done": False, "error": None, "stopped": False, "result": None,
          "stop_requested": False, "created_at": time.time(), "log": []}
    dir_key = os.path.normcase(os.path.realpath(reserve_dir)) if reserve_dir else None
    if dir_key:
        with JOBS_LOCK:
            if _conflicting_output_locked(dir_key):
                return None
            ACTIVE_OUTPUT_DIRS[dir_key] = job_id
    # 锁的顺序同原来：先在 JOBS_LOCK 里占目录、放开，再在 SIMPLE_JOBS_LOCK 里放记录，两把锁不嵌套
    handle = jobs_util.REGISTRY.start("summit_simple", job_id, job,
                                      admit=lambda table: _prune_simple_jobs_locked(table=table))

    def set_(**values) -> None:
        # 记录已经不在表里（测试清了表）就什么都不做
        handle.edit(lambda rec: rec.update(values))

    def stop_flag() -> bool:
        return bool(handle.edit(lambda rec: rec.get("stop_requested", False), False))

    cfg_dict = kwargs.get("config") if isinstance(kwargs.get("config"), dict) else {}
    gate_backend = kwargs.get("backend") or cfg_dict.get("backend") or ""
    gate_api_base = kwargs.get("api_base") or cfg_dict.get("api_base") or ""

    def on_wait() -> None:
        # 跟 /api/run 那几个入口一样：要等闸门时记一行，状态接口能看到在等什么
        handle.edit(lambda rec: rec["log"].append(f"⏳ {llm_gate.WAIT_MESSAGE}"))

    def run():
        try:
            with llm_gate.hold_for(gate_backend, gate_api_base, stop_flag, on_wait=on_wait):
                result = target(stop_flag=stop_flag, **kwargs)
            set_(result=result, done=True)
        except pipeline.Stopped:
            set_(stopped=True, done=True)
        except pipeline.SummarizeError as e:
            set_(error=str(e), done=True)
        except Exception as e:  # noqa: BLE001
            set_(error=f"意外错误：{e}", done=True)
        finally:
            if dir_key:
                with JOBS_LOCK:
                    if ACTIVE_OUTPUT_DIRS.get(dir_key) == job_id:
                        ACTIVE_OUTPUT_DIRS.pop(dir_key, None)
            vault_events.notify("summit_simple_job")

    try:
        # 带上调用线程的闸门持有者身份（同 core/jobs.JobSlots.start）
        threading.Thread(target=llm_gate.carry(run), daemon=True).start()
    except RuntimeError:
        # 线程起不来：把占的目录和登记的任务撤掉，不然这个目录之后的任务全部 409 直到重启
        with SIMPLE_JOBS_LOCK:
            SIMPLE_JOBS.pop(job_id, None)
        if dir_key:
            with JOBS_LOCK:
                if ACTIVE_OUTPUT_DIRS.get(dir_key) == job_id:
                    ACTIVE_OUTPUT_DIRS.pop(dir_key, None)
        raise
    return job_id


@app.route("/api/simple_job_status/<job_id>")
def api_simple_job_status(job_id):
    resp = _edit_found(jobs_util.REGISTRY.handle("summit_simple", job_id), lambda job: jsonify({
        "done": job["done"], "error": job["error"],
        "stopped": job["stopped"], "result": job["result"],
        "log": list(job.get("log") or []),
    }))
    if resp is None:
        return jsonify({"error": "任务不存在"}), 404
    return resp


@app.route("/api/simple_job_stop/<job_id>", methods=["POST"])
def api_simple_job_stop(job_id):
    if not _edit_found(jobs_util.REGISTRY.handle("summit_simple", job_id),
                       lambda job: job.__setitem__("stop_requested", True) or True, False):
        return jsonify({"error": "任务不存在"}), 404
    return jsonify({"ok": True})


@app.route("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.route("/static/<path:fname>")
def static_files(fname):
    return send_from_directory(STATIC_DIR, fname)


@app.route("/api/model_catalog")
def api_model_catalog():
    """模型下拉框里的 Anthropic 模型（官方 / OpenRouter），后台每天刷新，见 core/model_catalog。
    还没有缓存（第一次用）时现拉一次。"""
    return jsonify(model_catalog.catalog(allow_fetch=not os.path.exists(model_catalog.cache_path())))


@app.route("/api/env")
def api_env():
    return jsonify(
        {
            "session_types": session_types.catalog(),
            "claude_cli_found": shutil.which("claude") is not None,
            "anthropic_api_key_in_env": bool(os.environ.get("ANTHROPIC_API_KEY")),
            "anthropic_api_key_in_file": bool(pipeline.read_key_file("anthropic")),
            "openrouter_api_key_in_file": bool(pipeline.read_key_file("openrouter")),
            "keys_dir": pipeline.KEYS_DIR,
            "default_max_transcript_chars": pipeline.DEFAULT_MAX_TRANSCRIPT_CHARS,
            # 页面估算整理稿要调几次模型用的：按时长估文字量，再按后端分块 / 分批的大小算块数
            "speech_estimate": {
                "chunk_chars": pipeline.SPEECH_CHUNK_CHARS,
                "translate_batch_chars": pipeline.TRANSLATE_BATCH_CHARS,
                "chars_per_minute": pipeline.ESTIMATE_CHARS_PER_MINUTE,
            },
            "default_output_dir": _default_output_dir("summit"),
            # 设置页（/settings）里保存的默认值；前端按当前模式挑输出目录、预填模型等
            "defaults": core_settings.app_defaults("api", ("summit", "podcast", "track"), APP_OUTPUT_FALLBACK),
            "ollama_default_host": pipeline.DEFAULT_OLLAMA_HOST,
        }
    )


@app.route("/api/ollama_models", methods=["POST"])
def api_ollama_models():
    data = request.get_json(force=True) or {}
    api_base = (data.get("api_base") or "").strip()
    models = pipeline.list_ollama_models(api_base)
    return jsonify({"models": models})


@app.route("/api/browse_dir", methods=["POST"])
def api_browse_dir():
    data = request.get_json(force=True) or {}
    path = data.get("path") or ""
    try:
        entries = fs_browse.browse_dir_suggestions(path)
    except Exception:  # noqa: BLE001
        entries = []
    return jsonify({"entries": entries})


@app.route("/api/dir_plausible", methods=["POST"])
def api_dir_plausible():
    data = request.get_json(force=True) or {}
    path = data.get("path") or ""
    try:
        plausible = fs_browse.dir_plausible(path)
    except Exception:  # noqa: BLE001
        plausible = False
    return jsonify({"plausible": plausible})


@app.route("/api/discover", methods=["POST"])
def api_discover():
    # 逻辑在 core/services/meeting_run.discover（手机任务也直接调它）；抓取由 _MeetingRunHost.fetch_playlist 提供
    return _serve(meeting_run.discover, request.get_json(force=True) or {})


@app.route("/api/recording_guide", methods=["POST"])
def api_recording_guide():
    data = request.get_json(force=True) or {}
    try:
        source = recording_guide.source_url((data.get("source") or "").strip())
        output_dir = (data.get("output_dir") or "").strip() or _default_output_dir("summit")
        with core_sources.collect_fetch_warnings() as warns:
            directory = recording_guide.recorded_content.discover(source)
        target = recording_guide.guide_directory(output_dir,source)
        with _hold_dir(str(target)):
            previous = recording_guide._json(target/'.recordings.json')
            for key in ('group_overrides', 'overview_track_ids', 'entry_overrides'):
                if key in previous:
                    directory[key] = previous[key]
            result = recording_guide.save(directory, output_dir, (core_settings.output_dir("notes"),))
        result["warnings"] = warns.messages
        result["url"] = result["url"].replace('/summit/', request.script_root + '/', 1)
        if data.get('include_directory'):
            directory = recording_guide.recorded_content.normalize_directory(directory)
            result['directory'] = directory
            result['groups'] = len(recording_groups.groups(directory['recorded_tracks']))
        return jsonify(result)
    except _DirBusy:
        return jsonify({'error':'这个大会或其专题正在处理，请等待完成'}),409
    except (ValueError, OSError, RuntimeError) as e:
        return jsonify({"error": str(e)}), 400


def _guide_summary_model(body: dict, backend: str) -> str:
    """大会导航里填的总结模型优先（重试时用户可能换了模型），没填就用设置里这个后端的总结模型。"""
    chosen = body.get('model')
    if isinstance(chosen, str) and chosen.strip():
        if len(chosen) > 200 or any(c in chosen for c in '\n\r\x00'):
            raise ValueError('模型名称无效')
        return chosen.strip()
    return core_settings.get(f'ai.overall_models.{backend}') or core_settings.model_for(backend)


@app.route("/recordings")
def recordings_guide():
    try:
        source = recording_guide.source_url(request.args.get("source") or "")
        output_dir = (request.args.get("output_dir") or "").strip() or _default_output_dir("summit")
        directory = recording_guide.guide_directory(output_dir, source)
        data = recording_guide._json(directory / '.recordings.json')
        if data.get('source_url') != source or not data.get('recorded_tracks'):
            return '请先在 Summit 的官网专题列表旁生成大会导航。', 404
        data = recording_guide.with_local(data, output_dir, (core_settings.output_dir("notes"),))
        data['api_url'] = request.script_root + '/api/recording_guide'
        data['summary_api_url'] = request.script_root + '/api/recording_summary'
        data['job_api_url'] = request.script_root + '/api/simple_job_status/'
        data['stop_api_url'] = request.script_root + '/api/simple_job_stop/'
        data['groups_api_url'] = request.script_root + '/api/recording_groups'
        data['grouping_api_url'] = request.script_root + '/api/recording_grouping'
        data['organize_api_url'] = request.script_root + '/api/recording_organize'
        backend = core_settings.backend('api')
        data['summary_model'] = '' if backend == 'cli' else (
            core_settings.get(f'ai.overall_models.{backend}') or core_settings.model_for(backend) or '')
        return Response(recording_guide.render(data, request.script_root + '/static/recording-guide.js'), mimetype='text/html')
    except (ValueError, OSError, core_manifest.ManifestCorrupt) as e:
        return str(e), 400


@app.route('/api/recording_batches', methods=['POST'])
def api_recording_batches():
    """Read saved coarse topics, or prepare their entries; never start downloads here."""
    body = request.get_json(force=True) or {}
    try:
        source = recording_guide.source_url(body.get('source') or '')
        output = (body.get('output_dir') or '').strip() or _default_output_dir('summit')
        directory = recording_guide.guide_directory(output, source)
        data = recording_guide._json(directory / '.recordings.json')
        if data.get('source_url') != source or not data.get('recorded_tracks'):
            return jsonify({'error':'请先载入官网专题或生成大会导航'}),404
        result = {'groups':recording_batch.group_options(data)}
        if 'group_ids' in body:
            result.update(recording_batch.select_groups(data,body['group_ids']))
        return jsonify(result)
    except (ValueError,OSError,KeyError) as error:
        return jsonify({'error':str(error)}),400


@app.route('/api/recording_groups', methods=['POST'])
def api_recording_groups():
    body = request.get_json(force=True) or {}
    try:
        source = recording_guide.source_url(body.get('source') or '')
        output_dir = (body.get('output_dir') or '').strip() or _default_output_dir('summit')
        directory = recording_guide.guide_directory(output_dir, source)
        busy = _dir_busy_response(str(directory))
        if busy:
            return busy
        data = recording_guide._json(directory / '.recordings.json')
        if data.get('source_url') != source:
            raise ValueError('请先生成大会导航')
        data['group_overrides'] = recording_grouping.validate(data,body.get('assignments'),body.get('overview_track_ids'))
        if 'overview_track_ids' in body:
            data['overview_track_ids'] = body['overview_track_ids']
        if 'entry_overrides' in body:
            data['entry_overrides'] = recording_grouping.validate_entries(data, body['entry_overrides'])
        with _hold_dir(str(directory)):
            filing = recording_organizer.organize(data=data, output_dir=output_dir,
                                                  materials_roots=(core_settings.output_dir('notes'),))
        vault_events.notify('summit_organize')   # 按专题挪了文件：新路径上出现的算 new
        result = {'organized_files':filing['files']}
        return jsonify(result)
    except _DirBusy:
        return jsonify({'error':'这个大会或其专题正在处理，请等待完成'}),409
    except (ValueError, OSError, KeyError, core_manifest.ManifestCorrupt) as e:
        return jsonify({'error':str(e)}),400


@app.route('/api/recording_grouping', methods=['POST'])
@app.route('/api/recording_organize', methods=['POST'])
def api_recording_layout():
    body = request.get_json(force=True) or {}
    try:
        source = recording_guide.source_url(body.get('source') or '')
        output_dir = (body.get('output_dir') or '').strip() or _default_output_dir('summit')
        directory = recording_guide.guide_directory(output_dir,source)
        data = recording_guide._json(directory/'.recordings.json')
        if data.get('source_url') != source or not data.get('recorded_tracks'):
            raise ValueError('请先生成大会导航')
        args = dict(data=data,output_dir=output_dir,materials_roots=(core_settings.output_dir('notes'),))
        suggesting = request.path.endswith('/recording_grouping')
        if suggesting:
            backend = core_settings.backend('api')
            if backend == 'cli':
                raise ValueError('智能分组请在设置中选择 API 后端')
            model = _guide_summary_model(body, backend)
            config,error = _resolve_llm_config({'backend':backend,'model':model})
            if error:
                return error
            args['config'] = config
        target = recording_grouping.suggest if suggesting else recording_organizer.organize
        job = _start_simple_job(target,reserve_dir=str(directory),**args)
        if job is None:
            return jsonify({'error':'这个大会或其专题正在处理，请等待完成'}),409
        return jsonify({'job_id':job})
    except (ValueError,OSError,core_manifest.ManifestCorrupt) as e:
        return jsonify({'error':str(e)}),400


@app.route('/api/recording_summary', methods=['POST'])
def api_recording_summary():
    data = request.get_json(force=True) or {}
    try:
        source = recording_guide.source_url(data.get('source') or '')
        output_dir = (data.get('output_dir') or '').strip() or _default_output_dir('summit')
        directory = recording_guide.guide_directory(output_dir, source)
        snapshot = recording_guide.recorded_content.normalize_directory(recording_guide._json(directory / '.recordings.json'))
        if snapshot.get('source_url') != source or not snapshot.get('recorded_tracks'):
            raise ValueError('请先生成大会导航')
        if recording_grouping.fragmented(snapshot):
            raise ValueError('官网议程分组过细，请先生成智能分组建议并保存，再生成总结')
        track_id = data.get('track_id') or ''
        if not isinstance(track_id, str) or (track_id and not recording_groups.resolve_group(snapshot['recorded_tracks'], track_id)):
            raise ValueError('专题不存在，请更新目录后重试')
        local = recording_guide.local_materials(output_dir, (core_settings.output_dir('notes'),), directory)
        selected = recording_groups.resolve_group(snapshot['recorded_tracks'], track_id) if track_id else None
        candidates = [selected] if selected else recording_groups.groups(snapshot['recorded_tracks'])
        if not any(recording_summaries.track_inputs(t, local) for t in candidates):
            raise ValueError('所选专题尚无本地文字资料，请先在 Summit 中整理相关议题')
        # These are cross-talk summaries: honor the per-backend summary model.
        backend = core_settings.backend('api')
        if backend == 'cli':
            raise ValueError('大会导航总结请在设置中选择 Anthropic API 或其他 API 后端')
        model = _guide_summary_model(data, backend)
        config, error = _resolve_llm_config({'backend':backend, 'model':model})
        if error:
            return error
        job_id = _start_simple_job(recording_summaries.generate, reserve_dir=str(directory),
                                   data=snapshot, output_dir=output_dir,
                                   materials_roots=(core_settings.output_dir('notes'),),
                                   track_id=track_id, config=config, full_text=data.get('full_text') is True)
        if job_id is None:
            return jsonify({'error':'这个大会正在生成总结，请等待完成'}), 409
        return jsonify({'job_id':job_id, 'model':config['model']})
    except (ValueError, OSError, core_manifest.ManifestCorrupt) as e:
        return jsonify({'error':str(e)}), 400


@app.route("/api/discover_from_text", methods=["POST"])
def api_discover_from_text():
    data = request.get_json(force=True) or {}
    text = data.get("text") or ""
    if not text.strip():
        return jsonify({"error": "请粘贴包含链接的文字"}), 400
    try:
        with core_sources.collect_fetch_warnings() as warns:
            result = pipeline.fetch_entries_from_text(text)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 400
    result["warnings"] = warns.messages
    return jsonify(result)


# --------------------------------------------------------------------------
# 「信息跟进」订阅列表：长期跟踪的信息源，按类别分组。跟上面的 discover 是
# 两回事——discover 是"这个链接现在有什么"，这里是"我在跟哪些链接、分了什么
# 类"，持久化在 subscriptions_store 里（一个 json 文件，不是数据库）。
# --------------------------------------------------------------------------

def _guess_source_type(url: str, discover_result: dict) -> str:
    """标签用的粗分类，不影响实际抓取——真正的分流逻辑在 pipeline.fetch_playlist
    里，这里只是从它的结果里顺手读一下，凑不出来才退到按 URL 猜。"""
    entries = discover_result.get("entries") or []
    if entries and entries[0].get("source_type"):
        return entries[0]["source_type"]
    try:
        if pipeline.parse_youtube_url(url):
            return "youtube"
    except pipeline.NotYouTubeLink:
        pass
    return "unknown"


def _kind(value) -> str:
    """订阅种类：信息跟进（track，默认）或 Podcast 跟进（podcast）。"""
    return subscriptions_store.normalize_kind(value)


_RESERVED_WHAT = {layout.SUMMIT_DIR: "放会议的那一层", layout.SERIES_DIR: "放播客的那一层",
                  layout.TRACK_DIRNAME: "「信息」订阅", layout.LEGACY_TRACK_DIRNAME: "「信息」订阅",
                  layout.BRIEF_DIRNAME: "信息简报"}


def _podcast_folder_problem(folder: str) -> str | None:
    """Podcast 订阅的文件夹会被 process_job 整个当成节目目录写（manifest、总结、
    transcripts/）：不能是根目录、家目录，也不能正好是 会议/、播客/、信息/（老名 信息跟进/）这几层或简报
    （core/layout.RESERVED_NAMES）。新布局的 Spark/ 下（有 会议/ 或 播客/）节目要放进 播客/ 或 会议/，
    不能直接放在 Spark/ 下；老布局照旧放在 Spark/ 下。"""
    folder = os.path.realpath(folder)
    parent = os.path.dirname(folder)
    if parent == folder or os.path.dirname(parent) == parent \
            or folder == os.path.realpath(os.path.expanduser("~")):
        # 根目录、根目录下一层（比如填了 "/" 会变成 /untitled）、家目录
        return f"不能用 {folder} 当节目文件夹"
    name = os.path.basename(folder)
    if name in _RESERVED_WHAT:
        return f"「{name}」是{_RESERVED_WHAT[name]}用的文件夹，节目换个名字吧"
    spark = core_vault.spark_dir()
    if spark and parent == os.path.realpath(spark) and layout.is_layered(parent):
        return f"节目要放在「{layout.SERIES_DIR}/」或「{layout.SUMMIT_DIR}/」下，不能直接放在 Spark/ 下"
    # 剪藏、随手记（core/clips.py、core/jottings.py）各有自己的文件夹，也不能拿来当节目
    from core import clips as core_clips, jottings as core_jottings
    for taken, what in ((os.path.basename(core_clips.CLIPS_DIR), "剪藏"), (os.path.basename(core_clips.PAPERS_DIR), "论文"),
                        (core_jottings.DIRNAME, "随手记")):
        if os.path.basename(folder) == taken:
            return f"「{taken}」是{what}用的文件夹，节目换个名字吧"
    return None


def _new_podcast_problem(output_dir: str, name: str) -> str | None:
    """添加 Podcast 订阅前先查文件夹。原名就是 会议、播客、信息（信息跟进）、简报这几个保留名：直接拒，请用户换个名字
    （不悄悄改成「播客 2」）。别的按 add() 真正会用的文件夹查：名字先按 §2.6 定（去掉「 - Videos」、
    重名加「 Podcast」，core/layout.show_name，subscriptions_store.planned）。"""
    if pipeline.sanitize_filename(name) in _RESERVED_WHAT:
        return _podcast_folder_problem(os.path.join(output_dir, pipeline.sanitize_filename(name)))
    return _podcast_folder_problem(subscriptions_store.planned(output_dir, name, "podcast")[1])


def _sub_host_name(sub: dict) -> str:
    """订阅上记的主持人；没记过的老节目用节目文件夹里记的那份（以前在「临时链接」里填过的）。"""
    if sub.get("host_name"):
        return sub["host_name"]
    try:
        return core_manifest.load(sub.get("folder") or "").get("host_name") or ""
    except Exception:  # noqa: BLE001  文件夹还没有、记录坏了，都当没填
        return ""


@app.route("/api/subscriptions", methods=["GET", "POST"])
def api_subscriptions():
    if request.method == "GET":
        # 逻辑在 core/services/subscription_run.list_subscriptions（手机任务也直接调它）
        return _serve(subscription_run.list_subscriptions, request.args.get("kind"))

    data = request.get_json(force=True) or {}
    kind = _kind(data.get("kind"))
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "请输入链接"}), 400
    category = (data.get("category") or "").strip() or "未分类"
    output_dir = _user_dir(data.get("output_dir") or _default_output_dir(_kind_module(kind)))
    name = (data.get("name") or "").strip()
    # 先查一遍再探测：探测可能要十几秒，重复的没必要白等（add() 里还会在锁内再查一次）
    if any(it.get("url") == url for it in subscriptions_store.list_all(kind)):
        return jsonify({"error": "这个链接已经订阅过了"}), 409

    try:
        result = pipeline.fetch_playlist(url, light=True)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 400

    if not name:
        name = result.get("summit_title") or "Untitled"
    if kind == "podcast":
        problem = _new_podcast_problem(output_dir, name)
        if problem:
            return jsonify({"error": problem}), 400
    try:
        item = subscriptions_store.add(
            url=url, name=name, category=category, output_dir=output_dir,
            source_type=_guess_source_type(url, result), auto_check=data.get("auto_check", True) is not False,
            kind=kind, skip_shorts=data.get("skip_shorts") is True,
        )
    except subscriptions_store.DuplicateSubscription:
        return jsonify({"error": "这个链接已经订阅过了"}), 409
    item = dict(item, total_count=len(result.get("entries") or []))
    return jsonify(item)


@app.route("/api/subscriptions/<sub_id>", methods=["PATCH", "DELETE"])
def api_subscription_detail(sub_id):
    if request.method == "DELETE":
        if not subscriptions_store.delete(sub_id):
            return jsonify({"error": "没有这条订阅"}), 404
        return jsonify({"ok": True})

    data = request.get_json(force=True) or {}
    patch = {}
    if "name" in data:
        patch["name"] = (data.get("name") or "").strip()
    if "category" in data:
        patch["category"] = (data.get("category") or "").strip() or "未分类"
    if data.get("folder"):
        folder = _user_dir(data["folder"])
        current = subscriptions_store.get(sub_id)
        if current and current.get("kind") == "podcast":
            # 更新节目时按 输出目录/节目名 交给 process_job，它会把节目名再过一遍
            # sanitize_filename——文件夹名要先是"过完之后的样子"，不然两边对不上
            folder = os.path.join(os.path.dirname(folder), pipeline.sanitize_filename(os.path.basename(folder)))
            problem = _podcast_folder_problem(folder)
            if problem:
                return jsonify({"error": problem}), 400
        patch["folder"] = folder
    if "auto_check" in data:
        if not isinstance(data["auto_check"], bool):
            return jsonify({"error": "auto_check 应该是 true/false"}), 400
        patch["auto_check"] = data["auto_check"]
    if "dialogue" in data:
        if not isinstance(data["dialogue"], bool):
            return jsonify({"error": "dialogue 应该是 true/false"}), 400
        patch["dialogue"] = data["dialogue"]
    if "skip_shorts" in data:
        if not isinstance(data["skip_shorts"], bool):
            return jsonify({"error": "skip_shorts 应该是 true/false"}), 400
        patch["skip_shorts"] = data["skip_shorts"]
    if "host_name" in data:
        if not isinstance(data["host_name"], str):
            return jsonify({"error": "host_name 应该是文字"}), 400
        patch["host_name"] = "、".join(pipeline.parse_host_names(data["host_name"]))
    if "url" in data:
        if not isinstance(data["url"], str) or not data["url"].strip():
            return jsonify({"error": "订阅地址不能为空"}), 400
        url = data["url"].strip()
        current = subscriptions_store.get(sub_id)
        if not current:
            return jsonify({"error": "没有这条订阅"}), 404
        if url != current.get("url"):
            # 换了地址就跟添加订阅一样先探测一遍：打不开的不存，来源类型（RSS / Substack /
            # YouTube…）也按新地址重新认，检查新内容时才会走对的抓取方式
            if any(it.get("url") == url and it.get("id") != sub_id
                   for it in subscriptions_store.list_all(current.get("kind"))):
                return jsonify({"error": "这个链接已经订阅过了"}), 409
            try:
                result = pipeline.fetch_playlist(url, light=True)
            except Exception as e:  # noqa: BLE001
                return jsonify({"error": f"新地址打不开：{e}"}), 400
            patch["url"] = url
            patch["source_type"] = _guess_source_type(url, result)
            # 换了源：旧源的积压界线不套到新源上（下次检查按新源重新算，tracking.first_check_cutoff）
            patch["backlog_cutoff"], patch["backlog_skip"] = "", []
    try:
        item = subscriptions_store.update(sub_id, patch)
    except subscriptions_store.DuplicateSubscription:
        return jsonify({"error": "这个链接已经订阅过了"}), 409
    if not item:
        return jsonify({"error": "没有这条订阅"}), 404
    return jsonify(item)


@app.route("/api/subscriptions/<sub_id>/check", methods=["POST"])
def api_subscription_check(sub_id):
    # 逻辑在 core/services/subscription_run.check（手机任务也直接调它）
    return _serve(subscription_run.check, sub_id, request.get_json(silent=True))


@app.route("/api/subscriptions/check_all", methods=["POST"])
def api_subscriptions_check_all():
    # 打开「信息跟进」页面时触发的那一轮——每条订阅探测是一次网络请求（RSS/
    # sitemap），逐条跑的话订阅一多（十几条）就要等上十几秒，界面上跟卡住了
    # 一样。探测之间互不依赖，并发跑更合理；个别源打不开也不影响其他源
    # （tracking.check 自己兜住了异常，不会让整批失败）。
    #
    # 只查打开了"自动检查"的订阅；其余的要用户在订阅管理里手动点「检查」。
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}   # 老页面不带请求体（当信息跟进）；带了别的形状也一样
    all_items = subscriptions_store.list_all(_kind(data.get("kind")))
    items = [it for it in all_items if it.get("auto_check", True)]
    skipped = len(all_items) - len(items)
    if not items:
        return jsonify({"results": [], "skipped": skipped})
    with ThreadPoolExecutor(max_workers=min(8, len(items))) as pool:
        results = list(pool.map(lambda it: tracking.check(it, folder_busy=_active_job_for_dir), items))
    return jsonify({"results": results, "skipped": skipped})


@app.route("/api/subscriptions/auto_check", methods=["POST"])
def api_subscriptions_auto_check():
    """批量开关"自动检查"——订阅管理里整个类别一起勾/一起取消用。"""
    data = request.get_json(force=True) or {}
    ids = [str(i) for i in (data.get("ids") or []) if i]
    value = data.get("auto_check")
    if not ids or not isinstance(value, bool):
        return jsonify({"error": "需要 ids 和 auto_check（true/false）"}), 400
    return jsonify({"changed": subscriptions_store.set_auto_check(ids, value)})


@app.route("/api/subscriptions/<sub_id>/ignore", methods=["POST"])
def api_subscription_ignore(sub_id):
    data = request.get_json(force=True) or {}
    ids = [str(i) for i in (data.get("entry_ids") or []) if i]
    if not ids:
        return jsonify({"error": "没有要忽略的条目"}), 400
    if not subscriptions_store.ignore(sub_id, ids):
        return jsonify({"error": "没有这条订阅"}), 404
    return jsonify({"ok": True, "ignored": len(ids)})


def _podcast_sub(sub_id):
    sub = subscriptions_store.get(sub_id)
    if not sub:
        return None, (jsonify({"error": "没有这条订阅"}), 404)
    if sub.get("kind") != "podcast":
        return None, (jsonify({"error": "只有 Podcast 订阅有输出计划"}), 400)
    return sub, None


@app.route("/api/subscriptions/<sub_id>/plan", methods=["GET"])
def api_subscription_plan(sub_id):
    """输出计划：保存的计划 + 这个节目的全部单集（带处理/忽略状态）。?refresh=1 重新抓单集列表。"""
    sub, err = _podcast_sub(sub_id)
    if err:
        return err
    try:
        episodes = output_plan.episode_list(sub, refresh=request.args.get("refresh") == "1")
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"读取节目单集列表失败：{e}"}), 400
    return jsonify({"plan": sub.get("plan"), "episodes": episodes,
                    "messages": sub.get("plan_messages") or []})


@app.route("/api/subscriptions/<sub_id>/plan/discuss", methods=["POST"])
def api_subscription_plan_discuss(sub_id):
    """跟模型讨论一轮输出计划。body：{messages: [{role, content}], plan, 后端/模型参数}。"""
    sub, err = _podcast_sub(sub_id)
    if err:
        return err
    data = request.get_json(force=True) or {}
    messages = data.get("messages") if isinstance(data.get("messages"), list) else []
    llm, err = _resolve_llm_config(data)
    if err:
        return err
    if (data.get("overall_model") or "").strip():
        llm = dict(llm, model=data["overall_model"].strip())
    held = llm_gate.try_hold_for(llm["backend"], llm.get("api_base", ""))
    if held is None:
        return jsonify({"error": llm_gate.BUSY_MESSAGE}), 409
    try:
        with held:
            got = output_plan.discuss(sub, messages, data.get("plan") or sub.get("plan"), llm)
    except output_plan.PlanError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"模型调用失败：{e}"}), 502
    return jsonify(got)


@app.route("/api/subscriptions/<sub_id>/plan", methods=["PUT"])
def api_subscription_plan_save(sub_id):
    """保存输出计划。计划外、没处理过的期数放进忽略列表，计划里的移出忽略列表。
    返回 {plan, to_run: 计划里还没处理的期数, ignored: 忽略列表长度}；开始处理由前端调 /update。"""
    sub, err = _podcast_sub(sub_id)
    if err:
        return err
    data = request.get_json(force=True) or {}
    try:
        episodes = output_plan.episode_list(sub)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"读取节目单集列表失败：{e}"}), 400
    plan = output_plan.normalize_plan(data.get("plan"), {e["id"] for e in episodes})
    if not plan["groups"] or not output_plan.planned_ids(plan):
        return jsonify({"error": "计划里没有选中任何一期"}), 400
    ignored, to_run = output_plan.apply_ignores(sub, plan, episodes)
    messages = data.get("messages") if isinstance(data.get("messages"), list) else None
    saved = subscriptions_store.set_plan(sub_id, plan, ignored, messages)
    if not saved:
        return jsonify({"error": "没有这条订阅"}), 404
    return jsonify({"plan": saved.get("plan"), "to_run": to_run, "ignored": len(saved.get("ignored_ids") or [])})


@app.route("/api/subscriptions/podcast_candidates", methods=["POST"])
def api_podcast_candidates():
    """输出目录下以前用「临时链接」处理过、还没订阅的节目：找每个子文件夹里的
    .manifest.json，content_type 是 series、记着来源链接的就算。按文件夹名当订阅名，
    订阅后的文件夹正好就是这个文件夹，已经处理过的单集照样算已处理。"""
    data = request.get_json(force=True) or {}
    output_dir = _user_dir(data.get("output_dir") or _default_output_dir("podcast"))
    subs = subscriptions_store.list_all("podcast")
    taken_folders = {os.path.normcase(os.path.realpath(s["folder"])) for s in subs}
    taken_urls = {s["url"] for s in subs}
    out, manual = [], []
    try:
        folders = [os.path.join(output_dir, n) for n in sorted(os.listdir(output_dir))]
    except OSError as e:
        return jsonify({"error": f"读不了输出目录：{e}"}), 400
    if layout.is_layered(output_dir):
        # 输出目录是分层的 Spark/（设置里自己填的）：播客在 播客/ 下（按名字订阅时 default_folder 会找到它）
        series = os.path.join(output_dir, layout.SERIES_DIR)
        folders += [os.path.join(series, n) for n in sorted(os.listdir(series))] if os.path.isdir(series) else []
    for folder in folders:
        name = os.path.basename(folder)
        if name in layout.RESERVED_NAMES:   # 会议/、播客/、信息/（信息跟进/）这几层和剪藏、论文、笔记不是节目
            continue
        if not os.path.isfile(os.path.join(folder, ".manifest.json")):
            continue
        try:
            manifest = core_manifest.load(folder)
        except Exception:  # noqa: BLE001 —— 读不出来的跳过，不影响别的
            continue
        url = manifest.get("source_url") or ""
        if manifest.get("content_type") != "series" or not url.startswith(("http://", "https://")):
            continue
        # 文件夹名要跟"按名字算出来的文件夹"一致，订阅后才会落回同一个文件夹
        if pipeline.sanitize_filename(name) != name:
            continue
        if os.path.normcase(os.path.realpath(folder)) in taken_folders or url in taken_urls:
            continue
        item = {"name": name, "url": url, "episodes": len(manifest.get("entries") or {})}
        # 批量导入按行解析时会去掉名称开头的列表符号、末尾的冒号逗号——这种文件夹名
        # 填进去就会变成另一个名字、订到一个新文件夹，只能用「添加订阅」单独加
        if _parse_bulk_subscription_lines(f"{name} : {url}") != [(name, url)]:
            manual.append(item)
        else:
            out.append(item)
    return jsonify({"candidates": out, "manual": manual})


SEARCH_UPDATES_MODEL_LIMIT = 400   # 交给模型按话题挑的最多这么多条（按日期取最近的）

SEARCH_UPDATES_PROMPT = """下面是用户订阅的节目/信息源里的单集和文章（编号｜来源｜日期｜标题｜一句话小结｜话题）。
用户想找：{query}

挑出跟用户要找的内容相关的条目（按意思判断，不要只看字面：比如"RSI"也包括"递归自我改进"
"recursive self-improvement"）。每条一行，格式：编号 | 为什么相关（15 个字以内）。
按相关程度从高到低排。一条都不相关就只输出：无

条目：
{items}
"""


_CN_NUM = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
           "十": 10, "十一": 11, "十二": 12}
_UNIT_DAYS = {"天": 1, "日": 1, "周": 7, "星期": 7, "礼拜": 7, "月": 30, "年": 365}
_TIME_RE = re.compile(
    r"(?:最近|近|过去|这)?\s*(?:(\d+|十[一二]?|[一两二三四五六七八九])\s*个?\s*(半)?|(半)\s*个?)\s*(天|日|周|星期|礼拜|月|年)(半)?(?:以来|内|里|来)?"
    r"|(今年|本年|这个月|本月|这周|本周)(?:以来|内|里)?")
# 时间说完剩下的"相关的节目"这类口头话，不是话题本身
_FILLER_RE = re.compile(r"^(?:关于|和|跟|与|有关)\s*|\s*(?:(?:相关|有关)的?)?(?:所有的?)?(?:节目|单集|播客|内容|文章|视频|更新)?\s*$")


def _parse_time_phrase(query: str) -> tuple[int | None, str, str]:
    """从话题里认出"最近半年""近三个月""今年以来"这类时间说法。
    返回 (天数 或 None, 认出来的原文, 去掉时间和口头话之后的话题)。"""
    m = _TIME_RE.search(query)
    if not m:
        return None, "", query.strip()
    if m.group(6):
        today = time.localtime()
        word = m.group(6)
        if word in ("今年", "本年"):
            days = today.tm_yday
        elif word in ("这个月", "本月"):
            days = today.tm_mday
        else:
            days = today.tm_wday + 1
    else:
        unit = _UNIT_DAYS[m.group(4)]
        if m.group(3):                      # "半年""半个月"
            days = unit // 2
        else:
            n = int(m.group(1)) if m.group(1).isdigit() else _CN_NUM[m.group(1)]
            days = n * unit + (unit // 2 if m.group(2) or m.group(5) else 0)   # "一个半月""一年半"
    rest = (query[:m.start()] + " " + query[m.end():]).strip()
    rest = _FILLER_RE.sub("", rest).strip(" ，,的")
    return max(1, days), m.group(0).strip(), rest


def _vault_paths(path: str) -> dict:
    """处理过的笔记在笔记库里的相对位置：read_path 给 /read 阅读页（相对 Spark/），
    vault_path 给笔记洞察写报告（相对库根目录）。不在库里就留空。"""
    if not path:
        return {"read_path": "", "vault_path": ""}
    real = os.path.realpath(path)
    out = {}
    for key, base in (("read_path", core_vault.spark_dir()), ("vault_path", core_vault.vault_root())):
        base = os.path.realpath(base)
        out[key] = os.path.relpath(real, base).replace(os.sep, "/") if real.startswith(base + os.sep) else ""
    return out


def _collect_update_items(kind: str, new_entries: list) -> list[dict]:
    """某一种订阅下的全部"更新"：处理过的（读各订阅文件夹的 manifest，带小结）+ 前端
    检查出来、还没处理的新条目（只有标题和日期）。"""
    subs = {s["id"]: s for s in subscriptions_store.list_all(kind)}
    items = []
    for sub in subs.values():
        try:
            rows = core_manifest.load(sub["folder"])["entries"]
        except Exception:  # noqa: BLE001 —— 文件夹还没有/记录坏了，就当没有处理过的
            continue
        for eid, r in rows.items():
            if not r.get("ok"):
                continue
            summary = r.get("summary") or {}
            note = r.get("note_relative_path") or r.get("relative_path") or r.get("speech_relative_path")
            items.append({
                "sub_id": sub["id"], "show": sub["name"], "id": eid, "status": "processed",
                "title": (r.get("entry") or {}).get("title") or "", "date": pipeline.row_publish_date(r),
                "tldr": summary.get("tldr") or "", "topics": summary.get("topics") or [],
                "url": (r.get("entry") or {}).get("url") or "",
                "path": os.path.join(sub["folder"], note) if note else "",
                **_vault_paths(os.path.join(sub["folder"], note) if note else ""),
            })
    processed = {(it["sub_id"], it["id"]) for it in items}
    for e in new_entries or []:
        sub = subs.get(str(e.get("sub_id") or "")) if isinstance(e, dict) else None
        if not sub or (sub["id"], str(e.get("id") or "")) in processed:
            continue   # 页面上的检查结果比记录旧：已经处理过的不再当成新的列一遍
        date = str(e.get("publish_date") or "")
        items.append({
            "sub_id": sub["id"], "show": sub["name"], "id": str(e.get("id") or ""), "status": "new",
            "title": str(e.get("title") or ""), "date": date if re.fullmatch(r"\d{8}", date) else "",
            "tldr": "", "topics": [], "url": str(e.get("url") or ""), "path": "",
            "read_path": "", "vault_path": "",
            "duration": float(e.get("duration") or 0),   # 页面估整理稿要调几次模型用
        })
    return items


@app.route("/api/subscriptions/search_updates", methods=["POST"])
def api_search_updates():
    """「找单集 / 找内容」标签页：按时间范围 + 话题筛单集/文章。话题交给模型按意思挑
    （use_model），不用模型时按关键词匹配标题/小结/话题。"""
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "请求内容应该是一个对象"}), 400
    kind = _kind(data.get("kind"))
    try:
        days = max(0, int(data.get("days") or 0))
    except (TypeError, ValueError):
        return jsonify({"error": "days 应该是整数"}), 400
    if not isinstance(data.get("query") or "", str):
        return jsonify({"error": "query 应该是文字"}), 400
    query = (data.get("query") or "").strip()
    # 话题里写了"最近半年"这类时间，就以它为准，而不是下拉框
    said_days, said_time, query = _parse_time_phrase(query)
    if said_days:
        days = said_days
    items = _collect_update_items(kind, data.get("new_entries") if isinstance(data.get("new_entries"), list) else [])

    if days:
        cutoff = time.strftime("%Y%m%d", time.localtime(time.time() - days * 86400))
        # 没有日期的新条目（YouTube 列表不给日期）一定比处理过的最新一期还新，照样算最近的
        items = [it for it in items
                 if (it["date"] and it["date"] >= cutoff) or (not it["date"] and it["status"] == "new")]
    # 新的在前；没日期的"新条目"放最前面（它们一定比处理过的新），没日期的处理过的放最后
    items.sort(key=lambda it: it["date"] or ("99999999" if it["status"] == "new" else ""), reverse=True)
    considered = len(items)
    note = ""
    if query and data.get("use_model", True):
        cfg, err = _resolve_llm_config(data, True)
        if err:
            return err
        if len(items) > SEARCH_UPDATES_MODEL_LIMIT:
            note = f"范围内有 {len(items)} 条，只让模型看了最近的 {SEARCH_UPDATES_MODEL_LIMIT} 条；缩小时间范围可以看全"
            items = items[:SEARCH_UPDATES_MODEL_LIMIT]
        lines = "\n".join(
            f"{i}｜{it['show']}｜{pipeline.fmt_publish_date(it['date']) or '日期不详'}｜{it['title']}"
            f"｜{it['tldr'] or '（还没处理，只有标题）'}｜{'、'.join(it['topics'])}"
            for i, it in enumerate(items, 1))
        held = llm_gate.try_hold_for(cfg["backend"], cfg.get("api_base", ""))
        if held is None:
            return jsonify({"error": llm_gate.BUSY_MESSAGE}), 409
        try:
            with held:
                raw = pipeline.summarize(
                    SEARCH_UPDATES_PROMPT.format(query=query, items=lines), cfg["backend"],
                    api_key=cfg["api_key"], model=cfg["model"], api_base=cfg["api_base"],
                    max_tokens=4000, timeout=300)
        except Exception as e:  # noqa: BLE001
            return jsonify({"error": f"模型筛选失败：{e}"}), 502
        picked, seen = [], set()
        # 模型偶尔会写成表格 "| 3 | 理由 |" 或列表 "3. 理由"，都认
        for line in raw.splitlines():
            m = re.match(r"^\s*\|?\s*(\d+)\s*[|｜.、:：)）]\s*(.*?)\s*\|?\s*$", line)
            if m and 1 <= int(m.group(1)) <= len(items) and int(m.group(1)) not in seen:
                seen.add(int(m.group(1)))
                picked.append(dict(items[int(m.group(1)) - 1], reason=m.group(2).strip()))
        items = picked
        if not items and raw.strip() and raw.strip() != "无":
            note = "模型的回复没能解析出结果，换个说法再试试"
    elif query:
        terms = [t.lower() for t in re.split(r"[\s,，、]+", query) if t]
        def hay(it):
            return " ".join([it["title"], it["tldr"], it["show"], *it["topics"]]).lower()
        items = [it for it in items if any(t in hay(it) for t in terms)]
    return jsonify({"items": items, "considered": considered, "note": note,
                    "days": days, "time_said": said_time, "topic": query})


# 更新时照搬给 process_job 的那些选项（规则在 core/services/subscription_run.py，这里留原名给别处用）
_PODCAST_UPDATE_PASSTHROUGH = subscription_run.PODCAST_UPDATE_PASSTHROUGH


@app.route("/api/subscriptions/<sub_id>/update", methods=["POST"])
def api_subscription_update(sub_id):
    """Podcast 跟进：把这个节目的新单集（或者 entry_ids 指定的那几期）交给跟「临时
    链接」同一套逐期处理，写进节目文件夹、刷新节目总结。返回任务 id，进度照旧
    走 /api/status。逻辑在 core/services/subscription_run.update_podcast（手机任务也直接调它）。"""
    return _serve(subscription_run.update_podcast, sub_id, request.get_json(force=True) or {})


# 「信息跟进」的一次批量处理：逐条小结 + 本批简报。跟 /api/run 共用
# ACTIVE_OUTPUT_DIRS——每个涉及的订阅文件夹都要占住，免得和别的任务同时写
# 同一份 manifest。
_ENTRY_ID_RE = meeting_run.ENTRY_ID_RE   # 规则在 core/services/meeting_run.py，会议任务也用

TRACK_JOBS: dict[str, dict] = {}
TRACK_LOG_MAX_LINES = 1000
# 停止标记是记录里的 stop_requested、暂停标记是 paused（键名同 JobHandle 和会议任务）。
# 暂停在条目之间生效（tracking.run_batch 的 pause_flag）；暂停中占着 HEAVY_JOBS 名额和订阅文件夹
# （后台线程还活着，同 JobSlots 的说明），只让出 Ollama 闸门（同会议任务的 wait_if_paused）。
jobs_util.REGISTRY.register("track", table=lambda: TRACK_JOBS, lock=JOBS_LOCK)


@app.route("/api/track/run", methods=["POST"])
def api_track_run():
    # 逻辑在 core/services/subscription_run.track_run（手机任务也直接调它）；后台线程见 _SubscriptionHost.start_track_worker
    return _serve(subscription_run.track_run, request.get_json(force=True) or {})


@app.route("/api/track/status/<job_id>")
def api_track_status(job_id):
    # 逻辑在 core/services/subscription_run.track_status（手机任务也直接调它）
    return _serve(subscription_run.track_status, job_id)


@app.route("/api/track/jobs")
def api_track_jobs():
    """还在跑的信息跟进任务——页面刷新后靠这个重新接上进度和停止按钮。"""
    with JOBS_LOCK:
        running = [{"job_id": jid, "created_at": job["created_at"], "current": job["current"],
                    "total": job["total"], "selections": job["selections"], "brief": job.get("brief", True),
                    "paused": job.get("paused", False)}
                   for jid, job in TRACK_JOBS.items() if not job["done"]]
    running.sort(key=lambda j: j["created_at"], reverse=True)
    return jsonify({"jobs": running})


# 停止、暂停、续跑：规则在 core/services/job_control（/api/v1/tasks 也调它）。
# 暂停同会议任务：已结束、正在停止、过了最后一个暂停点的不能暂停；续跑总回 ok；已结束的也能停止。
@app.route("/api/track/stop/<job_id>", methods=["POST"])
def api_track_stop(job_id):
    return _serve(job_control.cancel, "track", job_id)


@app.route("/api/track/pause/<job_id>", methods=["POST"])
def api_track_pause(job_id):
    return _serve(job_control.pause, "track", job_id)


@app.route("/api/track/resume/<job_id>", methods=["POST"])
def api_track_resume(job_id):
    return _serve(job_control.resume, "track", job_id)


@app.route("/api/subscriptions/rename_category", methods=["POST"])
def api_subscriptions_rename_category():
    data = request.get_json(force=True) or {}
    old = (data.get("old") or "").strip()
    new = (data.get("new") or "").strip()
    if not old or not new:
        return jsonify({"error": "类别名不能为空"}), 400
    return jsonify({"renamed": subscriptions_store.rename_category(old, new, _kind(data.get("kind")))})


_BULK_LINE_LEADING_RE = re.compile(r"^[\s*\-•]+")
_BULK_NAME_TRAILING_RE = re.compile(r"[\s:：,，]+$")


class BadOpml(ValueError):
    pass


_OPML_HEAD_RE = re.compile(
    r"(<\?xml[^>]*\?>\s*)?(<!--.*?-->\s*|<!DOCTYPE[^>\[]*>\s*)*<opml\b", re.IGNORECASE | re.DOTALL)
_XML_BUILTIN_ENTITIES = {"amp;", "lt;", "gt;", "quot;", "apos;"}


def _xml_char_ok(cp: int) -> bool:
    return cp in (0x9, 0xA, 0xD) or 0x20 <= cp <= 0xD7FF or 0xE000 <= cp <= 0xFFFD or 0x10000 <= cp <= 0x10FFFF


def _fix_xml_ampersand(m: "re.Match") -> str:
    ref = m.group(1)
    if not ref:
        return "&amp;"
    if ref.startswith("#"):
        # &#0;、&#xD800; 这种 XML 不允许的字符，一个就会让整份解析失败——换成替换符
        digits = ref[2:-1] if ref[1] in "xX" else ref[1:-1]
        if len(digits) > 8:  # 再长就不可能是合法码点了（也免得 int() 碰上超长数字串报错）
            return "\ufffd"
        cp = int(digits, 16 if ref[1] in "xX" else 10)
        return m.group(0) if _xml_char_ok(cp) else "\ufffd"
    if ref in _XML_BUILTIN_ENTITIES:
        return m.group(0)
    # HTML5 的实体表（&AMP;、&NewLine; 也在里面）；认不出来的当成普通文字
    chars = html.entities.html5.get(ref)
    return "".join(f"&#{ord(c)};" for c in chars) if chars else "&amp;" + ref


def _parse_opml(text: str) -> list[tuple[str, str]] | None:
    """RSS 阅读器导出的 OPML：每个带 xmlUrl 的 <outline> 是一个订阅源。不是 OPML
    返回 None（交给按行解析）。"""
    # 去掉开头的 BOM 和空白；<opml 前面只允许 XML 声明、注释（多长都行）和 DOCTYPE。
    # 不能放宽成"开头一段里出现 <opml"：以 <https://…> 开头、正文里提到 <opml> 的
    # 普通链接清单会被当成 OPML、解析失败、整批 400。
    text = (text or "").lstrip("\ufeff").strip()
    if not _OPML_HEAD_RE.match(text):
        return None
    if re.search(r"<!ENTITY|<!DOCTYPE[^>]*\[", text, re.IGNORECASE):
        # OPML 用不着 DTD；带内部子集/实体定义的一律不认，免得被拿来做实体展开。
        # 光秃秃的 <!DOCTYPE opml> 无害（ElementTree 不会去取外部 DTD），照常解析。
        raise BadOpml("OPML 里不能带实体定义（<!ENTITY> / <!DOCTYPE ... [ ]>）")
    import xml.etree.ElementTree as ET
    # 粘进来的已经是解码好的文字，声明里的 encoding（ISO-8859-1、UTF-16…）不再
    # 算数；留着的话按 UTF-8 重新编码后再让解析器按声明解码，中文会变乱码。
    text = re.sub(r"^<\?xml[^>]*>", "", text)
    # 手工编辑过的 OPML 常有没转义的 &（A&B），还有从网页上抄来的 &nbsp; 之类 HTML
    # 实体——XML 只认五个内置实体和数字引用：HTML 实体换成数字引用，其余的 & 补成 &amp;
    text = re.sub(r"&(#[0-9]+;|#x[0-9A-Fa-f]+;|[A-Za-z][A-Za-z0-9]*;)?", _fix_xml_ampersand, text)
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        # 看着是 OPML 却解析不了，别退回按行拆——那样会把 <outline ...> 整行当成订阅名
        raise BadOpml(f"OPML 解析失败：{e}") from e
    out = []
    for node in root.iter("outline"):
        url = (node.get("xmlUrl") or "").strip()
        if url.startswith(("http://", "https://")):
            out.append(((node.get("title") or node.get("text") or "").strip(), url))
    return out


def _parse_bulk_subscription_lines(text: str) -> list[tuple[str, str]]:
    """把粘贴进来的一段"名称 : 链接"文本拆成 (name, url) 列表，一行一条——复用
    core.sources.extract_urls 找链接（不用自己再写一遍 URL 正则），链接前面剩下
    的部分当名称，顺手去掉列表符号（*/-）和末尾的冒号/逗号。名称留空也认，这时
    交给 /api/subscriptions 的探测逻辑去补一个标题。一行有多个链接只取第一个——
    这个格式本来就是"一行一条订阅"，不是"一行一堆链接"。
    """
    opml = _parse_opml(text)
    if opml is not None:
        return opml
    results = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        urls = core_sources.extract_urls(line)
        if not urls:
            continue
        url = urls[0]
        idx = line.find(url)
        name = line[:idx] if idx > 0 else ""
        name = _BULK_LINE_LEADING_RE.sub("", name)
        name = _BULK_NAME_TRAILING_RE.sub("", name).strip()
        results.append((name, url))
    return results


MAX_BULK_SUBSCRIPTIONS = 300


@app.route("/api/subscriptions/bulk", methods=["POST"])
def api_subscriptions_bulk():
    """批量导入订阅：粘贴一段"名称 : 链接"（或者干脆只有链接）的文本，一行一条，
    统一分到同一个类别。每条各自探测（跟单条添加走的是同一段 discover 逻辑），
    互不影响——链接打不开的那几条会在 failed 里给出原因，不会因为几条失败就
    拖累其它成功的。已经订阅过的链接直接跳过，不重复添加。
    """
    data = request.get_json(force=True) or {}
    text = data.get("text") or ""
    category = (data.get("category") or "").strip() or "未分类"
    output_dir = _user_dir(data.get("output_dir") or _default_output_dir(_kind_module(_kind(data.get("kind")))))

    try:
        lines = _parse_bulk_subscription_lines(text)
    except BadOpml as e:
        return jsonify({"error": str(e)}), 400
    if not lines:
        return jsonify({"error": "没有从这段文字里找到任何链接"}), 400

    auto_check = data.get("auto_check", True) is not False
    kind = _kind(data.get("kind"))
    if len(lines) > MAX_BULK_SUBSCRIPTIONS:
        return jsonify({"error": f"一次最多导入 {MAX_BULK_SUBSCRIPTIONS} 条，这次有 {len(lines)} 条"}), 400

    existing_urls = {it["url"] for it in subscriptions_store.list_all(kind)}
    failed = []
    todo = []
    for name, url in lines:
        if url in existing_urls:
            failed.append({"name": name, "url": url, "error": "已经订阅过了，跳过"})
            continue
        existing_urls.add(url)  # 这批文本内部也可能有重复行
        todo.append((name, url))

    def probe(line):
        name, url = line
        try:
            return name, url, pipeline.fetch_playlist(url, light=True), None
        except Exception as e:  # noqa: BLE001
            return name, url, None, str(e)

    # 探测互不依赖，并发跑：一份 OPML 动辄几十上百个源，逐条等要好几分钟
    added = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for name, url, result, error in pool.map(probe, todo):
            if error:
                failed.append({"name": name, "url": url, "error": error})
                continue
            final_name = name or result.get("summit_title") or "Untitled"
            if kind == "podcast":
                problem = _new_podcast_problem(output_dir, final_name)   # 同单条添加
                if problem:
                    failed.append({"name": final_name, "url": url, "error": problem})
                    continue
            try:
                item = subscriptions_store.add(
                    url=url, name=final_name, category=category,
                    output_dir=output_dir, source_type=_guess_source_type(url, result), auto_check=auto_check,
                    kind=kind,
                )
            except subscriptions_store.DuplicateSubscription:
                # 探测这段时间里别的请求先加上了
                failed.append({"name": name, "url": url, "error": "已经订阅过了，跳过"})
                continue
            added.append(item)

    return jsonify({"added": added, "failed": failed})


_FETCH_LIMIT = 2 * 1024 * 1024
_FETCH_SLOT = threading.BoundedSemaphore(1)


@app.post("/api/fetch_subtitle")
def api_fetch_subtitle():
    """Mac 公共订阅补取。只接收视频 ID，不借用私人登录，也不复用或写入私人字幕缓存。"""
    if request.remote_addr not in ("127.0.0.1", "::1"):
        return "", 403
    request.max_content_length = 256
    data = request.get_json(silent=True)
    vid = data.get("video_id") if isinstance(data, dict) else None
    if not isinstance(vid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid) or len(data) != 1:
        return "", 400
    if not _FETCH_SLOT.acquire(blocking=False):
        return "", 429
    try:
        with tempfile.TemporaryDirectory(prefix="spark-fetch-") as directory:
            status = {}
            result = pipeline.download_subtitle(vid, directory, tracking.YOUTUBE_LANG_PREFS,
                                                status=status, cookies=pipeline.NO_COOKIES)
            if not result:
                return "", 429 if status.get("reason") == "rate_limited" else 422
            lang = result["lang"]
            if not re.fullmatch(r"(?:en|zh)(?:-[A-Za-z0-9]{2,8})?", lang):
                return "", 422
            # 只打开本轮目录中与视频、语言完全相符的文件。不要转发下载器返回的任意路径。
            path = os.path.join(directory, f"{vid}.{lang}.vtt")
            if os.path.islink(path) or not os.path.isfile(path):
                return "", 422
            with open(path, "rb") as f:
                raw = f.read(_FETCH_LIMIT + 1)
            if len(raw) > _FETCH_LIMIT:
                return "", 413
            if not raw.strip():
                return "", 422
            return Response(raw, mimetype="text/vtt", headers={"Content-Language": lang, "Cache-Control": "no-store"})
    except Exception:  # 下载器的错误可能包含有时效的链接，不传给客户端
        return "", 502
    finally:
        _FETCH_SLOT.release()


@app.route("/api/subtitle_langs", methods=["POST"])
def api_subtitle_langs():
    data = request.get_json(force=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "缺少视频链接"}), 400
    try:
        result = pipeline.fetch_subtitle_languages(url)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 400
    return jsonify(result)


@app.route("/api/existing_summary", methods=["POST"])
def api_existing_summary():
    """给「重新发现」流程用：这个标题对应的输出目录下有没有一份真实的旧总结。
    前端用它来决定要不要露出"沿用/重新生成"这个选择——原来这个选择只在走
    「导入目录」时才会出现，但后端沿用与否的判断跟走没走导入无关，靠的是
    manifest 里有没有真实总结；不露出这个探测，重新粘贴同一个链接、发现新
    议题、开始生成，会在用户完全不知情的情况下沿用旧总结，不把新议题纳入。
    """
    data = request.get_json(force=True) or {}
    summit_title = (data.get("summit_title") or "").strip()
    output_dir = _user_dir(data.get("output_dir") or _default_output_dir(
        "summit" if data.get("content_type", "summit") == "summit" else "podcast"))
    if not summit_title:
        return jsonify({"has_overall_summary": False})
    try:
        has = pipeline.probe_overall_summary(output_dir, summit_title)
    except Exception:  # noqa: BLE001
        # 探测失败（权限、路径异常等）不该挡住正常发现流程，退回"没有旧总结"，
        # 大不了这次多问一句/多生成一次，比直接报错中断更安全。
        has = False
    return jsonify({"has_overall_summary": has})


@app.route("/api/agenda_order", methods=["POST"])
def api_agenda_order():
    data = request.get_json(force=True) or {}
    agenda_url = (data.get("agenda_url") or "").strip()
    if not agenda_url:
        return jsonify({"error": "请输入会议议程页面链接"}), 400
    entries = data.get("entries") or []
    if not isinstance(entries, list) or len(entries) > MAX_ENTRIES_PER_JOB:
        return jsonify({"error": "议题列表不合法或过大"}), 400
    entries = [{"id": str(e.get("id") or ""), "title": str(e.get("title") or "")[:1000]}
               for e in entries if isinstance(e, dict) and e.get("id")]
    try:
        with core_sources.collect_fetch_warnings() as warns:
            result = pipeline.fetch_agenda_order(agenda_url, entries=entries)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"抓取/解析议程页面失败：{e}"}), 400
    if not result.get("matched"):
        return jsonify({"error": ("已读取官方议程，但没有可靠匹配到当前列表中的议题，请检查视频标题是否与议程相符"
                                  if result.get("source") == "fnvirtual" else
                                  "没有在这个页面里找到可匹配的视频链接，暂不支持这种议程页面结构")}), 400
    result["warnings"] = warns.messages
    return jsonify(result)


def _user_dir(path: str) -> str:
    """前端填的目录：展开 ~、转成绝对路径。不展开的话 "~/笔记" 会在服务的当前目录下
    建出一个字面叫 "~" 的文件夹，同目录互斥的检查也认不出它跟展开后的路径是同一处。"""
    return os.path.realpath(os.path.abspath(os.path.expanduser(path.strip())))


def _active_job_for_dir(output_dir: str) -> str | None:
    """检查某个输出目录是否正有任务在跑（按规范化路径匹配 /api/run 里维护的
    ACTIVE_OUTPUT_DIRS），避免和"导入目录""按日期重命名"这类直接读写同一批文件的
    操作并发冲突（manifest 同时写、文件正被改名时又被处理流程读写）。
    """
    with JOBS_LOCK:
        return _conflicting_output_locked(_user_dir(output_dir))


class _DirBusy(Exception):
    def __init__(self, job_id: str):
        super().__init__(job_id)
        self.job_id = job_id


@contextlib.contextmanager
def _hold_dir(output_dir: str):
    """「导入目录」「按日期重命名」这类同步操作期间占住目录：光检查不占住的话，
    重命名跑着（要给缺日期的条目逐个请求 yt-dlp，可能几分钟）时「开始生成」照样能通过
    检查，两边各持一份 manifest 互相整份覆盖，文件还正被改名。"""
    key = os.path.normcase(_user_dir(output_dir))
    token = "sync:" + uuid.uuid4().hex
    with JOBS_LOCK:
        busy = _conflicting_output_locked(key)
        if busy:
            raise _DirBusy(busy)
        ACTIVE_OUTPUT_DIRS[key] = token
    try:
        yield
    finally:
        with JOBS_LOCK:
            if ACTIVE_OUTPUT_DIRS.get(key) == token:
                ACTIVE_OUTPUT_DIRS.pop(key, None)


def _dir_busy_response(output_dir: str):
    """这个目录正有生成任务在写 .manifest.json 时，其它也要写它的操作先别动——
    两边各拿一份 manifest 各自保存，后保存的会把先保存的改动整份冲掉。"""
    if _active_job_for_dir(output_dir):
        return jsonify({"error": "这个目录正在生成中，等任务结束后再试"}), 409
    return None


def _recording_context(path):
    """Restore conference tools for both a root task and one of its theme folders."""
    from pathlib import Path
    folder = Path(path).resolve()
    for root in (folder,folder.parent):
        data = recording_guide._json(root/'.recordings.json')
        if not data.get('recorded_tracks') or not data.get('source_url'):
            continue
        data = recording_guide.recorded_content.normalize_directory(data)
        query = urllib.parse.urlencode({'source':data['source_url'],'output_dir':str(root.parent)})
        return {'source_url':data['source_url'],'output_dir':str(root.parent),
                'url':request.script_root+'/recordings?'+query,
                'agenda_count':len(data['recorded_tracks']),
                'group_count':len(recording_groups.groups(data['recorded_tracks']))}
    return None


@app.route("/api/import_dir", methods=["POST"])
def api_import_dir():
    """导入一个此前已经生成过的输出目录（本机之前跑过，或者从别处拷贝过来的），
    默认直接从目录记录还原；待完成会议传 refresh_source 时，使用保存的来源链接
    刷新完整列表，再合并本地记录，交给前端沿用「选择议题」开始的整套流程——用来重试失败项、补生成小结/演讲稿、
    或者单纯重新生成一遍大会/节目总结。
    """
    data = request.get_json(force=True) or {}
    path = (data.get("path") or "").strip()
    if not path:
        return jsonify({"error": "请输入要导入的输出目录路径"}), 400
    path = _user_dir(path)
    try:
        with _hold_dir(path):
            result = pipeline.import_output_directory(path)
            # 待完成会议需要完整议程；manifest 只包含曾尝试处理过的条目。
            if data.get("refresh_source") and result.get("source_url"):
                try:
                    fresh = pipeline.fetch_playlist(result["source_url"], light=True)
                    if not isinstance(fresh.get("entries"), list):
                        raise RuntimeError("来源没有返回有效议题列表")
                    # 议题成员及顺序以来源为准；只合并仍在来源中的议题的本地信息。
                    # 本地独有的记录和文件保留在磁盘，但不补回已从播放列表移除的视频。
                    local = {e["id"]: e for e in result["entries"]}
                    merged = []
                    seen = set()
                    for entry in fresh["entries"]:
                        if entry["id"] in seen:
                            continue
                        seen.add(entry["id"])
                        merged.append({**local.get(entry["id"], {}), **entry})
                    result["entries"] = merged
                    result["source_refreshed"] = True
                    note = pipeline.untitled_skip_note(fresh.get("skipped_untitled") or 0)
                    if note:
                        result["skipped_untitled_note"] = note
                except Exception as e:
                    result["refresh_warning"] = f"完整议题列表刷新失败，暂时载入本地记录：{e}"
    except _DirBusy as busy:
        return jsonify({
            "error": "这个目录正有任务在运行，请等它完成或停止后再导入",
            "active_job_id": busy.job_id,
        }), 409
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 400
    result['recording_context'] = _recording_context(path)
    return jsonify(result)


@app.route("/api/rename_by_date", methods=["POST"])
def api_rename_by_date():
    """把某个播客/访谈类节目输出目录里已经生成好的文档，从编号命名批量改成
    播出日期前缀命名；纯本地改名 + 修正 manifest/链接/README，不需要 API Key。
    """
    data = request.get_json(force=True) or {}
    output_dir = (data.get("output_dir") or "").strip()
    content_type = data.get("content_type") or None
    if content_type not in ("summit", "series", None):
        content_type = None
    if not output_dir:
        return jsonify({"error": "缺少输出目录"}), 400
    output_dir = os.path.realpath(os.path.abspath(os.path.expanduser(output_dir)))
    if not os.path.isdir(output_dir):
        return jsonify({"error": "输出目录不存在"}), 400
    try:
        with _hold_dir(output_dir):
            result = pipeline.rename_series_by_date(output_dir, content_type=content_type)
        vault_events.notify("summit_rename")   # 改名就是挪到新路径：算 new
    except _DirBusy as busy:
        return jsonify({
            "error": "这个目录正有任务在运行，请等它完成或停止后再重命名",
            "active_job_id": busy.job_id,
        }), 409
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 400
    return jsonify(result)


def _run_job(job_id: str, params: dict):
    handle = _summit_job(job_id)
    # 记录本身：日志文件、输出目录这些启动时就定好的字段从这里读；改记录都走句柄
    job = handle.edit(lambda rec: rec)
    if job is None:
        raise KeyError(job_id)

    def finish(apply=None) -> None:
        """收尾：apply(记录) 之后标结束、放开目录，在同一次加锁里做完。
        记录已经不在表里（测试清了表）时照样对这份记录收尾、放开目录（同原来）。"""
        def close(rec: dict) -> bool:
            if apply is not None:
                apply(rec)
            _mark_done_locked(job_id, rec)
            return True
        if not handle.edit(close, False):
            with JOBS_LOCK:
                close(job)

    def append_log_file(message: str) -> None:
        path = job.get("log_file")
        if not path:
            return
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
        except OSError:
            pass  # 日志落盘失败不能阻断正文生成任务

    def progress_cb(kw: dict):
        message = kw.get("log")

        def apply(rec: dict) -> None:
            if message is not None:
                rec["log"].append(message)
                rec["log"] = rec["log"][-500:]
            if "stage" in kw:
                rec["stage"] = kw["stage"]
            if "current" in kw:
                rec["current"] = kw["current"]
            if "total" in kw:
                rec["total"] = kw["total"]
        handle.edit(apply)   # 记录已经不在表里就什么都不做
        if message is not None:
            append_log_file(message)

    def stop_flag():
        return handle.should_stop()

    def pause_flag():
        def apply(rec: dict) -> bool:
            # Only the worker polls this at entry boundaries, after saving the current entry.
            if rec.get("pause_after_current") and not rec.get("stop_requested"):
                rec["pause_after_current"] = False
                rec["paused"] = True
            return rec.get("paused", False)
        return handle.edit(apply, False)

    # 用的是 Ollama 地址时整个任务占着它的闸门（core/llm_gate）；等的时候能被停掉
    gate = contextlib.ExitStack()
    try:
        try:
            gate.enter_context(llm_gate.hold_for(
                params["backend"], params.get("api_base", ""), stop_flag,
                on_wait=lambda: progress_cb({"log": f"⏳ {llm_gate.WAIT_MESSAGE}"})))
        except pipeline.Stopped:
            message = "收到停止指令，任务还没开始（一直在等 Ollama）"
            progress_cb({"log": message, "stage": "stopped"})
            finish(lambda rec: rec.update(result={
                "output_dir": rec.get("task_out_dir") or params["output_base_dir"],
                "rows": [], "failed_entries": [], "stopped": True,
                "unprocessed_entries": params["entries"], "log_file": rec.get("log_file")}))
            return
        # 抓取遇到内网地址时的提醒（每个主机一次）写进任务日志，跟其它 ⚠️ 一样显示
        with core_sources.collect_fetch_warnings(lambda m: progress_cb({"log": f"⚠️ {m}"})):
            processor = pipeline.process_job
            if params.get('batch_groups'):
                def processor(**kwargs):
                    return recording_batch.process_job(batches=params['batch_groups'],
                                                       batch_root=job['task_out_dir'],
                                                       do_topic_summary=params.get('do_topic_summary', False),**kwargs)
            result = processor(
                summit_title=params["summit_title"],
                source_url=params["source_url"],
                collection=params.get("collection"),
                entries=params["entries"],
                output_base_dir=params["output_base_dir"],
                backend=params["backend"],
                api_key=params.get("api_key", ""),
                model=params.get("model", ""),
                api_base=params.get("api_base", ""),
                overall_model=params.get("overall_model", ""),
                max_transcript_chars=params.get("max_transcript_chars", pipeline.DEFAULT_MAX_TRANSCRIPT_CHARS),
                lang_prefs=params["lang_prefs"],
                do_summary=params["do_summary"],
                do_overall_summary=params.get("do_overall_summary", params["do_summary"]),
                regenerate_summary=params.get("regenerate_summary", True),
                do_speaker_label=params.get("do_speaker_label", False),
                do_speech_script=params.get("do_speech_script", False),
                speech_lang_mode=params.get("speech_lang_mode", "bilingual"),
                skip_existing=params.get("skip_existing", True),
                index_title=params.get("index_title"),
                host_name=params.get("host_name") or "",
                topic_plan=params.get("topic_plan"),
                agenda_order_map=params.get("agenda_order_map") or None,
                content_type=params.get("content_type", "summit"),
                summary_length=params.get("summary_length", "medium"),
                stop_flag=stop_flag,
                pause_flag=pause_flag,
                progress_cb=progress_cb,
            )
        result["log_file"] = job.get("log_file")
        finish(lambda rec: rec.update(result=result))
    except Exception as e:  # noqa: BLE001
        message = f"❌ 任务失败：{e}"

        def failed(rec: dict) -> None:
            rec["error"] = str(e)
            rec["log"].append(message)
        finish(failed)
        append_log_file(message)
    finally:
        gate.close()
        try:
            for path in job.get('pending_paths') or [job['task_out_dir']]:
                pending_tasks.finish(path, job, job.get("pending_state_path"))
        except (OSError, ValueError) as e:
            append_log_file(f"⚠️ 待完成会议清单更新失败：{type(e).__name__}")
        # 上面两处都没走到（比如 BaseException），兜底收尾
        if not handle.edit(lambda rec: rec.get("done") or _mark_done_locked(job_id, rec) or True, False):
            with JOBS_LOCK:
                if not job.get("done"):
                    _mark_done_locked(job_id, job)
        _maybe_auto_transcribe()   # 闸门已经放了；设置里没打开自动转写时什么都不做


def _mark_done_locked(job_id: str, job: dict) -> None:
    """标记任务结束并同时释放它占用的输出目录——两件事必须在同一次加锁里做完：
    前端一看到 done 就可能马上对同一目录发起下一个任务（比如"重试失败项"），
    这时目录还被占着就会莫名其妙地收到 409。调用方必须持有 JOBS_LOCK。"""
    job["done"] = True
    job["paused"] = False
    job["pause_after_current"] = False
    job["finished_at"] = time.time()
    output_key = job.get("output_key")
    if output_key and ACTIVE_OUTPUT_DIRS.get(output_key) == job_id:
        ACTIVE_OUTPUT_DIRS.pop(output_key, None)
    vault_events.notify("summit_job")   # 只入队就返回，在 JOBS_LOCK 里调也不卡


def _resolve_llm_config(data: dict, needs_llm: bool = True):
    """解析请求里的后端/Key/模型参数（规则见 core/llm_config）。
    返回 (config_dict, None) 或 (None, (jsonify_payload, status_code))。"""
    try:
        return llm_config.resolve(data, default_backend="api", needs_llm=needs_llm), None
    except llm_config.ConfigError as e:
        return None, (jsonify({"error": str(e)}), 400)


# 原任务配置快照的规则在 core/services/meeting_run.py（config_snapshot），这里留原名给别处用。
_public_api_base = meeting_run.public_api_base
_config_snapshot = meeting_run.config_snapshot
# _resolve_job_llm_config 报错时说的后端名
_BACKEND_NAMES = {"api": "Anthropic API", "openrouter": "OpenRouter",
                  "openai_compatible": "第三方 OpenAI 兼容 API", "ollama": "本地 Ollama",
                  "cli": "Claude Code CLI"}


def _job_config(job_id: str) -> tuple[dict | None, tuple[dict, int] | None]:
    """按 from_job 找原任务的配置快照。返回 (快照（附带 task_out_dir）, None) 或 (None, (错误, 状态码))。"""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        config = dict(job["config"]) if job and job.get("config") else None
        task_out_dir = (job.get("result") or {}).get("output_dir") or job.get("task_out_dir") if job else None
    if not job:
        return None, ({"error": "原任务的记录已经不在了（服务重启过或已过期），没法按原配置处理；"
                                "请在上方表单确认 AI 后端和输出目录后重新开始"}, 404)
    if not config:
        return None, ({"error": "这个任务是旧版本发起的，没有记下当时的 AI 后端/模型/输出目录，"
                                "没法按原配置处理；请在上方表单确认配置后重新开始"}, 409)
    config["task_out_dir"] = task_out_dir
    return config, None


def _resolve_job_llm_config(config: dict, api_key: str, model: str, needs_llm: bool = True):
    """用原任务快照里的后端/模型 + 这次请求带来的 API Key 解析模型配置。
    找不到 Key 时把错误说清楚：后端是原任务的，Key 要在表单里补。"""
    try:
        return llm_config.resolve({"backend": config["backend"], "api_key": api_key,
                                   "api_base": config["api_base"], "model": model},
                                  default_backend="api", needs_llm=needs_llm), None
    except llm_config.ConfigError as e:
        name = _BACKEND_NAMES.get(config["backend"], config["backend"])
        return None, ({"error": f"{e}。原任务用的是 {name}，API Key 不会随任务保存——请在上方表单"
                                f"「AI 后端与成本」里填上 {name} 的 Key 后再点一次（其它配置仍按原任务）"}, 400)


def _apply_summary_job_config(data: dict):
    """主题总结的两个入口共用：请求带了 from_job（刷新后恢复的卡片）就把输出目录/标题/
    类型换成原任务的。返回 (data, 快照或 None, flask 错误响应或 None)。"""
    from_job = data.get("from_job")
    if not from_job or not isinstance(from_job, str):
        return data, None, None
    config, err = _job_config(from_job)
    if err:
        body, code = err
        return data, None, (jsonify(body), code)
    data = {**data, "summit_title": config["summit_title"], "content_type": config["content_type"],
            "output_dir": config["task_out_dir"] or data.get("output_dir") or ""}
    return data, config, None


_model_log_lines = meeting_run.model_log_lines


def _summary_llm_config(data: dict, job_config: dict | None):
    """主题总结和大会总结一样是跨议题综合：原任务填了「大会总结用的模型」就用它，没填退回主模型。"""
    if job_config:
        cfg, err = _resolve_job_llm_config(job_config, data.get("api_key") or "",
                                           job_config["overall_model"] or job_config["model"])
        if err:
            body, code = err
            return None, (jsonify(body), code)
        return cfg, None
    return _resolve_llm_config(data, needs_llm=True)


@app.route("/api/run", methods=["POST"])
def api_run():
    body, status = _launch_run(request.get_json(force=True) or {})
    return jsonify(body), status


def _init_manifest(folder: str, top: dict) -> None:
    """目录里还没有处理记录时建一份空的（entries 空，加上 top 里的顶层键）。
    短事务里（拿着锁）再看一次文件在不在：这期间别人已经建了就不动。"""
    def init(m: dict) -> None:
        if not os.path.exists(core_manifest.path(folder)):
            m.update(top)

    core_manifest.update(folder, init)


def _launch_run(data: dict) -> tuple[dict, int]:
    """启动一个会议/节目处理任务，返回 (响应内容, 状态码)。
    /api/run、podcast 订阅的「更新」、待完成会议的「重试」共用；逻辑在 core/services/meeting_run.start。"""
    try:
        return meeting_run.start(data), 200
    except ServiceError as e:
        return services.to_response(e)


class _MeetingRunHost:
    """core/services/meeting_run 要的会议任务实现（MeetingRunHost）。每个方法现取本模块的全局：
    测试会整个换掉 HEAVY_JOBS、_resolve_llm_config、MAX_ENTRIES_PER_JOB。"""

    def job_config(self, from_job: str) -> dict:
        config, err = _job_config(from_job)
        if err:
            raise services.error_from_response(*err)
        return config

    def resolve_llm(self, data: dict, needs_llm: bool) -> dict:
        # _resolve_llm_config 出错时用 jsonify 包返回内容；手机任务直接调时没有请求上下文，这里补一个应用上下文
        with app.app_context():
            cfg, err = _resolve_llm_config(data, needs_llm)
            if err:
                resp, code = err
                raise services.error_from_response(resp.get_json(), code)
        return cfg

    def resolve_job_llm(self, config: dict, api_key: str, model: str, needs_llm: bool) -> dict:
        cfg, err = _resolve_job_llm_config(config, api_key, model, needs_llm)
        if err:
            raise services.error_from_response(*err)
        return cfg

    def max_entries(self) -> int:
        return MAX_ENTRIES_PER_JOB

    def default_max_transcript_chars(self) -> int:
        return pipeline.DEFAULT_MAX_TRANSCRIPT_CHARS

    def default_output_dir(self, module: str) -> str:
        return _default_output_dir(module)

    def plan_layout(self, output_base_dir, summit_title, entries, collection, content_type, do_topic_summary) -> dict:
        try:
            plan = recording_batch.partition(output_base_dir,summit_title,entries,collection) if content_type == 'summit' else None
            batch_groups = plan['batches'] if plan and (len(plan['batches']) > 1 or do_topic_summary) else None
            collection = None if batch_groups else (plan['batches'][0]['collection'] if plan else
                         recording_groups.collection_for(output_base_dir, summit_title, entries, collection))
        except ValueError as e:
            raise ServiceError(str(e)) from e
        if batch_groups:
            summit_title = plan['title']
            entries = [e for batch in batch_groups for e in batch['entries']]
        summit_title = recording_groups.canonical_title(summit_title, collection)
        task_out_dir = plan['root'] if batch_groups else pipeline.summit_output_path(output_base_dir, summit_title, collection)
        return {"summit_title": summit_title, "collection": collection, "entries": entries,
                "batch_groups": batch_groups, "task_out_dir": task_out_dir,
                "source_url": (plan['batches'][0]['source_url'] if plan and not batch_groups else '')}

    def topic_groups(self, raw):
        return output_plan.topic_groups(raw)

    def pending_state_path(self):
        return str(pending_tasks.STATE_PATH) if pending_tasks.STATE_PATH else None

    def admit(self, table: dict, output_key: str, job_id: str) -> None:
        # 在 JOBS_LOCK 里（REGISTRY.start）：清旧记录、查目录冲突、占名额、占目录，次序同原来
        _prune_jobs_locked(table=table)
        active_job_id = _conflicting_output_locked(output_key)
        if active_job_id:
            raise ServiceError("同一输出目录已有任务正在运行，请等待其完成或停止后再试", "conflict",
                               active_job_id=active_job_id)
        # 名额在这里占：前面同目录冲突的 409 更具体，先报那个
        if not HEAVY_JOBS.try_acquire():
            raise ServiceError(HEAVY_JOBS.busy_message(), "busy")
        ACTIVE_OUTPUT_DIRS[output_key] = job_id   # 跟放记录在同一次加锁里

    def prepare(self, job: dict, params: dict) -> None:
        batch_groups = params.get('batch_groups')
        if batch_groups:
            job['pending_paths'] = []
            for batch in batch_groups:
                os.makedirs(batch['output_dir'],exist_ok=True)
                if not os.path.exists(os.path.join(batch['output_dir'],'.manifest.json')):
                    _init_manifest(batch['output_dir'],{'content_type':'summit','collection':batch['collection'],
                        'source_url':batch['source_url'] or params['source_url']})
                child_config = _config_snapshot({**params,'summit_title':recording_groups.canonical_title('',batch['collection']),
                    'collection':batch['collection'],'source_url':batch['source_url'] or params['source_url'],
                    'do_overall_summary':False})
                pending_tasks.remember(batch['output_dir'],child_config,batch['entries'])
                job['pending_paths'].append(batch['output_dir'])
        else:
            pending_tasks.remember(job["task_out_dir"], job["config"], params["entries"])

    def unregister(self, job_id: str, output_key: str) -> None:
        _unregister_job(job_id, output_key)

    def release_slot(self) -> None:
        HEAVY_JOBS.release()

    def start_worker(self, job_id: str, params: dict) -> None:
        HEAVY_JOBS.start(_run_job, job_id, params)

    def fetch_playlist(self, url: str) -> dict:
        return pipeline.fetch_playlist(url)

    def untitled_skip_note(self, count: int) -> str:
        return pipeline.untitled_skip_note(count)


# 启动时登记（决定 6）：core/ 不 import apps/，由这里把实现交给服务函数
meeting_run.register(_MeetingRunHost())


class _SubscriptionHost:
    """core/services/subscription_run 要的订阅类任务实现（SubscriptionHost）。每个方法现取本模块的全局：
    测试会换掉 tracking 的函数、HEAVY_JOBS、_launch_run、MAX_TRACK_ITEMS_PER_JOB。"""

    def sub_host_name(self, sub: dict) -> str:
        return _sub_host_name(sub)

    def check(self, item: dict, fresh: bool) -> dict:
        # 订阅文件夹正有任务在跑时，检查不往处理记录里补分类（tracking._backfill_categories）
        return tracking.check(item, fresh=fresh, folder_busy=_active_job_for_dir)

    def podcast_folder_problem(self, folder: str):
        return _podcast_folder_problem(folder)

    def heavy_busy(self):
        # 只看不占：联网拉单集列表之前先挡一次。真正占名额还在 _launch_run 的 admit 里
        return HEAVY_JOBS.busy_message() if HEAVY_JOBS.running >= HEAVY_JOBS.limit else None

    def podcast_entries(self, sub: dict) -> dict:
        return tracking.podcast_entries(sub)

    def list_entries(self, sub: dict) -> dict:
        return tracking.list_entries(sub)

    def find_new(self, sub: dict, entries: list, only_newer: bool = False) -> list:
        return tracking.find_new(sub, entries, only_newer=True) if only_newer else tracking.find_new(sub, entries)

    def planned_ids(self, plan: dict) -> list:
        return output_plan.planned_ids(plan)

    def index_title(self, folder: str, name):
        return (pipeline._read_summit_title_from_readme(folder)
                if pipeline._existing_summary_path(folder) else name) or None

    def launch_run(self, payload: dict) -> dict:
        body, status = _launch_run(payload)
        if status != 200:
            raise services.error_from_response(body, status)
        return body

    def resolve_llm(self, data: dict) -> dict:
        # 同 _MeetingRunHost.resolve_llm：出错时 jsonify 要应用上下文，手机任务直接调时补一个
        with app.app_context():
            cfg, err = _resolve_llm_config(data)
            if err:
                resp, code = err
                raise services.error_from_response(resp.get_json(), code)
        return cfg

    def user_dir(self, path: str) -> str:
        return _user_dir(path)

    def default_output_dir(self, module: str) -> str:
        return _default_output_dir(module)

    def default_max_transcript_chars(self) -> int:
        return pipeline.DEFAULT_MAX_TRANSCRIPT_CHARS

    def max_track_items(self) -> int:
        return MAX_TRACK_ITEMS_PER_JOB

    def admit_track(self, table: dict, keys: list, job_id: str) -> None:
        # 在 JOBS_LOCK 里（REGISTRY.start）：先查目录冲突，再清旧记录，最后占名额、占目录。
        # 名额放在最后占：占了之后到放进记录之间不再有会抛异常的步骤，admit 抛异常就不会漏还名额
        busy = next((_conflicting_output_locked(k) for k in keys if _conflicting_output_locked(k)), None)
        if busy:
            # 占着的是另一批信息跟进的话把它的 id 带回去，页面可以直接接上看进度
            raise ServiceError("有订阅的文件夹正被另一个任务使用，等它结束后再试", "conflict",
                               active_track_job_id=busy if busy in table else None)
        jobs_util.prune_finished(table, retention_seconds=JOB_RETENTION_SECONDS,
                                 max_completed=MAX_COMPLETED_JOBS)
        if not HEAVY_JOBS.try_acquire():
            raise ServiceError(HEAVY_JOBS.busy_message(), "busy")
        for k in keys:
            ACTIVE_OUTPUT_DIRS[k] = job_id

    def start_track_worker(self, handle, job_id: str, keys: list, selections: list, options: dict) -> None:
        llm = options["llm"]

        def progress(kw: dict) -> None:
            def apply(rec: dict) -> None:
                if kw.get("log"):
                    rec["log"].append(kw["log"])
                    del rec["log"][:-TRACK_LOG_MAX_LINES]
                for k in ("stage", "current", "total"):
                    if k in kw:
                        rec[k] = kw[k]
            handle.edit(apply)   # 记录已经不在表里（测试清了表）就什么都不做

        def stop_flag() -> bool:
            return handle.should_stop()

        def pause_flag() -> bool:
            return handle.is_paused()

        def pause_closed() -> None:
            # 最后一个暂停点已过：记下来让暂停接口拒绝，并清掉此前点下、不会再生效的暂停
            def apply(rec: dict) -> None:
                rec["pause_closed"] = True
                rec["paused"] = False
            handle.edit(apply)

        def release_dirs_locked() -> None:
            for k in keys:
                if ACTIVE_OUTPUT_DIRS.get(k) == job_id:
                    ACTIVE_OUTPUT_DIRS.pop(k, None)

        def run() -> None:
            try:
                # 用的是 Ollama 地址时整批占着它的闸门（简报换 brief_model 也是同一个地址、同一个闸门）
                gate = contextlib.ExitStack()
                try:
                    gate.enter_context(llm_gate.hold_for(
                        llm["backend"], llm.get("api_base", ""), stop_flag,
                        on_wait=lambda: progress({"log": f"⏳ {llm_gate.WAIT_MESSAGE}"})))
                except pipeline.Stopped:
                    progress({"log": "收到停止指令，这批还没开始（一直在等 Ollama）"})
                    handle.edit(lambda rec: rec.update(result={"stopped": True, "processed": 0, "failed": []}))
                    return
                with gate, core_sources.collect_fetch_warnings(lambda m: progress({"log": f"  ⚠️ {m}"})):
                    result = tracking.run_batch(
                        selections, output_dir=options["output_dir"], llm=llm,
                        summary_length=options["summary_length"], max_chars=options["max_chars"],
                        brief_model=(options["overall_model"] or "").strip(),
                        make_brief=options["brief"], brief_limit=MAX_TRACK_ITEMS_PER_JOB, stop_flag=stop_flag,
                        progress_cb=progress, pause_flag=pause_flag, pause_closed_cb=pause_closed,
                        after_sub=series_fold.after_batch,   # 写入新文章后认定期发布的系列、自动折叠（在闸门里）
                    )
                handle.edit(lambda rec: rec.update(result=result))
            except Exception as e:  # noqa: BLE001
                def failed(rec: dict) -> None:
                    rec["error"] = f"意外错误：{e}"
                    rec["log"].append(f"❌ 意外错误：{e}")
                handle.edit(failed)
            finally:
                def close(rec: dict) -> bool:
                    # 标结束和放开目录在同一次加锁里做完（前端一看到 done 就可能对同一目录再起任务）
                    rec["done"] = True
                    rec["paused"] = False
                    rec["finished_at"] = time.time()
                    release_dirs_locked()
                    return True
                if not handle.edit(close, False):
                    with JOBS_LOCK:   # 记录已经不在表里：目录照样放开（同原来）
                        release_dirs_locked()
                vault_events.notify("summit_track")
                _maybe_auto_transcribe()   # 闸门已经放了；设置里没打开自动转写时什么都不做

        HEAVY_JOBS.start(run)   # 线程起不来时它会自己归还名额

    def unregister_track(self, job_id: str, keys: list) -> None:
        with JOBS_LOCK:
            TRACK_JOBS.pop(job_id, None)
            for k in keys:
                if ACTIVE_OUTPUT_DIRS.get(k) == job_id:
                    ACTIVE_OUTPUT_DIRS.pop(k, None)


subscription_run.register(_SubscriptionHost())


# 「存一期节目」「存一篇信息文章」（core/services/item_save）：手机写好的单集、文章落盘时用 tracking 现有的函数。
# 每次调用现取 tracking 上的函数（测试会换掉它们），参数原样转过去。
def _save_episode(folder, entry, summary, paragraphs, lang, *, speech=None, speakers=None, speaker_mode=None):
    return tracking.save_episode(folder, entry, summary, paragraphs, lang,
                                 speech=speech, speakers=speakers, speaker_mode=speaker_mode)


def _save_track_item(folder, entry, summary, rel, content, *, images=None):
    return tracking.save_item(folder, entry, summary, rel, content, images=images)


item_save.register(save_episode=_save_episode, save_track_item=_save_track_item)


def _unregister_job(job_id: str, output_key: str) -> None:
    with JOBS_LOCK:
        JOBS.pop(job_id, None)
        if ACTIVE_OUTPUT_DIRS.get(output_key) == job_id:
            ACTIVE_OUTPUT_DIRS.pop(output_key, None)


def _pending_meetings(root):
    items = pending_tasks.list_pending(root)
    with JOBS_LOCK:
        active = set(ACTIVE_OUTPUT_DIRS)
    for item in items:
        item["running"] = os.path.realpath(item["path"]) in active
    return items


@app.route("/api/pending_meetings")
def api_pending_meetings():
    root = _user_dir(request.args.get("output_dir") or _default_output_dir())
    try:
        items = _pending_meetings(root)
    except (OSError, ValueError):
        return jsonify({"error": "无法读取待完成会议清单"}), 500
    return jsonify({"meetings": [{k: v for k, v in item.items()
                                  if k not in ("entries", "pending_entries")} for item in items]})


@app.route("/api/pending_meetings/<meeting_id>/retry", methods=["POST"])
def api_retry_pending_meeting(meeting_id):
    data = request.get_json(silent=True) or {}
    root = _user_dir(data.get("output_dir") or _default_output_dir())
    try:
        item = next((m for m in _pending_meetings(root) if m["id"] == meeting_id), None)
    except (OSError, ValueError):
        return jsonify({"error": "无法读取待完成会议清单"}), 500
    if not item:
        return jsonify({"error": "这场会议已完成，或输出目录已移走，请刷新清单"}), 404
    if item["running"]:
        return jsonify({"error": "这场会议已有任务在运行"}), 409
    # 有保存配置的会议按原配置重试；旧会议用当前表单的模型设置。
    config = item["config"] or data
    manifest = core_manifest.load(item["path"])
    payload = {**config, "api_key": data.get("api_key") or "",
               "summit_title": item["title"], "content_type": "summit",
               "source_url": (item["config"] or {}).get("source_url") or manifest.get("source_url", ""),
               "output_dir": os.path.dirname(item["path"]),
               "entries": item["pending_entries"] or item["entries"],
               "skip_existing": True, "do_overall_summary": item["overall_needed"],
               "regenerate_summary": item["overall_needed"]}
    if not item["pending_entries"]:
        payload.update(do_summary=False, do_speech_script=False, do_speaker_label=False)
    # 清单是独立于内存任务卡的，不依赖可能已过期的 from_job。
    payload.pop("from_job", None)
    body, status = _launch_run(payload)
    return jsonify(body), status


# ---------------------------------------------------------------------------
# 转写批次（docs/电脑端演进方案.md 决定 12）：没有字幕的条目先记成「等转写」，在这里统一识别。
# 队列就是处理记录里的等转写行，不另存；同一时间只跑一批。默认手动开始（设置 asr.auto_transcribe 打开才自动）。
# ---------------------------------------------------------------------------
TRANSCRIBE_JOBS: dict[str, dict] = {}
jobs_util.REGISTRY.register("transcribe", table=lambda: TRANSCRIBE_JOBS, lock=JOBS_LOCK)


def _transcribe_roots() -> list[str]:
    """扫哪些目录找等转写的行：会议、节目、信息三个输出目录（设置里可以各设一个），去重。"""
    roots: list[str] = []
    for module in ("summit", "podcast", "track"):
        path = os.path.realpath(_default_output_dir(module))
        if path not in roots:
            roots.append(path)
    # 新布局（core/layout.is_layered）：会议、播客的默认目录是 Spark/会议、Spark/播客；设置里给信息另填了目录时，
    # Spark/ 本身也扫一遍（recording_groups.manifest_paths 会往 会议/、播客/ 里多看一层）。scan 按文件夹去重
    spark = core_vault.spark_dir()
    if spark and layout.is_layered(spark) and os.path.realpath(spark) not in roots:
        roots.append(os.path.realpath(spark))
    return roots


def _running_transcribe_job_locked(table: dict | None = None) -> str | None:
    table = TRANSCRIBE_JOBS if table is None else table
    return next((jid for jid, job in table.items() if not job["done"]), None)


def _transcribe_reserve(job_id: str):
    """转写批次跑一个文件夹期间占着它（跟 /api/run 同一张表）；被别的任务占着就抛 FolderBusy。"""
    @contextlib.contextmanager
    def reserve(folder: str):
        key = os.path.normcase(os.path.realpath(folder))
        with JOBS_LOCK:
            if _conflicting_output_locked(key):
                raise transcribe_batch.FolderBusy(folder)
            ACTIVE_OUTPUT_DIRS[key] = job_id
        try:
            yield
        finally:
            with JOBS_LOCK:
                if ACTIVE_OUTPUT_DIRS.get(key) == job_id:
                    ACTIVE_OUTPUT_DIRS.pop(key, None)
    return reserve


class _TranscribeHost:
    """core/services/transcribe_run 要的转写批次实现（TranscribeHost）。每个方法现取本模块的全局：
    测试会换掉 transcribe_batch 的函数、llm_config.resolve、HEAVY_JOBS、_transcribe_roots。"""

    def scan(self) -> list:
        return transcribe_batch.scan(_transcribe_roots())

    def resolve_llm(self) -> dict:
        try:
            return llm_config.resolve({}, default_backend="api", needs_llm=True)
        except llm_config.ConfigError as e:
            raise ServiceError(str(e)) from None

    def batch_settings(self, llm: dict) -> dict:
        return {"max_chars": core_settings.pick(None, "ai.max_transcript_chars", pipeline.DEFAULT_MAX_TRANSCRIPT_CHARS),
                "overall_model": (core_settings.get(f"ai.overall_models.{llm['backend']}") or "").strip()}

    def running_job(self, table: dict):
        return _running_transcribe_job_locked(table)

    def prune(self, table: dict) -> None:
        jobs_util.prune_finished(table, retention_seconds=JOB_RETENTION_SECONDS, max_completed=MAX_COMPLETED_JOBS)

    def slots(self) -> jobs_util.JobSlots:
        return HEAVY_JOBS

    def log_max_lines(self) -> int:
        return TRACK_LOG_MAX_LINES

    def run_batch(self, items, llm, settings, stop_flag, progress_cb, job_id, pause_flag=None):
        return transcribe_batch.run(items, llm=llm, max_chars=settings["max_chars"],
                                    overall_model=settings["overall_model"], stop_flag=stop_flag,
                                    progress_cb=progress_cb, reserve=_transcribe_reserve(job_id),
                                    pause_flag=pause_flag)

    def finished(self) -> None:
        vault_events.notify("summit_transcribe")

    def drop_job(self, job_id: str) -> None:
        with JOBS_LOCK:
            TRANSCRIBE_JOBS.pop(job_id, None)

    def asr_problem(self) -> str:
        return transcribe_batch.local_asr.unavailable_reason()

    def asr_label(self) -> str:
        from apps.summit import asr_backends
        cfg = asr_backends.current_config()
        if cfg.backend == "asr_server":
            return "语音识别服务"
        if cfg.backend == "openai_audio":
            return f"云端语音识别（{cfg.model}）" if cfg.model else "云端语音识别"
        return ""

    def describe(self, items: list) -> dict:
        return transcribe_batch.describe(items)


transcribe_run.register(_TranscribeHost())


def _start_transcribe_batch() -> tuple[dict, int]:
    """开始一批转写（规则在 core/services/transcribe_run.start）。返回 (响应内容, 状态码)。
    后台线程起不来以外的意外（不是 RuntimeError）照原样抛出。"""
    try:
        return transcribe_run.start(), 200
    except ServiceError as e:
        return services.to_response(e)


def _maybe_auto_transcribe() -> None:
    """一个会议、节目或信息跟进的任务跑完后调：设置里打开了自动转写、又有等转写的条目，就开始一批。
    默认关（asr.auto_transcribe），什么都不做。语音识别没配好也不开始（手动开始时批次会说明原因）。
    出错不影响调用方。"""
    try:
        if not core_settings.get("asr.auto_transcribe"):
            return
        if transcribe_batch.local_asr.unavailable_reason():
            return
        with JOBS_LOCK:
            if _running_transcribe_job_locked():
                return
        _start_transcribe_batch()
    except Exception:  # noqa: BLE001
        app.logger.exception("自动开始转写批次失败")


@app.route("/api/transcribe_queue")
def api_transcribe_queue():
    """等转写的条目数和总时长：{count, seconds, unknown, text, job_id, auto}。text 是「N 条等转写，共 X 小时」。"""
    try:
        info = transcribe_batch.describe(transcribe_batch.scan(_transcribe_roots()))
    except OSError:
        return jsonify({"error": "无法读取等转写的条目"}), 500
    with JOBS_LOCK:
        info["job_id"] = _running_transcribe_job_locked()
    info["auto"] = bool(core_settings.get("asr.auto_transcribe"))
    return jsonify(info)


@app.route("/api/transcribe_queue/start", methods=["POST"])
def api_transcribe_queue_start():
    body, status = _start_transcribe_batch()
    return jsonify(body), status


@app.route("/api/transcribe_queue/status/<job_id>")
def api_transcribe_queue_status(job_id):
    return _serve(transcribe_run.status, job_id)


@app.route("/api/transcribe_queue/stop/<job_id>", methods=["POST"])
def api_transcribe_queue_stop(job_id):
    # 规则在 core/services/job_control（/api/v1/tasks 的 cancel 也调它）：已结束的也能停，空记录算不存在
    return _serve(job_control.cancel, "transcribe", job_id)


@app.route("/api/jobs")
def api_jobs():
    """列出内存里还记得的任务（运行中 + 最近完成的），供浏览器刷新后重新接上进度条/日志。
    config 是任务启动时留的配置快照（后端/模型/输出目录等，不含 API Key，见
    _config_snapshot），恢复的卡片拿它当「重试失败项」「生成主题总结」的参数；
    没有快照的旧任务给 null，前端会停用这两个按钮。
    """
    with JOBS_LOCK:
        _prune_jobs_locked()
        jobs = sorted(JOBS.values(), key=lambda j: j.get("created_at", 0), reverse=True)
        return jsonify({
            "jobs": [
                {
                    "job_id": j["id"],
                    "summit_title": j.get("summit_title") or "",
                    "content_type": j.get("content_type") or "summit",
                    "done": j["done"],
                    "config": j.get("config"),
                }
                for j in jobs
            ]
        })


@app.route("/api/status/<job_id>")
def api_status(job_id):
    # 逻辑在 core/services/meeting_run.status（手机任务也直接调它）
    return _serve(meeting_run.status, job_id)


@app.route("/api/jobs/<job_id>", methods=["DELETE"])
def api_dismiss_job(job_id):
    """从任务列表里移除一个已经结束的任务——只是不再显示在界面上，不影响已经写盘的
    文件。只允许移除已完成/已失败的任务，避免误移除一个还在跑的任务导致前端断开轮询、
    找不到地方暂停/停止它。不存在（已经被移除过、或服务重启后不记得了）时直接当成功处理，
    这个操作本来就是幂等的"确保它不在列表里"。
    """
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job and not job.get("done"):
            return jsonify({"error": "任务还在运行中，无法移除；请先停止或等它完成"}), 400
        JOBS.pop(job_id, None)
    return jsonify({"ok": True})


# 停止、暂停、续跑：规则在 core/services/job_control（/api/v1/tasks 也调它）。
# 预约暂停只有网页用，留在这里。fn 返回 None 表示照常回 ok。
_MISSING = object()


def _job_command(job_id: str, fn):
    got = _edit_found(_summit_job(job_id), fn, _MISSING)
    if got is _MISSING:
        return jsonify({"error": "任务不存在"}), 404
    return got or jsonify({"ok": True})


@app.route("/api/stop/<job_id>", methods=["POST"])
def api_stop(job_id):
    return _serve(job_control.cancel, "summit", job_id)


@app.route("/api/pause/<job_id>", methods=["POST"])
def api_pause(job_id):
    return _serve(job_control.pause, "summit", job_id)


@app.route("/api/pause_after_current/<job_id>", methods=["POST"])
def api_pause_after_current(job_id):
    def apply(job: dict):
        if job["done"] or job.get("stop_requested"):
            return jsonify({"error": "任务已结束或正在停止，无法预约暂停"}), 400
        if not job.get("paused"):
            job["pause_after_current"] = True
    return _job_command(job_id, apply)


@app.route("/api/resume/<job_id>", methods=["POST"])
def api_resume(job_id):
    return _serve(job_control.resume, "summit", job_id)


@app.route("/api/readme/<job_id>")
def api_readme(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        result = job.get("result") if job else None
    if not result or not result.get("index_path") or not os.path.exists(result["index_path"]):
        return jsonify({"error": "总结文件还不存在"}), 404
    with open(result["index_path"], encoding="utf-8") as f:
        content = f.read()
    return jsonify({"content": content})


@app.route("/api/open_folder/<job_id>", methods=["POST"])
def api_open_folder(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        result = job.get("result") if job else None
    if not result or not result.get("output_dir"):
        return jsonify({"error": "该任务还没有可打开的输出目录"}), 400
    path = result["output_dir"]
    try:
        if sys.platform == "darwin":
            subprocess.run(["open", path], check=False)
        elif sys.platform.startswith("win"):
            os.startfile(path)  # type: ignore[attr-defined]
        else:
            subprocess.run(["xdg-open", path], check=False)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"打开失败：{e}"}), 500
    return jsonify({"ok": True})


@app.route("/api/topic_groups", methods=["POST"])
def api_topic_groups():
    data = request.get_json(force=True) or {}
    output_dir = (data.get("output_dir") or "").strip()
    if not output_dir:
        return jsonify({"error": "缺少输出目录"}), 400
    output_dir = os.path.realpath(os.path.abspath(os.path.expanduser(output_dir)))
    if not os.path.isdir(output_dir):
        return jsonify({"error": "输出目录不存在"}), 400
    busy = _dir_busy_response(output_dir)
    if busy:
        return busy
    return jsonify({"groups": pipeline.list_topic_groups(output_dir)})


@app.route("/api/topic_entries", methods=["POST"])
def api_topic_entries():
    """给"手选议题生成聚焦总结"用：列出这个输出目录 manifest 里的全部议题，不依赖、
    也不需要大会/节目总结解析出"主题索引"——跟 /api/topic_groups 是同一层级的另一个
    数据源，一个列自动分组，一个列全部议题原始列表。
    """
    data = request.get_json(force=True) or {}
    output_dir = (data.get("output_dir") or "").strip()
    if not output_dir:
        return jsonify({"error": "缺少输出目录"}), 400
    output_dir = os.path.realpath(os.path.abspath(os.path.expanduser(output_dir)))
    if not os.path.isdir(output_dir):
        return jsonify({"error": "输出目录不存在"}), 400
    return jsonify({"entries": pipeline.list_manifest_entries(output_dir)})


@app.route("/api/custom_topic_summary", methods=["POST"])
def api_custom_topic_summary():
    """跟 /api/topic_summary 是同一件事的另一个入口：那边按自动分出的主题名字选议题，
    这边直接按用户手工勾出来的 entry_ids 选——不依赖主题分组是否存在或解析成不成功。
    """
    data = request.get_json(force=True) or {}
    data, job_config, cfg_err = _apply_summary_job_config(data)
    if cfg_err:
        return cfg_err
    output_dir = (data.get("output_dir") or "").strip()
    summit_title = (data.get("summit_title") or "").strip() or "Untitled Summit"
    content_type = data.get("content_type") or "summit"
    if content_type not in ("summit", "series"):
        content_type = "summit"
    entry_ids = [e.strip() for e in (data.get("entry_ids") or []) if isinstance(e, str) and e.strip()]
    label = (data.get("label") or "").strip()
    reuse = bool(data.get("reuse"))
    if not output_dir:
        return jsonify({"error": "缺少输出目录"}), 400
    if not entry_ids:
        return jsonify({"error": "请至少勾选一个议题"}), 400
    output_dir = os.path.realpath(os.path.abspath(os.path.expanduser(output_dir)))
    if not os.path.isdir(output_dir):
        return jsonify({"error": "输出目录不存在"}), 400
    busy = _dir_busy_response(output_dir)
    if busy:
        return busy

    llm_config, err = _summary_llm_config(data, job_config)
    if err:
        return err
    job_id = _start_simple_job(
        pipeline.generate_custom_topic_summary,
        out_dir=output_dir, summit_title=summit_title, content_type=content_type,
        entry_ids=entry_ids, label=label, backend=llm_config["backend"],
        api_key=llm_config["api_key"], model=llm_config["model"], api_base=llm_config["api_base"],
        reuse=reuse, reserve_dir=output_dir,
    )
    if job_id is None:
        return jsonify({"error": "这个目录正在生成中，等任务结束后再试"}), 409
    return jsonify({"job_id": job_id})


@app.route("/api/topic_summary_exists", methods=["POST"])
def api_topic_summary_exists():
    """给"按主题生成聚焦总结""手选议题生成聚焦总结"两处前端用：这个标签对应的
    主题总结文件是不是已经生成过，前端据此决定要不要露出"沿用/重新生成"的选择，
    跟 /api/existing_summary 是同一个道理。

    手选议题那边标题常年留空（走 AI 自动概括），这时候没有 label 可探测——带上
    entry_ids 就能查"这批议题上次概括出的标题是什么"，查得到再探测那份文件在
    不在；查不到就是真的没生成过，不是"探测这件事做不了"。返回里的 label 是
    实际探测用的标题，前端拿这个去发起"重新生成"请求，不能再假设是空的。
    """
    data = request.get_json(force=True) or {}
    output_dir = (data.get("output_dir") or "").strip()
    label = (data.get("label") or "").strip()
    entry_ids = [e.strip() for e in (data.get("entry_ids") or []) if isinstance(e, str) and e.strip()]
    if not output_dir or (not label and not entry_ids):
        return jsonify({"exists": False, "label": label})
    output_dir = os.path.realpath(os.path.abspath(os.path.expanduser(output_dir)))
    try:
        if entry_ids:
            result = pipeline.probe_custom_topic_summary(output_dir, entry_ids, label)
        else:
            result = {"exists": pipeline.probe_topic_summary(output_dir, label), "label": label}
    except Exception:  # noqa: BLE001
        result = {"exists": False, "label": label}
    return jsonify(result)


@app.route("/api/topic_summary", methods=["POST"])
def api_topic_summary():
    data = request.get_json(force=True) or {}
    data, job_config, cfg_err = _apply_summary_job_config(data)
    if cfg_err:
        return cfg_err
    output_dir = (data.get("output_dir") or "").strip()
    summit_title = (data.get("summit_title") or "").strip() or "Untitled Summit"
    content_type = data.get("content_type") or "summit"
    if content_type not in ("summit", "series"):
        content_type = "summit"
    themes = [t.strip() for t in (data.get("themes") or []) if isinstance(t, str) and t.strip()]
    reuse = bool(data.get("reuse"))
    if not output_dir:
        return jsonify({"error": "缺少输出目录"}), 400
    if not themes:
        return jsonify({"error": "请至少选择一个主题"}), 400
    output_dir = os.path.realpath(os.path.abspath(os.path.expanduser(output_dir)))
    if not os.path.isdir(output_dir):
        return jsonify({"error": "输出目录不存在"}), 400
    busy = _dir_busy_response(output_dir)
    if busy:
        return busy

    llm_config, err = _summary_llm_config(data, job_config)
    if err:
        return err
    job_id = _start_simple_job(
        pipeline.generate_topic_summary,
        out_dir=output_dir, summit_title=summit_title, content_type=content_type,
        theme_names=themes, backend=llm_config["backend"], api_key=llm_config["api_key"],
        model=llm_config["model"], api_base=llm_config["api_base"], reuse=reuse,
        reserve_dir=output_dir,
    )
    if job_id is None:
        return jsonify({"error": "这个目录正在生成中，等任务结束后再试"}), 409
    return jsonify({"job_id": job_id})


if __name__ == "__main__":
    os.makedirs(_default_output_dir(), exist_ok=True)
    from core import github_sync   # 单独跑时也登记「笔记库变了」的订阅方（同 spark.py）
    github_sync.subscribe_vault_events()
    vault_events.start()
    port = int(os.environ.get("PORT", "8765"))
    print(f"会议整理服务已启动：http://127.0.0.1:{port}")
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
