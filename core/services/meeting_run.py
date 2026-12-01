"""开一个会议/节目处理任务（C6 第 1 小批，从 apps/summit2md/server.py 的 _launch_run 搬来）。

start(request) 收的就是原来 /summit/api/run 的请求内容，成功返回 {"job_id": ...}，不接时抛 ServiceError。
网页的 /summit/api/run、podcast 订阅的「更新」、待完成会议的「重试」、手机任务（core/services/direct）都调它。

C6 第 5 小批又搬来两个：
- discover(data)：读一个链接里有哪些能处理的条目（POST /summit/api/discover）。
- status(job_id)：会议任务的进度（GET /summit/api/status/<id>）。

这里管：请求的校验、选项的默认值、任务参数和任务记录、登记进任务注册表、写任务日志、出错时回滚。
会议这类任务特有的部分（原任务快照、模型配置、目录怎么分、名额、续跑清单、后台线程）在 apps/summit2md 里，
导入时通过 HOST 登记进来（见 MeetingRunHost）。没登记就调 start 抛 NotRegistered。
"""

from __future__ import annotations

import os
import re
import time
import urllib.parse
import uuid
from typing import Any, Optional, Protocol

from core import jobs
from core import llm as core_llm
from core import services
from core import settings as core_settings
from core import sources as core_sources
from core import subscriptions_store
from core.errors import ServiceError
from core.services import Hook

# 任务注册表里的类型名（apps/summit2md 登记这张表）
JOB_KIND = "summit"

# 条目 id 会直接拼进缓存/产物的文件名，只接受本应用各来源会生成的那种 id
# （YouTube 视频 id、Substack slug、哈希 id），挡住 "../x" 这类路径穿越。信息跟进的批量处理也用这条规则。
ENTRY_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class MeetingRunHost(Protocol):
    """apps/summit2md 登记进来的实现。方法每次调用时现取它自己模块里的全局（测试会整个换掉名额、函数）。"""

    def job_config(self, from_job: str) -> dict:
        """按任务号取原任务的配置快照（附带 task_out_dir）。取不到抛 ServiceError。"""

    def resolve_llm(self, data: dict, needs_llm: bool) -> dict:
        """按请求解析模型配置，返回 backend/api_key/api_base/model。不行抛 ServiceError。"""

    def resolve_job_llm(self, config: dict, api_key: str, model: str, needs_llm: bool) -> dict:
        """按原任务快照的后端和这次带来的 Key 解析模型配置。不行抛 ServiceError。"""

    def max_entries(self) -> int:
        """一个任务最多几条。"""

    def default_max_transcript_chars(self) -> int:
        """设置里没填时，单条字幕最多送多少字给模型。"""

    def default_output_dir(self, module: str) -> str:
        """请求没带输出目录时用哪个。module 是 summit 或 podcast。"""

    def plan_layout(self, output_base_dir: str, summit_title: str, entries: list, collection: Any,
                    content_type: str, do_topic_summary: bool) -> dict:
        """决定写到哪：返回 summit_title、collection、entries、batch_groups（不分批是 None）、task_out_dir、source_url。
        分不了批抛 ServiceError。"""

    def topic_groups(self, raw: Any) -> Any:
        """订阅输出计划里的主题分组，规整成 [{title, ids}]。"""

    def pending_state_path(self) -> Optional[str]:
        """测试指定了续跑清单的位置就返回它，平时 None。"""

    def admit(self, table: dict, output_key: str, job_id: str) -> None:
        """在任务表的锁里调：清旧记录、查目录冲突、占名额、占目录。不让启动抛 ServiceError（什么都不留）。"""

    def prepare(self, job: dict, params: dict) -> None:
        """日志写好之后：建分批目录和处理记录，记续跑清单。出 OSError 由 start 回滚。"""

    def unregister(self, job_id: str, output_key: str) -> None:
        """回滚：从任务表拿掉记录、放开目录。"""

    def release_slot(self) -> None:
        """回滚：还名额。"""

    def start_worker(self, job_id: str, params: dict) -> None:
        """起后台线程跑任务。起不来抛 RuntimeError（名额它自己已经还了）。"""

    def fetch_playlist(self, url: str) -> dict:
        """读链接里的条目（pipeline.fetch_playlist）。读不了抛异常，那句话原样给人看。"""

    def untitled_skip_note(self, count: int) -> str:
        """播放列表里跳过了几条没有标题的条目时的那句提醒；没跳过返回空串。"""


HOST: Hook[MeetingRunHost] = Hook("开会议/节目处理任务", "apps/summit2md/server.py")


def register(host: MeetingRunHost) -> None:
    HOST.register(host)


# 刷新页面后，任务卡片是从 /api/jobs 恢复的，浏览器那边已经没有发起任务时填的表单了。
# 为了让恢复的卡片上「重试失败项」「生成主题总结」仍按原任务的后端/模型/输出目录跑，
# 任务启动时在任务记录里留一份配置快照（字段名跟 /api/run 的请求一致，前端可直接当
# payload 用）。API Key 绝不进快照：重试时照常按 请求 → 环境变量 → key 文件 解析。
# 卡片快照在内存里；会议续跑清单另存不含 Key 的快照，重启后仍可重试。

def public_api_base(api_base: str) -> str:
    """快照里只留不含凭据的 API Base：地址里夹了 user:pass@ 或查询串（有人把 key 放这儿）就不存。"""
    if not api_base:
        return ""
    try:
        parts = urllib.parse.urlsplit(api_base)
    except ValueError:
        return ""
    if parts.username or parts.password or parts.query:
        return ""
    return api_base


def config_snapshot(params: dict) -> dict:
    return {
        "summit_title": params["summit_title"],
        "source_url": params["source_url"],
        "collection": params.get("collection"),
        "output_dir": params["output_base_dir"],
        "content_type": params["content_type"],
        "backend": params["backend"],
        "model": params["model"],
        "api_base": public_api_base(params["api_base"]),
        "overall_model": params["overall_model"],
        "max_transcript_chars": params["max_transcript_chars"],
        "lang_prefs": ",".join(params["lang_prefs"]),
        "do_summary": params["do_summary"],
        "do_overall_summary": params.get("do_overall_summary", params["do_summary"]),
        "do_topic_summary": params.get("do_topic_summary", False),
        "regenerate_summary": params["regenerate_summary"],
        "do_speaker_label": params["do_speaker_label"],
        "do_speech_script": params["do_speech_script"],
        "speech_lang_mode": params["speech_lang_mode"],
        "summary_length": params["summary_length"],
        "skip_existing": params["skip_existing"],
        "agenda_order_map": dict(params["agenda_order_map"]),
        "index_title": params["index_title"],
        "host_name": params.get("host_name") or "",
        "topic_plan": params.get("topic_plan"),
    }


def model_log_lines(backend: str, model: str, overall_model: str) -> str:
    """任务日志开头的模型名，事后才查得出稿子是哪个模型写的。模型留空时写实际会用的那个。"""
    used = (model or "").strip()
    if not used:
        used = core_llm.DEFAULT_ANTHROPIC_MODEL if backend == "api" else "（跟随后端默认）"
    lines = f"模型：{used}\n"
    overall = (overall_model or "").strip()
    if overall and overall != used:
        lines += f"总结模型：{overall}\n"
    return lines


def start(data: dict) -> dict:
    """启动一个会议/节目处理任务（流水线的 process_job），返回 {"job_id": ...}。不接时抛 ServiceError。"""
    host = HOST.get()
    entries = data.get("entries") or []
    if not entries:
        raise ServiceError("请至少选择一个议题")
    # 刷新后恢复的卡片点「重试失败项」：除了这次要跑的条目和表单里的 API Key，
    # 其它一律按原任务的快照来，不看表单当前的配置
    from_job = (data.get("from_job") or "").strip() if isinstance(data.get("from_job"), str) else ""
    job_config = None
    if from_job:
        job_config = host.job_config(from_job)
        data = {**{k: v for k, v in job_config.items() if k != "task_out_dir"},
                "entries": entries, "api_key": data.get("api_key") or ""}
    bad = [e.get("id") for e in entries if not isinstance(e, dict) or not ENTRY_ID_RE.match(str(e.get("id") or ""))]
    if bad:
        raise ServiceError(f"条目 id 不合法：{bad[0]!r}")
    max_entries = host.max_entries()
    if len(entries) > max_entries:
        raise ServiceError(f"一次最多处理 {max_entries} 条，当前 {len(entries)} 条，分几批来")

    do_summary = bool(data.get("do_summary", True))
    do_overall_summary = bool(data.get("do_overall_summary", do_summary))
    regenerate_summary = bool(data.get("regenerate_summary", True))
    do_speaker_label = bool(data.get("do_speaker_label", False))
    do_speech_script = bool(data.get("do_speech_script", False))
    # 请求里没带的项：设置里保存的默认值 > 内置默认（见 core/settings.py）
    speech_lang_mode = core_settings.pick(data.get("speech_lang_mode"), "ai.speech_lang_mode", "bilingual")
    if speech_lang_mode not in ("bilingual", "zh", "original", "separate"):
        speech_lang_mode = "bilingual"
    summary_length = core_settings.pick(data.get("summary_length"), "ai.summary_length", "medium")
    if summary_length not in ("short", "medium", "long"):
        summary_length = "medium"
    skip_existing = bool(data.get("skip_existing", True))
    content_type = data.get("content_type") or "summit"
    if content_type not in ("summit", "series"):
        content_type = "summit"
    if content_type == "series" and data.get("dialogue_series"):
        # 对谈类节目（主持人 + 嘉宾）：每集都按多人对话处理，不靠标题里有没有「访谈/对话」。
        # 单集在页面上手动改过类型的照旧；改动随条目记进 manifest。
        entries = [{**e, "session_type_override": e.get("session_type_override") or "discussion"} for e in entries]
    agenda_order_map_raw = data.get("agenda_order_map") or {}
    agenda_order_map = {
        str(k): float(v) for k, v in agenda_order_map_raw.items() if isinstance(v, (int, float))
    }
    do_topic_summary = bool(data.get("do_topic_summary", False)) and content_type == "summit"
    needs_llm = do_summary or do_overall_summary or do_topic_summary or do_speaker_label or do_speech_script
    if job_config:
        llm_config = host.resolve_job_llm(job_config, data["api_key"], job_config["model"], needs_llm)
    else:
        llm_config = host.resolve_llm(data, needs_llm)
    backend, api_key, api_base, model = (
        llm_config["backend"], llm_config["api_key"], llm_config["api_base"], llm_config["model"]
    )
    # 大会总结的模型留空是明确的意思（跟逐议题用同一个），只有请求里压根没带才取设置
    overall_model = ((data.get("overall_model") if "overall_model" in data
                      else core_settings.get(f"ai.overall_models.{backend}")) or "").strip()
    default_max_chars = core_settings.pick(None, "ai.max_transcript_chars", host.default_max_transcript_chars())
    try:
        max_transcript_chars = max(0, int(data.get("max_transcript_chars", default_max_chars)))
    except (TypeError, ValueError):
        max_transcript_chars = default_max_chars

    lang_prefs_raw = core_settings.pick(data.get("lang_prefs"), "ai.lang_prefs", "en")
    lang_prefs = [s.strip() for s in lang_prefs_raw.split(",") if s.strip()]

    default_dir = host.default_output_dir("summit" if content_type == "summit" else "podcast")
    output_base_dir = (data.get("output_dir") or default_dir).strip() or default_dir
    output_base_dir = os.path.realpath(os.path.abspath(os.path.expanduser(output_base_dir)))

    job_id = uuid.uuid4().hex[:12]
    title = data.get("summit_title") or "Untitled Summit"
    if not data.get("collection") and data.get("keep_title") is not True:
        # 第一次建节目、会议文件夹时名字按 §2.6 定（去掉「 - Videos」，重名时播客加「 Podcast」，core/layout.show_name）；
        # 文件夹已经有了（重跑、加进已有节目）名字不动。订阅更新、放进已有节目带 keep_title（文件夹是订阅记的那个，
        # 可能还没建，名字也不能改）。分组大会（collection）的名字由 plan_layout 定
        title = subscriptions_store.new_show_name(output_base_dir, title, content_type)
    layout = host.plan_layout(output_base_dir, title, entries,
                              data.get("collection"), content_type, do_topic_summary)
    summit_title, collection, entries = layout["summit_title"], layout["collection"], layout["entries"]
    batch_groups, task_out_dir = layout["batch_groups"], layout["task_out_dir"]
    output_key = os.path.normcase(os.path.realpath(task_out_dir))
    log_dir = os.path.join(task_out_dir, "logs")
    log_file = os.path.join(log_dir, f"task_{time.strftime('%Y%m%d-%H%M%S')}_{job_id}.log")
    params = {
        "summit_title": summit_title,
        "source_url": layout["source_url"] or data.get("source_url") or "",
        "collection": collection,
        "entries": entries,
        "output_base_dir": output_base_dir,
        "backend": backend,
        "api_key": api_key,
        "model": model,
        "api_base": api_base,
        "overall_model": overall_model,
        "max_transcript_chars": max_transcript_chars,
        "lang_prefs": lang_prefs,
        "do_summary": do_summary,
        "do_overall_summary": do_overall_summary,
        "do_topic_summary": do_topic_summary,
        "regenerate_summary": regenerate_summary,
        "do_speaker_label": do_speaker_label,
        "do_speech_script": do_speech_script,
        "speech_lang_mode": speech_lang_mode,
        "skip_existing": skip_existing,
        "agenda_order_map": agenda_order_map,
        "content_type": content_type,
        "summary_length": summary_length,
        "index_title": (data.get("index_title") or "").strip() or None,
        "host_name": (data.get("host_name") or "").strip() if content_type == "series" else "",
        # 订阅输出计划里的主题分组（[{title, ids}]），节目总结按它写长期主线
        "topic_plan": (host.topic_groups(data.get("topic_plan"))
                       if content_type == "series" and data.get("topic_plan") is not None else None),
    }
    if batch_groups:
        params['batch_groups'] = batch_groups
    job = {
        "id": job_id,
        "summit_title": summit_title,
        "content_type": content_type,
        "log": [],
        "stage": "queued",
        "current": 0,
        "total": len(entries),
        "done": False,
        "error": None,
        "result": None,
        "stop_requested": False,
        "paused": False,
        "pause_after_current": False,
        "created_at": time.time(),
        "log_file": log_file,
        "output_key": output_key,
        "task_out_dir": task_out_dir,
        "config": config_snapshot(params),
        # 只有测试指定了 STATE_PATH 才记下来（任务跑完时测试可能已经换了路径）；平时是 None，收尾时按 core/paths 现定位置
        "pending_state_path": host.pending_state_path(),
    }

    # 在任务表的锁里（REGISTRY.start）：清旧记录、查目录冲突、占名额、占目录，次序见 host.admit
    jobs.REGISTRY.start(JOB_KIND, job_id, job, admit=lambda table: host.admit(table, output_key, job_id))

    try:
        os.makedirs(log_dir, exist_ok=True)
        with open(log_file, "w", encoding="utf-8") as f:
            f.write("Spark 任务日志\n")
            f.write(f"任务 ID：{job_id}\n")
            f.write(f"开始时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(f"会议：{summit_title}\n")
            f.write(f"议题数：{len(entries)}\n")
            f.write(f"后端：{backend}\n")
            f.write(model_log_lines(backend, model, overall_model))
            f.write("-" * 60 + "\n")
        host.prepare(job, params)
    except OSError as e:
        host.unregister(job_id, output_key)
        host.release_slot()
        raise ServiceError(f"无法创建输出目录或任务日志：{e}") from e
    except BaseException:
        # 名额已经占了：任何没预料到的异常都要先还回去，不然泄漏 limit 次后所有重任务
        # 一直报「已经有 N 个在跑」，只能重启
        host.unregister(job_id, output_key)
        host.release_slot()
        raise

    try:
        host.start_worker(job_id, params)   # 线程起不来时它会自己归还名额
    except RuntimeError as e:
        host.unregister(job_id, output_key)
        raise ServiceError(f"无法启动后台任务：{e}", "failed") from e
    return {"job_id": job_id}


# ---------------------------------------------------------------- 读链接、查进度（C6 第 5 小批）

def discover(data: dict) -> dict:
    """读一个链接（播放列表、视频、订阅源）里有哪些能处理的条目。data 是原来 /summit/api/discover 的请求内容。
    读不了抛 ServiceError（400），那句话就是抓取时的错误。抓取提醒和「跳过了没有标题的条目」放进 warnings。"""
    host = HOST.get()
    url = (data.get("url") or "").strip()
    if not url:
        raise ServiceError("请输入 YouTube 播放列表或视频链接")
    try:
        with core_sources.collect_fetch_warnings() as warns:
            result = host.fetch_playlist(url)
    except Exception as e:  # noqa: BLE001  同改前的路由：读不了一律 400 和那句话
        raise ServiceError(str(e)) from e
    result.setdefault("source_url", url)
    # 播放列表里跳过了没有标题的条目（pipeline.is_untitled_entry）：跟抓取提醒一起显示在列表上面
    note = host.untitled_skip_note(result.get("skipped_untitled") or 0)
    result["warnings"] = warns.messages + ([note] if note else [])
    return result


def status(job_id: str) -> dict:
    """会议任务的进度。任务不在表里抛 ServiceError（404）。返回的是副本。"""
    return services.read_job(JOB_KIND, job_id, lambda job: {
        "log": job["log"],
        "stage": job["stage"],
        "current": job["current"],
        "total": job["total"],
        "done": job["done"],
        "error": job["error"],
        "result": job["result"],
        "paused": job.get("paused", False),
        "pause_after_current": job.get("pause_after_current", False),
        "log_file": job.get("log_file"),
    }, "任务不存在")
