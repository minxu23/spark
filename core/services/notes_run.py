"""出报告和检索（C6 第 3 小批，从 apps/notes2insight/server.py 的两个路由搬来）。

- search(data)：按主题检索笔记（POST /notes/api/search）。返回 {"job_id"}，结果走 progress、result。
- run(data)：用勾选的笔记写报告（POST /notes/api/run）。返回 {"job_id"}，进度走 progress。
- progress(job_id)：任务进度（GET /notes/api/progress/<id>，C6 第 5 小批）。
- result(job_id)：检索、报告的结果（GET /notes/api/result/<id>，C6 第 5 小批）。

网页路由、手机任务和复盘的主题检索（都经 core/services/direct）调同一个函数。成功返回普通的 dict；不接时抛 ServiceError，
路由层按 core/services.HTTP_STATUS 转状态码。返回内容、状态码、那句话都跟搬之前一样。

要用 notes2insight 的实现（模型配置、目录检查、整数参数、含义解析、任务表、名额、后台线程）时走 HOST，
apps/notes2insight/server.py 导入时登记（见 NotesHost）。没登记就调用抛 NotRegistered。

Ollama 闸门：服务函数在调用方的线程里跑，后台线程由名额对象（core/jobs.JobSlots.start）起，
它带上调用线程的闸门持有者身份（llm_gate.carry）。改前手机任务走 werkzeug，也在调用方线程里跑路由，跟现在直接调一样。
"""

from __future__ import annotations

import uuid
from typing import Any, Callable, Optional, Protocol

from core import jobs
from core import services
from core.errors import ServiceError
from core.services import Hook

# 任务注册表里出报告这一类的名字（apps/notes2insight 登记这张表）
JOB_KIND = "notes"


class NotesHost(Protocol):
    """apps/notes2insight 登记进来的实现。方法每次调用时现取它自己模块里的全局（测试会换掉名额、pipeline、search）。"""

    def resolve_llm(self, data: dict) -> dict:
        """按请求解析模型配置（后端、Key、Base、模型）。不行抛 ServiceError（400）。"""

    def root_dir(self, data: dict) -> str:
        """请求里的笔记库，过底线检查。不通过抛 ServiceError（400）。"""

    def out_dir(self, data: dict) -> str:
        """请求里的输出目录，过底线检查。不通过抛 ServiceError（400）。"""

    def int_param(self, data: dict, key: str, default: int, lo: int, hi: int) -> int:
        """前端传来的整数参数。不是整数抛 ServiceError（400），超出范围收到边界上。"""

    def parse_sense(self, obj: Any) -> dict:
        """前端回传的含义。格式不对抛 ValueError。"""

    def default_candidates(self) -> int:
        """检索默认给多少篇候选。"""

    def max_notes(self) -> int:
        """一次报告最多多少篇笔记。"""

    def material_source(self, value: Any) -> str:
        """「选笔记的方式」：认得的原样返回，别的返回空字符串。"""

    def material_items(self, root: str, paths: list) -> list:
        """任务记录里的材料清单：路径 + 标题。"""

    def slots(self) -> jobs.JobSlots:
        """重任务名额（生成报告、检索、导入链接共用）。"""

    def make_run_config(self, **fields: Any) -> Any:
        """pipeline.RunConfig。"""

    def new_search_job(self) -> str:
        """在任务表里登记一个排队中的检索任务，返回任务 id。"""

    def search_worker(self, job_id: str, params: dict) -> Callable[[], None]:
        """检索任务的后台函数（跑检索、记结果、收尾）。交给 slots().start。"""

    def register_report_job(self, job_id: str, cfg: Any, notes: list, source: str, items: list) -> None:
        """在任务表里登记一个排队中的报告任务。"""

    def run_report_job(self, job_id: str, cfg: Any) -> None:
        """报告任务的后台函数。交给 slots().start。"""

    def drop_job(self, job_id: str) -> None:
        """回滚：从任务表拿掉记录。"""

    def materials_summary(self, job: dict) -> Any:
        """进度里的材料清单摘要。在任务表的锁里调。"""

    def artifacts(self, md_path: str) -> dict:
        """报告和它的演示在不在、阅读页打不打得开（结果页的链接用）。每次现查。"""


HOST: Hook[NotesHost] = Hook("出报告和检索", "apps/notes2insight/server.py")


def register(host: NotesHost) -> None:
    HOST.register(host)


def _busy(slots: jobs.JobSlots) -> ServiceError:
    return ServiceError(slots.busy_message(), "busy")


def search(data: Optional[dict]) -> dict:
    """按主题检索笔记：起一个后台检索任务，返回 {"job_id"}。data 是请求体原样（可能是 None）。"""
    host = HOST.get()
    data = data or {}
    topic = (data.get("topic") or "").strip()
    if not topic:
        raise ServiceError("请先填写主题")

    llm_params = host.resolve_llm(data)
    search_root, search_out = host.root_dir(data), host.out_dir(data)

    params = {
        "root": search_root,
        "topic": topic,
        "backend": llm_params["backend"],
        "api_key": llm_params["api_key"],
        "model": llm_params["model"],
        "api_base": llm_params["api_base"],
        "date_from": (data.get("date_from") or "").strip(),
        "folder": (data.get("folder") or "").strip(),
        "candidates": host.int_param(data, "candidates", host.default_candidates(), 1, 500),
        "do_screen": bool(data.get("screen", True)),
        "timeout": host.int_param(data, "timeout", 300, 30, 7200),
        # 工具自己生成的报告默认不作为检索素材，免得越滚越自我引用
        "exclude_output": bool(data.get("exclude_output", True)),
        "output_dir": search_out,
    }

    try:
        params["sense"] = host.parse_sense(data.get("sense")) if data.get("sense") else None
        params["senses"] = ([host.parse_sense(x) for x in data.get("senses")[:4]]
                            if isinstance(data.get("senses"), list) and params["sense"] else None)
    except ValueError as e:
        raise ServiceError(str(e)) from e

    slots = host.slots()
    if not slots.try_acquire():
        raise _busy(slots)
    try:
        job_id = host.new_search_job()
        worker = host.search_worker(job_id, params)
    except BaseException:
        slots.release()   # 名额已经占了、线程还没起：登记任务出意外时在这里还，只还这一次
        raise
    try:
        slots.start(worker)
    except BaseException:
        # 线程起不来时 slots.start 已经还过名额；这里只删记录，不留一条永远 queued 的（同出报告）
        host.drop_job(job_id)
        raise
    return {"job_id": job_id}


def run(data: Optional[dict]) -> dict:
    """用勾选的笔记写报告：起一个后台报告任务，返回 {"job_id"}。data 是请求体原样（可能是 None）。"""
    host = HOST.get()
    data = data or {}
    notes = data.get("notes") or []
    if not isinstance(notes, list) or not notes:
        raise ServiceError("没有勾选任何笔记")
    max_notes = host.max_notes()
    if len(notes) > max_notes:
        raise ServiceError(f"一次最多处理 {max_notes} 篇，当前 {len(notes)} 篇")

    llm_params = host.resolve_llm(data)
    run_root, run_out = host.root_dir(data), host.out_dir(data)

    focus = (data.get("focus") or "").strip() or (data.get("topic") or "").strip()
    cfg = host.make_run_config(
        vault_root=run_root,
        notes=[str(p) for p in notes],
        focus=focus,
        depth=data.get("depth") or "standard",
        backend=llm_params["backend"],
        model=llm_params["model"],
        api_key=llm_params["api_key"],
        api_base=llm_params["api_base"],
        concurrency=host.int_param(data, "concurrency", 3, 1, 16),
        timeout=host.int_param(data, "timeout", 900, 30, 7200),
        output_dir=run_out,
        use_cache=bool(data.get("use_cache", True)),
        topic=(data.get("topic") or "").strip(),
        retrieval=data.get("retrieval") if isinstance(data.get("retrieval"), dict) else None,
        model_digest=(data.get("model_digest") or "").strip(),
        model_compose=(data.get("model_compose") or "").strip(),
        max_note_chars=host.int_param(data, "max_note_chars", 0, 0, 10_000_000),
    )

    source = host.material_source(data.get("source"))
    items = host.material_items(cfg.vault_root, cfg.notes)
    slots = host.slots()
    if not slots.try_acquire():
        raise _busy(slots)
    job_id = uuid.uuid4().hex
    try:
        host.register_report_job(job_id, cfg, notes, source, items)
    except BaseException:
        # 名额已经占了：登记任务时出任何意外都先还回去，不然泄漏够 limit 次就再也起不了任务
        host.drop_job(job_id)
        slots.release()
        raise
    try:
        slots.start(host.run_report_job, job_id, cfg)
    except BaseException:
        # 线程起不来时 slots.start 已经还过名额，这里不再还（多还会把别的任务的名额也还掉）
        host.drop_job(job_id)
        raise
    return {"job_id": job_id}


# ---------------------------------------------------------------- 查进度、取结果（C6 第 5 小批）

def progress(job_id: str) -> dict:
    """任务进度：记录里除了结果全文、材料全单、检索参数的部分；成功结束的带上结果（不含正文、候选）。
    报告、演示类任务的结果再带上 artifacts（每次现查：演示可能是后来才生成的，输出目录的设置也可能改过）。
    任务不在表里抛 ServiceError（404）。返回的是副本。"""
    host = HOST.get()

    def view(job: dict) -> dict:
        payload = {k: v for k, v in job.items() if k not in ("result", "materials", "retrieval")}
        if job.get("materials"):
            payload["materials"] = host.materials_summary(job)
        if job.get("done") and job.get("ok") and isinstance(job.get("result"), dict):
            r = job["result"]
            payload["result"] = {k: v for k, v in r.items() if k not in ("content", "candidates")}
        return payload

    payload = services.read_job(JOB_KIND, job_id, view, "任务不存在或已过期")
    res = payload.get("result")
    if isinstance(res, dict) and payload.get("kind") in ("report", "deck"):
        md = res.get("report_path") or res.get("path") or ""
        if md.endswith(".md"):
            res["artifacts"] = host.artifacts(md)
    return payload


def result(job_id: str) -> Any:
    """成功结束的任务的结果（检索的候选、报告的路径等）。没有这个任务、还没结束、没成功都抛 ServiceError（404）。
    返回的是副本。"""
    def view(job: dict) -> Any:
        if not job.get("done") or not job.get("ok"):
            raise ServiceError("结果尚未就绪", "not_found")
        return job["result"]

    return services.read_job(JOB_KIND, job_id, view, "结果尚未就绪")
