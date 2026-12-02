"""转写批次的入口（阶段 E3，从 apps/summit2md/server.py 的 _start_transcribe_batch 搬来；决定 12）。

- start(require_asr=False)：开始一批转写。返回 {"job_id"}。旧路由 /summit/api/transcribe_queue/start、
  设置里打开的自动转写、/api/v1/tasks 的 transcribe 类型都调它。
  不接时抛 ServiceError：没有等转写的条目、模型配置不对是 invalid（400）；已经有一批在跑是 conflict（409，带 job_id）；
  重任务名额满是 busy（429）；后台线程起不来是 failed（500）。返回内容、状态码、那句话都跟搬之前一样。
  require_asr=True（/api/v1/ 用）：语音识别没配好时直接回 invalid，话是识别后端给的那句（例如「没有配置语音识别……」），
  不占名额、不建记录。旧路由不查这一条（行为不变：批次开始后在日志和结果里写明原因）。
- status(job_id)：批次的进度（GET /summit/api/transcribe_queue/status/<id>）。
- queue()：等转写的条目数和总时长（GET /summit/api/transcribe_queue 的前几项）。
- queue_detail(limit)：queue() 再加每一条（items）和语音识别的状态（asr），给 Mac 的原生转写队列用
  （GET /api/v1/transcribe-queue?detail=1）。路径相对笔记库的 Spark/，不含本机绝对路径。

任务表、锁、扫描、模型配置、名额、批次本身都在 apps/summit2md 里，导入时通过 HOST 登记进来（见 TranscribeHost）。
锁的顺序同原来：任务表的锁（JOBS_LOCK）在外，admit 里查有没有在跑的批次、清旧记录，最后占名额。
Ollama 闸门在批次里按任务占（transcribe_batch.run 里 llm_gate.hold_for），这里不碰。
"""

from __future__ import annotations

import os
import time
import unicodedata
import uuid
from typing import Any, Callable, Optional, Protocol

from core import jobs
from core import services
from core.errors import ServiceError
from core.services import Hook

# 任务注册表里转写批次的类型名（apps/summit2md 登记这张表）
JOB_KIND = "transcribe"
STATUS_KEYS = ("log", "stage", "current", "total", "done", "error", "result", "stop_requested", "paused")


class TranscribeHost(Protocol):
    """apps/summit2md 登记进来的实现。方法每次调用时现取它自己模块里的全局（测试会换掉 scan、llm_config、HEAVY_JOBS）。"""

    def scan(self) -> list:
        """扫等转写的行（transcribe_batch.scan 三个输出目录）。"""

    def resolve_llm(self) -> dict:
        """整理用的模型配置（当前设置）。不对抛 ServiceError（400）。"""

    def batch_settings(self, llm: dict) -> dict:
        """{max_chars, overall_model}：当前设置。"""

    def running_job(self, table: dict) -> Optional[str]:
        """表里没结束的那一批的 id。在任务表的锁里调。"""

    def prune(self, table: dict) -> None:
        """清旧记录。在任务表的锁里调。"""

    def slots(self) -> jobs.JobSlots:
        """重任务名额（summit2md 的 HEAVY_JOBS）。"""

    def log_max_lines(self) -> int:
        """日志最多留几行。"""

    def run_batch(self, items: list, llm: dict, settings: dict, stop_flag: Callable[[], bool],
                  progress_cb: Callable[[dict], None], job_id: str, pause_flag: Callable[[], bool] = None) -> Any:
        """跑一批（transcribe_batch.run，带上占文件夹的 reserve）。pause_flag 为真时在条目之间停下等。"""

    def finished(self) -> None:
        """一批跑完（不管成没成）：通知笔记库变了。"""

    def drop_job(self, job_id: str) -> None:
        """线程起不来时：从表里拿掉记录。"""

    def asr_problem(self) -> str:
        """语音识别为什么用不了；能用返回空串。"""

    def describe(self, items: list) -> dict:
        """{count, seconds, unknown, text}。"""

    def asr_label(self) -> str:
        """当前语音识别后端给人看的名字（不含地址）；没配置返回空串。老的登记实现可以没有这个方法。"""


HOST: Hook[TranscribeHost] = Hook("转写批次", "apps/summit2md/server.py")


def register(host: TranscribeHost) -> None:
    HOST.register(host)


def start(require_asr: bool = False) -> dict:
    """开始一批转写。模型和钥匙用现在的设置。返回 {"job_id"}。"""
    host = HOST.get()
    items = host.scan()
    if not items:
        raise ServiceError("没有等转写的条目")
    if require_asr:
        problem = host.asr_problem()
        if problem:
            raise ServiceError(problem)
    llm = host.resolve_llm()
    settings = host.batch_settings(llm)
    total = sum(len(item["rows"]) for item in items)
    job_id = uuid.uuid4().hex[:12]
    job = {"log": [], "stage": "queued", "current": 0, "total": total, "done": False, "error": None,
           "result": None, "stop_requested": False, "paused": False, "created_at": time.time()}
    slots = host.slots()

    def admit(table: dict) -> None:
        # 在任务表的锁里（REGISTRY.start）：查有没有在跑的批次、清旧记录，最后占名额。
        # 名额放在最后占：占了之后 admit 里不再有会抛异常的步骤，不会漏还名额
        running = host.running_job(table)
        if running:
            raise ServiceError("转写批次已经在跑了", "conflict", job_id=running)
        host.prune(table)
        if not slots.try_acquire():
            raise ServiceError(slots.busy_message(), "busy")

    handle = jobs.REGISTRY.start(JOB_KIND, job_id, job, admit=admit)
    max_lines = host.log_max_lines()

    def progress(kw: dict) -> None:
        def apply(rec: dict) -> None:
            if kw.get("log"):
                rec["log"].append(kw["log"])
                del rec["log"][:-max_lines]
            for k in ("stage", "current", "total"):
                if k in kw:
                    rec[k] = kw[k]
        handle.edit(apply)   # 记录已经不在表里就什么都不做

    def run() -> None:
        try:
            result = host.run_batch(items, llm, settings, handle.should_stop, progress, job_id,
                                    pause_flag=handle.is_paused)
            handle.edit(lambda rec: rec.update(result=result))
        except Exception as e:  # noqa: BLE001
            def failed(rec: dict) -> None:
                rec["error"] = f"意外错误：{e}"
                rec["log"].append(f"❌ 意外错误：{e}")
            handle.edit(failed)
        finally:
            handle.edit(lambda rec: rec.update(done=True, finished_at=time.time()))
            host.finished()

    try:
        slots.start(run)   # 线程起不来时它会自己归还名额，这里不再还
    except BaseException as e:
        # 不管哪种异常都删掉记录：留下一条永远没结束的记录，以后每次开始都会报「已经在跑了」
        host.drop_job(job_id)
        if not isinstance(e, RuntimeError):
            raise
        raise ServiceError(f"无法启动后台任务：{e}", "failed") from None
    return {"job_id": job_id}


def status(job_id: str) -> dict:
    """批次的进度。不在表里、记录是空的抛 ServiceError（404）。返回的是副本。"""
    return services.read_job(JOB_KIND, job_id, lambda job: {k: job[k] for k in STATUS_KEYS},
                             "任务不存在（服务可能重启过）")


def queue() -> dict:
    """等转写的条目数和总时长：{count, seconds, unknown, text}。不建记录、不占名额。"""
    host = HOST.get()
    return host.describe(host.scan())


# ---------------------------------------------------------------- 明细（Mac 原生转写队列）

DETAIL_LIMIT = 500


def _rel_folder(folder: str) -> str:
    """文件夹相对笔记库 Spark/ 的路径；不在 Spark/ 下面（设置里另填的输出目录）给空串，不露本机绝对路径。"""
    from core import vault as core_vault
    try:
        spark = os.path.realpath(os.path.join(core_vault.vault_root(), core_vault.SPARK_DIRNAME))
        real = os.path.realpath(folder)
    except (OSError, ValueError):
        return ""
    if real != spark and real.startswith(spark + os.sep):
        return unicodedata.normalize("NFC", os.path.relpath(real, spark).replace(os.sep, "/"))
    return ""


def _seconds(row: dict) -> int:
    try:
        return max(0, int(float(((row.get("entry") or {}).get("duration")) or 0)))
    except (TypeError, ValueError):
        return 0


def queue_detail(limit: int = DETAIL_LIMIT) -> dict:
    """queue() 的内容，加：
    - items：每一条 {rel, source, kind, entry_id, title, seconds, speech, summary}，按文件夹、条目 id 排，最多 limit 条；
      rel 是文件夹相对 Spark/ 的路径（不在 Spark/ 下给空串），source 是文件夹名；speech、summary 是这条要不要整理稿、小结。
    - truncated：条目比 limit 多。
    - asr：{ready, label, problem}。ready 是现在能不能识别；label 是后端的名字（没配置为空串）；problem 是用不了的原因。
    不建记录、不占名额。"""
    from core import manifest as core_manifest
    host = HOST.get()
    raw = host.scan()
    info = dict(host.describe(raw))
    items: list[dict] = []
    for item in sorted(raw, key=lambda i: str(i.get("folder", ""))):
        folder = str(item.get("folder", ""))
        for eid in sorted(item.get("rows", {})):
            row = item["rows"][eid] or {}
            st = row.get(core_manifest.WAIT_KEY) or {}
            entry = row.get("entry") or {}
            items.append({
                "rel": _rel_folder(folder),
                "source": unicodedata.normalize("NFC", os.path.basename(folder.rstrip(os.sep))),
                "kind": item.get("kind", ""),
                "entry_id": str(eid),
                "title": str(entry.get("title") or eid),
                "seconds": _seconds(row),
                "speech": bool(st.get("do_speech_script")),
                "summary": st.get("do_summary") is not False,
            })
    problem = host.asr_problem()
    label_fn = getattr(host, "asr_label", None)
    label = label_fn() if callable(label_fn) else ""
    info["items"] = items[:max(0, limit)]
    info["truncated"] = len(items) > max(0, limit)
    info["asr"] = {"ready": not problem, "label": label or "", "problem": problem or ""}
    return info
