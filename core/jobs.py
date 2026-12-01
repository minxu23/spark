"""后台任务的公共规则：两个 app 各有几张任务表（生成、主题总结、信息跟进……），
字段各不相同，但"已结束的任务留多久、最多留几个"和"重任务同时最多跑几个"
是同一套规则，只写一份。

任务注册表（docs/电脑端演进方案.md 决定 4，C3）：每一类任务先在 REGISTRY 上登记，
没登记的类型 start 直接报错。「有没有任务在跑」问 REGISTRY.active_count()。
先在内存里统一，行为不变：任务记录还放在各模块自己的表里（字段、id 的写法、状态接口
返回的内容都不变），注册表只管登记、启动、计数，句柄只是按 (类型, 任务号) 去改那张表。
持久化（C5，core/job_store）：服务启动时 REGISTRY.enable_persistence() 打开 $SPARK_HOME/jobs.sqlite3，
把上次没跑完的记录读回各表、标成「中断」；之后 start 和句柄的每次改动都记一下「脏」，由后台线程落盘。
不调 enable_persistence（测试、tools/ 脚本）就不落盘，行为同 C3。"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Iterable, Optional


def prune_finished(jobs: dict[str, dict], *, retention_seconds: float,
                   max_completed: Optional[int] = None, now: Optional[float] = None) -> None:
    """就地删掉结束超过 retention_seconds 的任务；max_completed 给了的话，已结束的
    只保留最新的这么多个。进行中的任务永远不删。调用方负责加锁。"""
    now = now or time.time()

    def finished_at(job: dict) -> float:
        return job.get("finished_at", job.get("created_at", now))

    for job_id in [jid for jid, job in jobs.items()
                   if job.get("done") and now - finished_at(job) > retention_seconds]:
        jobs.pop(job_id, None)
    if max_completed is not None:
        done = sorted((jid for jid, job in jobs.items() if job.get("done")),
                      key=lambda jid: finished_at(jobs[jid]), reverse=True)
        for job_id in done[max_completed:]:
            jobs.pop(job_id, None)


class JobSlots:
    """同一个 app 里"重"任务（生成报告、会议/节目批量处理、信息跟进批量处理……）
    同时最多跑几个。每个重任务从启动到后台线程退出一直占一个名额——暂停中的
    也算，它的线程还活着、随时会接着跑。

    满了就直接拒绝、让用户知道，不偷偷排队：排队的任务看不到进度也停不掉，
    用户会以为点了没反应又去点一次。"""

    def __init__(self, limit: int):
        self.limit = limit
        self._running = 0
        self._lock = threading.Lock()

    @property
    def running(self) -> int:
        with self._lock:
            return self._running

    def busy_message(self) -> str:
        return f"已经有 {self.limit} 个任务在跑，等其中一个结束再开始"

    def try_acquire(self) -> bool:
        with self._lock:
            if self._running >= self.limit:
                return False
            self._running += 1
            return True

    def release(self) -> None:
        with self._lock:
            self._running = max(0, self._running - 1)

    def start(self, target: Callable[..., Any], *args: Any) -> None:
        """在后台线程里跑 target，跑完（不管成功、出错还是被停止）归还名额。
        调用前必须已经 try_acquire 成功；线程起不来时也归还，再把异常抛给调用方。

        Ollama 闸门：后台线程带上调用线程的闸门持有者身份（llm_gate.carry）。占着闸门的任务
        在本线程里直接调服务函数起的任务（复盘的主题检索经 core/services/direct 调 notes_run.search）算同一个
        任务，不会去等自己占着的闸门。普通 HTTP 请求的线程没有持有者，带过去的是空的，行为不变。
        只带闸门这一个 contextvar，不整份 copy_context：Flask 的请求上下文也在 contextvar 里，
        带进后台线程会让任务读到已经结束的请求。
        共用令牌也共用暂停状态：子任务暂停会让出持有者的闸门，反过来也一样（见 llm_gate.carry 的已知限制）。"""
        from core import llm_gate

        def run() -> None:
            try:
                target(*args)
            finally:
                self.release()

        try:
            threading.Thread(target=llm_gate.carry(run), daemon=True).start()
        except BaseException:
            self.release()
            raise


# ---------------------------------------------------------------- 任务注册表和任务句柄

class UnknownJobKind(LookupError):
    """这类任务没在注册表上登记：不让启动，也拿不到句柄。"""


class _Kind:
    """登记过的一类任务。两种：
    - 有表（table + lock）：任务记录放在模块自己的表里，能 start、能拿句柄，计数数表里没结束的；
    - 只计数（active）：还没有表的（清理工具靠一把运行锁），只算进「有几个任务在跑」，不能 start。
    table 是取表的函数，不是表本身：测试会把模块里的表整个换掉（monkeypatch），每次现取才数得对。"""

    def __init__(self, name: str, table: Optional[Callable[[], dict]], lock: Any,
                 active: Optional[Callable[[], int]]) -> None:
        self.name = name
        self.table = table
        self.lock = lock
        self.active = active
        self.on_change: Optional[Callable[[str], None]] = None   # C5：落盘打开后是 store.touch 的包装

    def count(self) -> int:
        if self.active is not None:
            return int(self.active())
        with self.lock:
            return sum(not job.get("done") for job in list(self.table().values()))


class JobHandle:
    """一个任务的句柄：报进度（update）、暂停、续跑、取消、查是否该停。
    状态都记在任务记录里，键名跟 summit2md 现有的一致（stop_requested、paused），
    没调过 pause/cancel 的任务记录里不会多出这两个键，状态接口返回的内容不变。
    每个方法只在这类任务的锁里改一下记录，不调回调、不等别的锁。"""

    def __init__(self, kind: _Kind, job_id: str) -> None:
        self.kind = kind.name
        self.id = job_id
        self._kind = kind

    def edit(self, fn: Callable[[dict], Any], default: Any = None) -> Any:
        """在这类任务的锁里对记录调 fn(记录)，返回它的结果；记录不在表里返回 default、不调 fn。
        给 update 表达不了的改法用（往日志列表里追加一行这类）。fn 里别再拿这类任务的锁、别调 active_count；
        要碰别的锁只能按改前就有的锁顺序（summit2md 收尾时在 JOBS_LOCK 里放开输出目录、排同步定时器）。"""
        with self._kind.lock:
            job = self._kind.table().get(self.id)
            result = default if job is None else fn(job)
        self._changed()
        return result

    def _changed(self) -> None:
        # 出了任务锁再记脏（C5）：只拿 job_store 的叶子锁，不做 IO
        notify = self._kind.on_change
        if notify is not None:
            notify(self.id)

    def _read(self, fn: Callable[[dict], Any], default: Any = None) -> Any:
        """只读：同 edit，但不记脏（查停止会被模型调用一路频繁地调）。"""
        with self._kind.lock:
            job = self._kind.table().get(self.id)
            return default if job is None else fn(job)

    _with_job = edit

    def update(self, **values: Any) -> None:
        """改记录（进度、阶段、结果）。done=True 时没给 finished_at 就记上现在。记录已经不在表里时抛 KeyError（同原来的写法）。"""
        if values.get("done"):
            values.setdefault("finished_at", time.time())
        with self._kind.lock:
            self._kind.table()[self.id].update(values)
        self._changed()

    def snapshot(self) -> Optional[dict]:
        """记录的一份浅拷贝；不在表里返回 None。"""
        return self._read(dict)

    def cancel(self) -> bool:
        """请求停止。暂停中的也一并放开，好让等待的循环马上看到停止。已结束或不在表里返回 False。"""
        def apply(job: dict) -> bool:
            if job.get("done"):
                return False
            job["stop_requested"] = True
            job["paused"] = False
            return True
        return self._with_job(apply, False)

    def pause(self) -> bool:
        """请求暂停。已结束、已请求停止或不在表里返回 False。"""
        def apply(job: dict) -> bool:
            if job.get("done") or job.get("stop_requested"):
                return False
            job["paused"] = True
            return True
        return self._with_job(apply, False)

    def resume(self) -> bool:
        """续跑。已结束或不在表里返回 False。"""
        def apply(job: dict) -> bool:
            if job.get("done"):
                return False
            job["paused"] = False
            return True
        return self._with_job(apply, False)

    def should_stop(self) -> bool:
        """该不该停：可以直接当 stop_flag 传给 core.llm、llm_gate.hold。"""
        return bool(self._read(lambda job: job.get("stop_requested"), False))

    def is_paused(self) -> bool:
        return bool(self._read(lambda job: job.get("paused"), False))


class JobRegistry:
    """所有任务类型的登记处。

    锁的规矩：注册表自己的锁只护着「登记了哪些类型」，数数和改记录时只拿那一类任务的锁，
    一次只拿一把、不嵌套。所以别在拿着某类任务的锁时调 active_count（tags 的锁不可重入）。
    注册表自己不碰 llm_gate、JobSlots、sync_lock。start 的 admit 在任务锁里跑，可以调别的锁
    （复盘占 llm_gate 闸门、summit2md 占 HEAVY_JOBS 名额），但只能按改前就有的锁顺序（任务锁在外）。"""

    def __init__(self) -> None:
        self._kinds: dict[str, _Kind] = {}
        self._guard = threading.Lock()
        self._store = None   # C5：enable_persistence 之后是 core.job_store.JobStore

    def register(self, name: str, *, table: Optional[Callable[[], dict]] = None, lock: Any = None,
                 active: Optional[Callable[[], int]] = None) -> None:
        """登记一类任务：给 table（取表的函数）和 lock，或者只给 active（数在跑几个的函数）。
        同名再登记就替换（模块被重新导入时）。
        lock 在登记时固定（table 每次现取，lock 不是）：测试和代码都不要整个替换模块的锁对象，
        否则注册表拿的还是旧锁，跟模块自己用的锁不是同一把。"""
        if (table is None) == (active is None) or (table is not None and lock is None):
            raise ValueError("登记任务类型要么给 table 和 lock，要么只给 active")
        kind = _Kind(name, table, lock, active)
        with self._guard:
            self._kinds[name] = kind
            store = self._store
        if store is not None and table is not None:
            self._attach(store, kind)

    def kinds(self) -> list[str]:
        with self._guard:
            return sorted(self._kinds)

    def _kind(self, name: str, *, need_table: bool) -> _Kind:
        with self._guard:
            kind = self._kinds.get(name)
        if kind is None:
            raise UnknownJobKind(f"任务类型 {name!r} 没有登记，不能启动")
        if need_table and kind.table is None:
            raise UnknownJobKind(f"任务类型 {name!r} 只登记了计数，不能通过注册表启动")
        return kind

    def start(self, name: str, job_id: str, record: dict,
              admit: Optional[Callable[[dict], None]] = None) -> JobHandle:
        """登记一个新任务，返回它的句柄。没登记的类型抛 UnknownJobKind，表不动。
        admit(表)：在这类任务的锁里、放进记录之前调，用来查「有没有在跑的」、清旧记录；
        它抛异常就不放进记录。查和放在同一把锁里，两个请求不会同时通过检查。"""
        kind = self._kind(name, need_table=True)
        with kind.lock:
            table = kind.table()
            if admit is not None:
                admit(table)
            table[job_id] = record
        handle = JobHandle(kind, job_id)
        handle._changed()
        return handle

    def handle(self, name: str, job_id: str) -> JobHandle:
        """按任务号拿句柄（记录可能已经不在表里，见各方法的说明）。"""
        return JobHandle(self._kind(name, need_table=True), job_id)

    def count(self, name: str) -> int:
        """一类任务里没结束的有几个。没登记的类型抛 UnknownJobKind。"""
        return self._kind(name, need_table=False).count()

    def active_count(self, exclude: Iterable[str] = ()) -> int:
        """登记过的各类任务里，没结束的一共几个。exclude：不数的类型。"""
        skip = set(exclude)
        with self._guard:
            kinds = [k for k in self._kinds.values() if k.name not in skip]
        return sum(k.count() for k in kinds)

    def list_jobs(self) -> list[dict]:
        """有表的各类任务的摘要：kind、id、stage（没有就取 phase）、done、paused、created_at。
        没结束的在前，同组里 created_at 新的在前。只拷这几个字段，一次只拿一类任务的锁；空记录不列。"""
        with self._guard:
            kinds = [k for k in self._kinds.values() if k.table is not None]
        out: list[dict] = []
        for k in kinds:
            with k.lock:
                for job_id, job in list(k.table().items()):
                    if job:
                        out.append({"kind": k.name, "id": job_id, "stage": job.get("stage", job.get("phase")),
                                    "done": bool(job.get("done")), "paused": bool(job.get("paused")),
                                    "created_at": job.get("created_at")})
        out.sort(key=lambda j: (j["done"], -(j["created_at"] if isinstance(j["created_at"], (int, float)) else 0)))
        return out

    # ------------------------------------------------------------ 落盘（C5，core/job_store）

    def enable_persistence(self, path: Optional[str] = None, *, thread: bool = True):
        """打开任务记录库，把登记过的每类有表的任务接上（读回上次的记录、之后的改动落盘）。
        返回 JobStore；库打不开时它的 ok 为 False，任务照旧只在内存里（已记日志）。
        之后再登记的类型登记时就接上。重复调先关掉旧的。"""
        from core import job_store
        self.disable_persistence()
        store = job_store.JobStore(path, thread=thread)
        store.open()
        with self._guard:
            self._store = store
            kinds = [k for k in self._kinds.values() if k.table is not None]
        for kind in kinds:
            self._attach(store, kind)
        store.mark_ready()   # 都读回完了才对旧行、开写线程；之后再登记的类型在 attach 里一次做完登记和读回
        return store

    def disable_persistence(self) -> None:
        """写完脏记录、关库，句柄不再记脏。没打开时什么都不做。"""
        with self._guard:
            store, self._store = self._store, None
            kinds = list(self._kinds.values())
        for kind in kinds:
            kind.on_change = None
        if store is not None:
            store.close()

    @staticmethod
    def _attach(store, kind: _Kind) -> None:
        if not store.ok:
            return
        name = kind.name
        store.attach(name, kind.table, kind.lock)
        kind.on_change = lambda job_id: store.touch(name, job_id)


REGISTRY = JobRegistry()
