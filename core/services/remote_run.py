"""手机交来的组合任务在服务端跑（阶段 E3）：处理链接、检查订阅、出报告、数据清理。

手机直连服务端后，这几类任务不再经 GitHub Issue 或数据线发件箱，改由 /api/v1/tasks 提交，在这里跑。
执行不另写一份：用 core/remote_tasks 的校验（parse_task）和执行（Runner），跟 GitHub、数据线两条路是同一套。

- start(task_type, params)：校验、查名额、登记一个 remote 类任务、起后台线程。返回 {"job_id"}。
  不接时抛 ServiceError：任务内容不对 invalid（400，话是 parse_task 的那句）；名额满 busy（429）。
- progress(job_id)：进度。字段跟数据线任务结果一致（core/cable_sync.PROGRESS_KEYS），另加 child（当前子任务）。

名额和闸门（决定 4、5）：
- 组合任务自己不占 HEAVY_JOBS。它起的子任务（会议、信息跟进、检索、报告）照旧在各自的服务函数里占名额、
  占 Ollama 闸门。组合任务要是也占一个名额，名额只有 2、3 个时子任务就起不来了。
- 提交时先看名额（只看不占，同 podcast_update）：会议和信息跟进看 summit2md 的名额，出报告看 notes2insight 的名额，
  清理看数据清理在不在跑。满了回 429，手机留在队里稍后再交。
- 提交后、子任务起来前名额被别人占了（子任务回 409、429，Runner 抛 Busy）：记成「电脑在忙」，
  等 BUSY_RETRY_SECONDS 后从头再跑一遍（同 GitHub、数据线两条路的做法）。等的时候能被停掉。
- 没跑完的组合任务最多 MAX_ACTIVE 个，多了回 429。

暂停、续跑、取消（决定 4）：规则在 core/services/job_control（remote 类）。组合任务的线程在两处看它：
- 起下一个子任务（或联网读链接、检查订阅）之前：暂停中就等着，停止了就不再起；
- 等子任务的时候（Runner 每 JOB_POLL_SECONDS 秒查一次进度）：把暂停、续跑、停止转给当前子任务
  （子任务这类支持才转；出报告的子任务只能停，不能暂停，暂停在它跑完后生效）。

重启：任务记录跟别的任务一样落盘（core/job_store），没跑完的读回来标成「中断」，不会自己再跑。
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Any, Optional

from core import cable_sync
from core import cleanup
from core import jobs
from core import remote_tasks
from core import services
from core.errors import Busy, ServiceError, TaskError
from core.services import direct, job_control

_log = logging.getLogger("spark.remote_run")

JOB_KIND = "remote"
# 提交的任务类型（core/remote_tasks.parse_task 的 type）
TYPES = ("link", "check", "report", "cleanup")
# 进度字段：跟数据线任务结果一样（手机上的进度卡片两边共用一套）
PROGRESS_KEYS = cable_sync.PROGRESS_KEYS
MAX_ACTIVE = 4
BUSY_RETRY_SECONDS = remote_tasks.BUSY_RETRY_SECONDS
RETENTION_SECONDS = 24 * 3600
MAX_COMPLETED = 50
BUSY_TEXT = "电脑在忙，稍后自动再试"

# DirectServices 里起子任务的方法 → 子任务落在注册表的哪一类
_STARTS = {"run_meeting": "summit", "update_podcast": "summit", "track_run": "track",
           "notes_run": "notes", "notes_search": "notes", "review_run": "review"}
# 这些调用之前先看暂停、停止（起子任务、联网读链接、检查订阅）
_GATED = set(_STARTS) | {"discover", "check_subscription", "subscriptions"}

_JOBS: dict[str, dict] = {}
_LOCK = threading.Lock()
jobs.REGISTRY.register(JOB_KIND, table=lambda: _JOBS, lock=_LOCK)

# 测试换掉：后台线程里睡多久（秒）。真跑时就是 time.sleep
SLEEP = time.sleep


def _runner_services() -> Any:
    """Runner 调的服务函数入口：core/services/direct.DIRECT（测试换成假的）。"""
    return direct.DIRECT


class _Stopped(Exception):
    """组合任务被取消了：不再起子任务。"""


def _heavy_busy(task: dict) -> Optional[str]:
    """名额满了返回那句话（只看不占）；没满返回 None。"""
    if task["type"] in ("link", "check"):
        from core.services import subscription_run
        return subscription_run.HOST.get().heavy_busy()
    if task["type"] == "report":
        from core.services import notes_run
        slots = notes_run.HOST.get().slots()
        return slots.busy_message() if slots.running >= slots.limit else None
    if task["type"] == "cleanup" and cleanup.active():
        return "数据清理正在跑，等它跑完"
    return None


def _title(task: dict) -> str:
    t = task["type"]
    if t == "link":
        return f"处理链接：{task['url']}"
    if t == "check":
        return f"检查订阅：{'、'.join(task['subscriptions'])}"
    if t == "report":
        return f"洞察分析：{task['topic']}"
    return "数据清理：深度扫描" if task.get("action") == "scan" else "数据清理：清理"


def start(task_type: str, params: dict) -> dict:
    """校验、查名额、登记、起后台线程。params 已经过 /api/v1 的白名单和路径沙箱。"""
    if task_type not in TYPES:
        raise ServiceError("不认识的任务类型")
    try:
        task = remote_tasks.parse_task({**params, "type": task_type})
    except TaskError as e:
        raise ServiceError(str(e)) from None
    busy = _heavy_busy(task)
    if busy:
        raise ServiceError(busy, "busy")
    job_id = uuid.uuid4().hex[:12]
    now = time.time()
    record = {"type": task["type"], "title": _title(task), "state": "waiting", "stage": "waiting",
              "text": "电脑收到了，马上开始", "created_at": now, "updated_at": now, "started_at": now,
              "current": 0, "total": 0, "step": "", "item": "", "subject": "", "part": 0, "parts": 0,
              "done": False, "paused": False, "stop_requested": False, "error": None, "result": None,
              "child": None, "child_paused": False, "child_stopped": False}

    def admit(table: dict) -> None:
        jobs.prune_finished(table, retention_seconds=RETENTION_SECONDS, max_completed=MAX_COMPLETED)
        active = sum(1 for job in table.values() if not job.get("done"))
        if active >= MAX_ACTIVE:
            raise ServiceError(f"电脑上已经有 {MAX_ACTIVE} 个手机交来的任务没跑完，等其中一个结束再交", "busy")

    handle = jobs.REGISTRY.start(JOB_KIND, job_id, record, admit=admit)
    try:
        threading.Thread(target=_Job(handle, task).run, daemon=True, name="spark-remote-run").start()
    except RuntimeError as e:
        with _LOCK:
            _JOBS.pop(job_id, None)
        raise ServiceError(f"无法启动后台任务：{e}", "failed") from None
    return {"job_id": job_id}


def _view(job: dict) -> dict:
    out = {**{k: job.get(k) for k in PROGRESS_KEYS}, "child": job.get("child")}
    if job.get("interrupted"):
        # 服务重启时没跑完（core/job_store.mark_interrupted 只改 done、error、stage，不改 state）：按失败给，
        # 不然手机一直当它在跑
        out["state"] = "failed"
        out["text"] = f"没成功：{job.get('error') or '服务重启时这个任务还没跑完，已中断'}"
    return out


def progress(job_id: str) -> dict:
    """进度：PROGRESS_KEYS 加 child（当前子任务 {kind, id}，没有是 None）。不在表里抛 ServiceError（404）。
    重启后标成中断的：state 是 failed，text 是中断的原因。"""
    return services.read_job(JOB_KIND, job_id, _view, "任务不存在（服务可能重启过）")


def blocking_count() -> int:
    """没结束的组合任务里，除了清理以外的有几个（数据清理看「有没有别的任务在跑」时数这个）。
    别的组合任务夹在两个子任务之间时也算在跑：不然清理会插进空档，接着跟下一个子任务同时改笔记库。
    手机交的清理本身不算：它要等「没有别的任务」，数它自己就永远等不到。"""
    with _LOCK:
        return sum(1 for job in _JOBS.values() if job and not job.get("done") and job.get("type") != "cleanup")


class _Progress:
    """remote_tasks.Runner 要的进度对象：写进任务记录（同 cable_sync._LocalProgress，不推给谁）。"""

    comment_id = 0

    def __init__(self, handle: jobs.JobHandle):
        self.handle = handle

    def update(self, text: str, *, force: bool = False, **extra) -> None:
        fields = {k: v for k, v in extra.items() if k in PROGRESS_KEYS}

        def apply(rec: dict) -> None:
            if not rec.get("paused"):
                rec.update(state="running", stage="running")
            rec.update(text=text, updated_at=time.time(), **fields)
        self.handle.edit(apply)


class _Guarded:
    """包住 DirectServices：起子任务、联网之前看暂停和停止；起了子任务记下它是哪个。别的方法原样转。"""

    def __init__(self, inner: Any, job: "_Job"):
        self._inner, self._job = inner, job

    def __getattr__(self, name: str):
        fn = getattr(self._inner, name)
        if name not in _GATED:
            return fn

        def call(*args):
            self._job.wait_turn()
            status, body = fn(*args)
            if name in _STARTS and status < 400 and isinstance(body, dict) and isinstance(body.get("job_id"), str):
                self._job.set_child(_STARTS[name], body["job_id"])
            return status, body
        return call


class _Job:
    def __init__(self, handle: jobs.JobHandle, task: dict, services_obj: Any = None):
        self.handle, self.task = handle, task
        self.services = _Guarded(services_obj if services_obj is not None else _runner_services(), self)

    # -- 记录
    def _snap(self) -> dict:
        return self.handle.snapshot() or {}

    def _set(self, **values: Any) -> None:
        self.handle.edit(lambda rec: rec.update(updated_at=time.time(), **values))

    def set_child(self, kind: str, job_id: str) -> None:
        self._set(child={"kind": kind, "id": job_id}, child_paused=False, child_stopped=False)

    # -- 暂停、停止
    def wait_turn(self) -> None:
        """起下一步之前：停止了抛 _Stopped；暂停中就等着（每秒看一次），续跑了接着来。"""
        noted = False
        while True:
            rec = self._snap()
            if rec.get("stop_requested"):
                raise _Stopped()
            if not rec.get("paused"):
                if noted:
                    self._set(state="running", stage="running", text="续跑")
                return
            if not noted:
                self._set(state="paused", stage="paused", text="暂停了，点续跑接着做")
                noted = True
            SLEEP(1)

    def _sync_child(self) -> None:
        """把组合任务的暂停、续跑、停止转给当前子任务。只转一次；子任务不支持的操作不转。"""
        rec = self._snap()
        child = rec.get("child")
        if not isinstance(child, dict):
            return
        kind, cid = child.get("kind"), child.get("id")
        action = None
        if rec.get("stop_requested"):
            if not rec.get("child_stopped"):
                action, mark = job_control.CANCEL, {"child_stopped": True, "child_paused": False}
        elif rec.get("paused"):
            if not rec.get("child_paused") and job_control.supports(kind, job_control.PAUSE):
                action, mark = job_control.PAUSE, {"child_paused": True}
        elif rec.get("child_paused"):
            action, mark = job_control.RESUME, {"child_paused": False}
        if action is None or not job_control.supports(kind, action):
            return
        try:
            getattr(job_control, action)(kind, cid)
        except ServiceError:
            pass   # 子任务已经结束、正在停止：不用转了
        self._set(**mark)

    def _sleep(self, seconds: float) -> None:
        """Runner 等子任务时每次查完进度调这里：先转暂停和停止，再睡。"""
        self._sync_child()
        SLEEP(seconds)

    # -- 跑
    def _finish(self, state: str, text: str, error: Optional[str] = None) -> None:
        self._set(state=state, stage=state, text=text, done=True, finished_at=time.time(),
                  result=text if state == "done" else None, error=error, paused=False)

    def _wait_busy(self) -> None:
        """名额被占着：等 BUSY_RETRY_SECONDS（每秒看一次停止），停止了抛 _Stopped。
        等的时候被暂停：state 留着 paused（job_control 写的）；续跑后写回 waiting。"""
        def mark(rec: dict) -> None:
            rec.update(text=BUSY_TEXT, child=None, updated_at=time.time())
            if not rec.get("paused"):
                rec.update(state="waiting", stage="waiting")
        self.handle.edit(mark)
        waited = 0.0
        while waited < BUSY_RETRY_SECONDS:
            rec = self._snap()
            if rec.get("stop_requested"):
                raise _Stopped()
            if not rec.get("paused") and rec.get("state") != "waiting":
                self._set(state="waiting", stage="waiting")
            SLEEP(1)
            waited += 1

    def run(self) -> None:
        progress = _Progress(self.handle)
        try:
            while True:
                try:
                    self.wait_turn()
                    text = remote_tasks.Runner(self.services, progress, sleep=self._sleep).run(self.task)
                except Busy:
                    self._wait_busy()
                    continue
                self._finish("done", f"完成：{text}")
                return
        except _Stopped:
            self._finish("stopped", "停止了")
        except TaskError as e:
            if self._snap().get("stop_requested"):
                self._finish("stopped", "停止了")
            else:
                self._finish("failed", f"没成功：{e}", error=str(e))
        except Exception as e:  # noqa: BLE001
            # 原文只进日志：手机上只说「意外错误」（异常原文可能带本机路径、请求内容）
            _log.exception("组合任务出错：%s", self.handle.id)
            self._finish("failed", "没成功：意外错误，详情看电脑上的日志", error="意外错误")
