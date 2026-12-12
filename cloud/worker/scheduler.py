"""处理进程：定时检查公共订阅、处理新内容，一次只跑一个（云端第 1 步方案 2.3、8.1 节）。

- 同一个数据目录同时只能有一个处理者：public/state/locks/worker.lock（flock，非阻塞）。
  worker 和 admin sub check 都要拿它；拿不到就说「已有处理在跑」并退出，不排队。
- 启动时把上一次没收尾的任务记录（running）改成 interrupted。已经处理完的条目按处理记录跳过，
  没做完的那一条下次检查照常列出来（文件都经 core/atomic 写，不会留半个）。
- 每一轮：订阅列表里 auto_check 为真的逐个「检查 → 处理」，每个订阅一条任务记录（jobs 表）。
- 停止：stop 事件置上以后，当前这一条做完或被打断就退出（stop_flag 交给处理代码），不再开新的订阅。
  SIGTERM、SIGINT 都置这个事件（cli 里装）。
- 管理请求（云端第 2 步第 5 批，cloud/worker/requests.py）：每轮开头先跟 subscriptions.json 对账
  （catalog.reconcile），再执行等着的管理请求，然后才检查订阅。两轮之间每 POLL_SECONDS 秒醒一次：
  写心跳；有等着的请求就拿处理锁执行（拿不到就等下一次）。等待用 stop 事件，收到信号立刻醒。
- 心跳写在 worker_state：heartbeat（每次醒来）、round_started、round_finished。写不进库只记日志。
- 费用和预算（云端第 2 步第 8 批，cloud/worker/spend.py）：Settings.usage 是查用量的入口（main.settings 给
  spend.UsageSource；为 None 时不查）。每轮开头、要检查的订阅不是空的才查一次；每个订阅检查到新内容、
  要调 seam.process 之前先过预算闸门（spend.gate，cloud.json 的预算项每次重读），到上限就不调，任务记录 found 照写、selected 为 0、
  error 写「本月预算已到上限，暂停处理」、状态是 stopped（不记成 failed，免得塞满后台「失败的」一栏）。
  调完 seam.process（成功、出错都算）再查一次，前后累计值的差写进 jobs.cost_micros。
  闸门放在 run_sub 里：管理员的「立刻检查」（cloud/worker/requests.py）也走 run_sub，同样被挡。
  查用量失败不让处理停下（方案 6.4 节、8.2 第 6 条）。
- 告警行（发邮件那一批，cloud/alerts.py；Cloud Monitoring 按日志发邮件）：
  - 每轮开头查一次数据盘用量，超过 DISK_ALERT_PERCENT（90%）打 SPARK_ALERT kind=disk_full。
    一天（UTC）最多一次：打过的日子记在 worker_state 的 disk_alert_day，重启也不重复打。
    先打告警再写标记；标记写不进库时，用进程内的当天标记去重（重启后可能多打一次，不会丢）。
  - 心跳：每小时打一行 SPARK_HEARTBEAT worker（行首没有前缀）。Cloud Monitoring 2 小时数不到就发邮件，
    防止字段名写错、Ops Agent 停了让告警悄悄失效。
  - 同一个订阅的任务连着失败到 JOB_FAIL_STREAK（3）次，打 SPARK_ALERT kind=job_failures。
    只在正好到 3 次的那一次打（从任务表里数，不另存计数）；中间成功一次就重新数。
- 广场剪藏草稿（v0.3 第 c 批）：每轮开头（不带 only 时）清掉 24 小时没发布的草稿（square_clips.purge_drafts）。
- 私有区清理（v0.4 第 3 批，cloud/worker/private_trash.py）：每轮开头（不带 only 时）看一眼，一天（UTC）一次：
  清过期的回收区格子（满 Settings.trash_days 天）、每个账号 tmp/ 里过时的临时文件。
  做过的日子记在 worker_state 的 private_clean_day，重启也不重复做；写不进库时用进程内的标记。
"""

from __future__ import annotations

import contextlib
import datetime
import fcntl
import os
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Iterator, Optional

from cloud import alerts, config, db
from cloud.processing import policy as _policy
from cloud.public import admin_requests, library
from cloud.public import subscriptions as public_subs
from cloud.public import spend_store
from cloud.public import square_clips
from cloud.worker import jobs, private_trash, spend
from cloud.worker import requests as admin_work

LOCK_NAME = "worker.lock"
POLL_SECONDS = 30
DISK_ALERT_PERCENT = 90
DISK_ALERT_KEY = "disk_alert_day"
JOB_FAIL_STREAK = 3
PRIVATE_CLEAN_KEY = "private_clean_day"


class Busy(RuntimeError):
    """同一个数据目录已有处理在跑（另一个 worker 或 admin sub check）。"""


@contextlib.contextmanager
def processing_lock(lib: library.PublicLibrary) -> Iterator[None]:
    os.makedirs(lib.locks_dir, mode=library.PRIVATE_MODE, exist_ok=True)
    path = os.path.join(lib.locks_dir, LOCK_NAME)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy("这个数据目录已有处理在跑（worker 或 admin sub check），等它跑完再试") from None
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@dataclass
class Settings:
    data_root: str
    policy: _policy.Policy
    max_items: int
    check_interval: int
    budget: config.BudgetConfig = field(default_factory=config.BudgetConfig)
    usage: Optional[Callable[[], "spend.Usage"]] = field(default=None, repr=False)   # None：不查用量
    trash_days: int = config.DEFAULT_PRIVATE_TRASH_DAYS     # 私有区回收区保留几天（cloud.json 的 private_trash_days）


def _seam():
    """用到时才导入处理代码（apps.summit 很重）；接口进程、admin 的账号命令不会带进来。"""
    from cloud.processing import seam
    return seam


class Worker:
    def __init__(self, settings: Settings, *, stop: Optional[threading.Event] = None,
                 log: Optional[Callable[[str], None]] = None):
        _policy.verify(settings.policy)
        self.settings = settings
        self.lib = library.locate(settings.data_root)
        self.stop = stop or threading.Event()
        self._log = log or (lambda msg: None)
        self.meter = spend.Meter(settings.usage, log=self.log, secrets=self._secrets())
        self._budget_bad = False
        self._disk_alert_day: Optional[str] = None      # 进程内的当天标记（库写不进去时去重用）
        self._private_clean_day: Optional[str] = None   # 同上，私有区清理用
        self._last_heartbeat: Optional[float] = None

    def _secrets(self) -> list[str]:
        return [s for s in (self.settings.policy.model.api_key, self.settings.policy.asr.api_key) if s]

    def log(self, msg: str) -> None:
        self._log(msg)

    def budget(self) -> config.BudgetConfig:
        """cloud.json 的预算项，每次重读（管理员改了文件不用重启 worker，跟管理后台看到的一样）。
        读不出来时用启动时的值，记一行日志（固定的一句，不带文件内容）；连着读不出来只记一次。"""
        try:
            cfg = config.load_budget(self.settings.data_root)
        except config.ConfigError:
            if not self._budget_bad:
                self.log("cloud.json 的预算项读不出来，按 worker 启动时的值判断预算")
            self._budget_bad = True
            return self.settings.budget
        self._budget_bad = False
        return cfg

    def should_stop(self) -> bool:
        return self.stop.is_set()

    # -------------------------------------------------------------- 一个订阅

    def run_sub(self, conn, sub: dict, trigger: str) -> dict:
        """检查并处理一个订阅，记一条任务。返回任务记录。"""
        seam = _seam()
        name = sub.get("name") or ""
        kind = sub.get("kind") if sub.get("kind") in ("podcast", "track") else "track"
        job_id = jobs.start(conn, sub_id=sub["id"], sub_name=name, kind=kind, trigger=trigger)
        counts: dict = {}
        secrets = self._secrets()
        before = after = None
        processing = False
        try:
            got = seam.check(self.lib, sub)
            if got.get("error"):
                jobs.finish(conn, job_id, status="failed", error=seam._scrub(f"检查失败：{got['error']}", secrets))
                self.log(f"「{name}」检查失败")
                self.check_failures(conn, sub)
                return jobs.get(conn, job_id)
            counts["found"] = got.get("new_count") or 0
            if not counts["found"] or self.should_stop():
                jobs.finish(conn, job_id, status="stopped" if self.should_stop() else "ok", counts=counts)
                return jobs.get(conn, job_id)
            before = self.meter.current(conn)
            verdict = spend.gate(conn, self.budget(), log=self.log)
            if verdict.paused:
                counts["selected"] = 0
                jobs.finish(conn, job_id, status="stopped", counts=counts, error=spend_store.PAUSE_MESSAGE)
                self.log(f"「{name}」新内容 {counts['found']} 条：{spend_store.PAUSE_MESSAGE}")
                return jobs.get(conn, job_id)
            processing = True
            try:
                res = seam.process(self.lib, sub, self.settings.policy, max_items=self.settings.max_items,
                                   stop_flag=self.should_stop, progress=lambda m: self.log(f"「{name}」{m}"))
            finally:
                after = self.meter.refresh(conn)
            counts = {k: res[k] for k in jobs.COUNT_FIELDS}
            if res.get("blocked"):
                try:
                    from cloud.accounts import fetch_tasks
                    fetch_tasks.open_tasks(conn, job_id, sub["id"], res["blocked"])      # 批 6d：被 YouTube 拦的记成补取任务
                except sqlite3.Error as e:
                    self.log(f"「{name}」补取任务没记上：{type(e).__name__}")
            error = "；".join(res.get("errors") or [])
            jobs.finish(conn, job_id, status="stopped" if res.get("stopped") else "ok", counts=counts, error=error)
        except Exception as e:  # noqa: BLE001  一个订阅出错不影响别的订阅
            try:
                jobs.finish(conn, job_id, status="failed", counts=counts,
                            error=seam._scrub(f"处理出错：{type(e).__name__}: {e}", secrets))
            except (LookupError, sqlite3.Error):
                pass   # 已经收过尾（收尾那一步本身出错）或库写不进去：下次启动时没收尾的记成 interrupted
            self.log(f"「{name}」处理出错：{type(e).__name__}")
        if processing:
            try:
                jobs.set_cost(conn, job_id, spend_store.job_cost(before, after))
            except sqlite3.Error as e:
                self.log(f"「{name}」花费写不进库：{type(e).__name__}")
        row = jobs.get(conn, job_id)
        self.check_failures(conn, sub)
        self.log(f"「{name}」新内容 {row['found']} 条，这次处理 {row['selected']} 条：成功 {row['processed']}，"
                 f"失败 {row['failed']}，等转写 {row['waiting']}，等补取 {row['pending_fetch']}")
        return row

    # -------------------------------------------------------------- 告警

    def check_failures(self, conn, sub: dict) -> None:
        """这个订阅连着失败正好到 JOB_FAIL_STREAK 次时打一行告警。查库出错只记日志。"""
        try:
            n = jobs.failure_streak(conn, sub["id"], limit=JOB_FAIL_STREAK + 1)
        except sqlite3.Error as e:
            self.log(f"数不了连着失败的次数：{type(e).__name__}")
            return
        if n == JOB_FAIL_STREAK:
            alerts.emit("job_failures", f"订阅「{sub.get('name') or sub['id']}」连着 {n} 次处理失败。"
                                        "看管理后台的任务页或 journalctl -u spark-worker")

    def check_disk(self, conn, *, usage=shutil.disk_usage, today: Optional[str] = None) -> Optional[int]:
        """数据盘用量超过 DISK_ALERT_PERCENT 时打告警，一天最多一次。返回用量百分比（查不到返回 None）。"""
        try:
            u = usage(self.settings.data_root)
        except OSError as e:
            self.log(f"查不了数据盘用量：{type(e).__name__}")
            return None
        if not u.total:
            return None
        percent = u.used * 100 // u.total
        if u.used * 100 <= DISK_ALERT_PERCENT * u.total:     # 不超过 90% 不告警
            return percent
        day = today or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        # 先看当天有没有打过：库里的标记，或者进程内的标记（写库失败时靠它去重）
        if self._disk_alert_day == day:
            return percent
        try:
            if admin_requests.worker_state(conn).get(DISK_ALERT_KEY, {}).get("value") == day:
                self._disk_alert_day = day
                return percent
        except sqlite3.Error as e:
            self.log(f"磁盘告警的日子读不出来：{type(e).__name__}")
        # 先打告警，再写标记：库写不进去不能让告警丢掉
        alerts.emit("disk_full", f"数据盘用了 {percent}%（超过 {DISK_ALERT_PERCENT}%），"
                                 f"剩 {u.free // (1024 * 1024)} MB")
        self._disk_alert_day = day
        try:
            admin_requests.beat(conn, DISK_ALERT_KEY, day)
        except sqlite3.Error as e:
            self.log(f"磁盘告警的日子写不进库：{type(e).__name__}，今天靠进程内的标记去重")
        self.log(f"数据盘用了 {percent}%，超过 {DISK_ALERT_PERCENT}%")
        return percent

    def heartbeat(self, now: Optional[float] = None) -> bool:
        """每小时打一行心跳（alerts.HEARTBEAT_LINE）。第一次调用马上打。打了返回 True。
        用 monotonic 计时，系统时间跳变不影响。"""
        t = time.monotonic() if now is None else now
        if self._last_heartbeat is not None and t - self._last_heartbeat < alerts.HEARTBEAT_EVERY_SECONDS:
            return False
        self._last_heartbeat = t
        alerts.heartbeat()
        return True

    # -------------------------------------------------------------- 一轮

    def beat(self, conn, key: str, value: str = "") -> None:
        """写一条 worker_state。写不进库只记日志，不打断处理。"""
        try:
            admin_requests.beat(conn, key, value or str(os.getpid()))
        except sqlite3.Error as e:
            self.log(f"worker 状态写不进库：{type(e).__name__}")

    def run_once(self, *, trigger: str = "schedule", only: Optional[str] = None) -> list[dict]:
        """跑一轮。only 给了订阅 id 时只跑它（不看 auto_check，也不执行管理请求）。拿不到处理锁抛 Busy。"""
        library.ensure(self.lib)
        out = []
        with processing_lock(self.lib):
            conn = db.open_db(self.settings.data_root)
            try:
                self.beat(conn, "round_started")
                self.beat(conn, "heartbeat")
                self.meter.begin_round()
                self.check_disk(conn)
                n = jobs.interrupt_stale(conn)
                if n:
                    self.log(f"上次有 {n} 条任务没收尾，记成 interrupted")
                admin_work.reconcile(self, conn)
                if only is None:
                    self.purge_square_drafts(conn)
                    self.clean_private(conn)
                    self.close_accounts(conn)
                if only is None:
                    try:
                        admin_work.run_pending(self, conn)
                    except sqlite3.Error as e:   # 库被占太久：请求留到下次，这一轮照常检查订阅
                        self.log(f"管理请求这次没执行：{type(e).__name__}")
                    try:
                        admin_work.run_probes(self, conn)
                    except sqlite3.Error as e:
                        self.log(f"订阅建议这次没探：{type(e).__name__}")
                    try:
                        admin_work.run_transfers(self, conn)
                    except sqlite3.Error as e:
                        self.log(f"订阅建议转公共这次没做：{type(e).__name__}")
                subs = public_subs.list_all(self.lib)
                if only is not None:
                    subs = [s for s in subs if s.get("id") == only]
                else:
                    subs = [s for s in subs if s.get("auto_check", True)]
                if subs and self.meter.enabled and not self.should_stop():
                    self.meter.refresh(conn)
                for sub in subs:
                    if self.should_stop():
                        break
                    try:
                        out.append(self.run_sub(conn, sub, trigger))
                    except (sqlite3.Error, LookupError) as e:   # 任务记录写不进库：跳过这个订阅，接着做别的
                        self.log(f"「{sub.get('name') or ''}」任务记录写不进库：{type(e).__name__}")
                self.beat(conn, "round_finished")
            finally:
                conn.close()
        return out

    def purge_square_drafts(self, conn) -> int:
        """清 24 小时没发布的广场剪藏草稿（cloud/public/square_clips.purge_drafts）。出错只记日志，不挡这一轮。"""
        try:
            n = square_clips.purge_drafts(conn, self.lib)
        except Exception as e:  # noqa: BLE001  清草稿失败不该让这一轮停下
            self.log(f"清广场草稿时出错：{type(e).__name__}")
            return 0
        if n:
            self.log(f"清掉 {n} 个过期的广场草稿")
        return n

    def close_accounts(self, conn) -> dict:
        """到期的注销账号：删私有库、删个人数据、账号改成墓碑（cloud/accounts/closing.py）。出错只记日志，不挡这一轮。"""
        from cloud.accounts import closing
        try:
            out = closing.run_due(conn, self.settings.data_root, lib=self.lib, log=self.log)
        except Exception as e:  # noqa: BLE001  清除失败留到下一轮
            self.log(f"账号清除出错：{type(e).__name__}")
            return {"closed": 0, "failed": 0}
        if out["closed"] or out["failed"]:
            self.log(f"账号清除：完成 {out['closed']} 个，留到下一轮 {out['failed']} 个")
        return out

    def clean_private(self, conn, *, today: Optional[str] = None, now: Optional[float] = None) -> Optional[dict]:
        """一天（UTC）一次：清私有区过期的回收区格子和过时的临时文件。今天做过返回 None。出错只记日志，不挡这一轮。"""
        day = today or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        if self._private_clean_day == day:
            return None
        try:
            if admin_requests.worker_state(conn).get(PRIVATE_CLEAN_KEY, {}).get("value") == day:
                self._private_clean_day = day
                return None
        except sqlite3.Error as e:
            self.log(f"私有区清理的日子读不出来：{type(e).__name__}")
        try:
            out = private_trash.clean(self.settings.data_root, conn, days=self.settings.trash_days, now=now,
                                      log=self.log)
        except Exception as e:  # noqa: BLE001  清理失败不该让这一轮停下；明天再试
            self.log(f"私有区清理出错：{type(e).__name__}")
            return None
        self._private_clean_day = day
        self.beat(conn, PRIVATE_CLEAN_KEY, day)
        self.log(f"私有区清理：回收区过期 {out['expired']} 个，过时临时文件 {out['tmp']} 个，出错的账号 {out['failed']} 个")
        return out

    def poll_requests(self) -> int:
        """两轮之间醒来时调：写心跳；有等着的（或上次没收尾的）管理请求就拿处理锁执行。返回执行了几条。
        处理锁被占（admin sub check）就这次不做。出错只记日志，不让 worker 退出。"""
        try:
            conn = db.open_db(self.settings.data_root)
        except (sqlite3.Error, OSError) as e:
            self.log(f"打不开数据库：{type(e).__name__}")
            return 0
        try:
            self.beat(conn, "heartbeat")
            from cloud.accounts import suggestions
            if (not admin_requests.open_count(conn) and not suggestions.pending_probes(conn, 1)) or self.should_stop():
                return 0
            library.ensure(self.lib)
            with processing_lock(self.lib):
                self.meter.begin_round()
                return len(admin_work.run_pending(self, conn)) + admin_work.run_probes(self, conn)
        except Busy:
            return 0
        except Exception as e:  # noqa: BLE001  等待期间出的错不该让常驻的 worker 退出
            self.log(f"执行管理请求时出错：{type(e).__name__}")
            return 0
        finally:
            conn.close()

    def run_forever(self, sleep: Callable[[float], bool] = None) -> int:
        """一轮接一轮，中间等 check_interval 秒；等的时候每 POLL_SECONDS 秒醒一次看管理请求。
        stop 置上就退出。sleep(秒) 返回真表示该停了。"""
        wait = sleep or (lambda secs: self.stop.wait(secs))
        while not self.should_stop():
            started = time.monotonic()
            self.heartbeat()
            try:
                self.run_once()
            except Busy:
                self.log("admin sub check 正拿着处理锁：这一轮跳过")
            except public_subs.StoreCorrupt as e:
                self.log(f"公共订阅列表读不出来，这一轮跳过：{e}")
            if self.should_stop():
                break
            left = max(0.0, self.settings.check_interval - (time.monotonic() - started))
            waited = 0.0
            while waited < left:
                chunk = min(float(POLL_SECONDS), left - waited)
                if wait(chunk) or self.should_stop():
                    return 0
                waited += chunk
                if waited >= left or time.monotonic() - started >= self.settings.check_interval:
                    break
                self.heartbeat()
                self.poll_requests()
        return 0
