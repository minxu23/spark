"""任务记录落盘（docs/电脑端演进方案.md 决定 4，C5）：服务重启后，任务记录还在。

- 一个 SQLite 文件：$SPARK_HOME/jobs.sqlite3（标准库 sqlite3，WAL）。一行一个任务，键是 (类型, 任务号)，
  存记录的 JSON 快照，外加 seq、done、created_at、updated_at。
- 怎么写：句柄改了记录（start、update、edit、cancel/pause/resume）只把 (类型, 任务号) 记成「脏」，
  这一步只拿一把很小的锁、加进一个集合，不做 IO。一个后台写线程每 FLUSH_INTERVAL 秒
  把脏的记录写进去：在这类任务的锁里 json.dumps 一份（毫秒级），出了锁再写库。
  所以请求和任务线程从不等磁盘；只读的 edit（轮询状态、查停止）也只是记一下脏，快照没变就不写。
  代价：进程被硬杀时，最后不到 FLUSH_INTERVAL 秒的改动没落盘。没跑完的任务反正标成「中断」，丢的只是最后几行进度。
  正常退出（atexit，包括 SIGTERM）会再写一次。
- 新旧不会颠倒：写库只在 _flush_lock 里做，快照也在这把锁里取，取得晚的一定写得晚；
  库里每行还带 seq（每写一次加一，打开库时从库里最大的 seq 往上数），
  UPSERT 只在新 seq 更大时才覆盖。旧快照覆盖不了新快照。
- 存什么：记录原样转 JSON。转不了的值：set/tuple 转成列表，别的转成 str（读回来是字符串，只用于显示）。
  log 列表只存最后 LOG_LINES 行。整份 JSON 超过 MAX_RECORD_BYTES 时，从最大的顶层字段清起、清到够小为止：
  列表存成 []，字典和字符串存成 null，键都留着；加 "_truncated": true。字典存 null 不存 {}：
  现有读法都按 null 安全（`(job.get("result") or {})`、`if job.get("config")`），而且会议页把 config 为 null
  当成「没有快照」停用重试按钮，存 {} 反而会让按钮拿空配置去重试。
  键名像密钥的字段（is_secret_key：以 api_key/apikey/_key/secret/password/token 结尾，或叫 authorization/cookie；
  NOT_SECRET 里的已知字段除外；任意层级）一律去掉：任务记录现在本来就不放钥匙，这里再兜一层。
- 重启后：enable 时把库里的记录读回各类任务的表里（表里已有同号的不覆盖）。没跑完的标成结束：
  done=True、interrupted=True、error（原来没有错误时）写 INTERRUPTED_MESSAGE、有 stage/phase 字段的改成「中断」、
  finished_at 记成最后一次落盘的时间。读回来的记录也写回库里（done=1），再重启不会再改一遍。
  超过 MAX_AGE_SECONDS（24 小时，各类任务里最长的保留时间）的不读、直接删；每类最多读回 MAX_ROWS_PER_KIND 个。
  不续跑（续跑不在 C5 里）。
- 清旧行：跟内存同一套保留规则——各模块照旧在 admit 里 prune_finished 清内存表；
  写线程每 SWEEP_INTERVAL 秒对一遍：库里有、表里已经没有的行删掉。所以库里留什么、留多久，跟内存一样。
  已知空档：各模块有几处直接从表里 pop 记录、不经句柄（summit 的移除任务、启动失败回滚，notes 的几处），
  这些不记脏，要等下一次对旧行（最多 SWEEP_INTERVAL 秒）才从库里删。这段时间里进程被硬杀，
  被 pop 的记录重启后会回来；当时没跑完的会以「中断」的样子回来。
- 出错不拦服务：被锁住、打不开、写不进去，都只记日志，任务照旧只在内存里跑。
  库文件坏了，或 user_version 不认识（比代码新），把它连同 -wal、-shm 改名挪开
  （jobs.sqlite3.corrupt-<时间> / jobs.sqlite3.unknown-<时间>，不删），新建一个空库。
  同一个库同时只给一个进程写：$SPARK_HOME/locks/jobs-store.lock 上的 flock。快速重启时旧进程还在收尾，
  拿锁最多等 LOCK_WAIT_SECONDS 秒，还拿不到就只在内存里跑（记 warning）。
- 对旧行要等所有登记过的类型都读回完（mark_ready）才做：没读回的类型表是空的，对一遍会把它的行全删掉。
  写线程也从 mark_ready 才开始跑。

只在服务启动时（spark.main → REGISTRY.enable_persistence）打开。测试和 tools/ 脚本不调就不落盘。"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from typing import Any, Callable, Iterable, Optional

log = logging.getLogger(__name__)

FILENAME = "jobs.sqlite3"
LOG_LINES = 200
MAX_RECORD_BYTES = 512 * 1024
MAX_AGE_SECONDS = 24 * 3600
MAX_ROWS_PER_KIND = 200
FLUSH_INTERVAL = 0.5
SWEEP_INTERVAL = 60.0
BUSY_TIMEOUT_MS = 1000
LOCK_WAIT_SECONDS = 10.0
LOCK_POLL_SECONDS = 0.1
SCHEMA_VERSION = 1
INTERRUPTED_MESSAGE = "服务重启时这个任务还没跑完，已中断"
INTERRUPTED_STAGE = "中断"
# 键名小写、- 换成 _ 后：以这些结尾的去掉（anthropic_api_key、x-api-key、refresh_token……）
SECRET_SUFFIXES = ("api_key", "apikey", "_key", "secret", "password", "token")
SECRET_NAMES = frozenset({"authorization", "cookie"})
# 以 _key 结尾但不是钥匙的已知字段（grep 过任务记录和它们带的结果）：会议任务的输出目录键、检索结果的去重键
NOT_SECRET = frozenset({"output_key", "title_key"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    kind TEXT NOT NULL,
    id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    done INTEGER NOT NULL,
    created_at REAL,
    updated_at REAL NOT NULL,
    record TEXT NOT NULL,
    PRIMARY KEY (kind, id)
)"""

_UPSERT = """
INSERT INTO jobs (kind, id, seq, done, created_at, updated_at, record) VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (kind, id) DO UPDATE SET
    seq = excluded.seq, done = excluded.done, created_at = excluded.created_at,
    updated_at = excluded.updated_at, record = excluded.record
WHERE excluded.seq > jobs.seq"""


def default_path() -> str:
    from core import paths
    return os.path.join(paths.spark_home(), FILENAME)


def _lock_dir() -> str:
    from core import paths
    return paths.lock_dir()


def _json_default(value: Any) -> Any:
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    return str(value)


def is_secret_key(key: Any) -> bool:
    name = str(key).lower().replace("-", "_")
    if name in NOT_SECRET:
        return False
    return name in SECRET_NAMES or name.endswith(SECRET_SUFFIXES)


def _scrub(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items() if not is_secret_key(k)}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


def serialize(job: dict) -> str:
    """一条记录转成要存的 JSON（规则见模块说明）。调用方在这类任务的锁里调：只做内存操作。"""
    rec = dict(job)
    lines = rec.get("log")
    if isinstance(lines, list) and len(lines) > LOG_LINES:
        rec["log"] = lines[-LOG_LINES:]
    text = json.dumps(rec, ensure_ascii=False, default=_json_default)
    low = text.lower()
    if any(word in low for word in ("key", "secret", "password", "token", "authorization", "cookie")):
        text = json.dumps(_scrub(json.loads(text)), ensure_ascii=False)
    if len(text.encode("utf-8")) > MAX_RECORD_BYTES:
        small: dict = json.loads(text)
        sizes = {k: len(json.dumps(v, ensure_ascii=False).encode("utf-8")) for k, v in small.items()}
        total = len(text.encode("utf-8"))
        for k in sorted(sizes, key=sizes.get, reverse=True):   # 从最大的字段清起，清到够小为止
            if total <= MAX_RECORD_BYTES:
                break
            v = small[k]
            if v is None or isinstance(v, (bool, int, float)):
                continue
            small[k] = [] if isinstance(v, list) else None
            total -= sizes[k] - (2 if isinstance(v, list) else 4)
        small["_truncated"] = True
        text = json.dumps(small, ensure_ascii=False)
    return text


def mark_interrupted(rec: dict, updated_at: float) -> dict:
    """没跑完的记录读回来时改成「中断」（就地改，返回它）。"""
    rec["done"] = True
    rec["interrupted"] = True
    rec["finished_at"] = updated_at
    if not rec.get("error"):
        rec["error"] = INTERRUPTED_MESSAGE
    for key in ("stage", "phase"):
        if key in rec:
            rec[key] = INTERRUPTED_STAGE
    if "message" in rec:
        rec["message"] = INTERRUPTED_MESSAGE
    if "ok" in rec:
        rec["ok"] = False
    for key in ("paused", "pause_after_current"):
        if key in rec:
            rec[key] = False
    if isinstance(rec.get("log"), list):
        rec["log"].append(f"⚠️ {INTERRUPTED_MESSAGE}")
    return rec


class _Unusable(Exception):
    """库文件用不了（坏了、版本不认识）：tag 是挪开后文件名里的标记。"""

    def __init__(self, tag: str, why: str) -> None:
        super().__init__(why)
        self.tag = tag
        self.why = why


class _Source:
    """存储眼里的一类任务：取表的函数和它的锁（同 jobs._Kind）。"""

    def __init__(self, name: str, table: Callable[[], dict], lock: Any) -> None:
        self.name = name
        self.table = table
        self.lock = lock


class JobStore:
    """一个库文件。open() 失败时 ok 为 False，之后所有方法都是空操作（任务只在内存里）。"""

    def __init__(self, path: Optional[str] = None, *, thread: bool = True,
                 now: Callable[[], float] = time.time) -> None:
        self.path = path or default_path()
        self.ok = False
        self._now = now
        self._thread_wanted = thread
        self._conn: Optional[sqlite3.Connection] = None
        self._lock_fd: Optional[int] = None
        self._sources: dict[str, _Source] = {}
        self._dirty: set[tuple[str, str]] = set()
        self._dirty_lock = threading.Lock()      # 叶子锁：拿着它不再拿别的锁
        self._flush_lock = threading.RLock()     # 写库、读库、取快照都在这里面；顺序：_flush_lock → 任务锁
        self._written: dict[tuple[str, str], bytes] = {}   # 上次写进去的快照的摘要：没变就不写
        self._seq = 0
        self._wake = threading.Event()
        self._stopping = False
        self._thread: Optional[threading.Thread] = None
        self._last_sweep = 0.0
        self._ready = False   # mark_ready 之前不对旧行
        self._errors = 0

    # ------------------------------------------------------------ 打开、关闭

    def open(self) -> bool:
        try:
            folder = _lock_dir()
            os.makedirs(folder, exist_ok=True)
            fd = os.open(os.path.join(folder, "jobs-store.lock"), os.O_CREAT | os.O_RDWR, 0o600)
            if not self._take_lock(fd):
                os.close(fd)
                log.warning("任务记录库 %s 等了 %.0f 秒还被另一个进程占着：这次任务记录只放在内存里，重启后看不到",
                            self.path, LOCK_WAIT_SECONDS)
                return False
            self._lock_fd = fd
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            try:
                conn = self._connect()
            except _Unusable as bad:
                self._move_aside(bad.tag, bad.why)
                conn = self._connect()
        except (OSError, sqlite3.Error, _Unusable) as e:
            log.warning("任务记录库 %s 打不开（%s: %s）：这次任务记录只放在内存里，重启后看不到",
                        self.path, type(e).__name__, e)
            self._release_lock()
            return False
        self._conn = conn
        self.ok = True
        return True

    @staticmethod
    def _take_lock(fd: int) -> bool:
        """拿 flock：拿不到每 LOCK_POLL_SECONDS 秒再试，最多等 LOCK_WAIT_SECONDS 秒。"""
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(LOCK_POLL_SECONDS)

    def _connect(self) -> sqlite3.Connection:
        """打开库、查版本和完整性、建表。库坏了或版本不认识抛 _Unusable（调用方挪开再建）。"""
        # 先看文件头：不是 SQLite 文件就别让 sqlite 碰它（sqlite 关连接时会删掉它认不出的 -wal、-shm，挪开时就少了两个）
        try:
            with open(self.path, "rb") as f:
                head = f.read(16)
        except FileNotFoundError:
            head = b""
        if head and head != b"SQLite format 3\x00":
            raise _Unusable("corrupt", "文件头不是 SQLite")
        conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000, check_same_thread=False,
                               isolation_level=None)
        try:
            try:
                conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                check = conn.execute("PRAGMA quick_check").fetchone()[0]
            except sqlite3.OperationalError:
                raise   # 被锁住、打不开（路径是目录、没权限）：不是库坏了，不挪文件，只在内存里跑
            except sqlite3.DatabaseError as e:   # 不是库文件（NOTADB）、库损坏（CORRUPT）
                raise _Unusable("corrupt", f"{type(e).__name__}: {e}") from e
            if check != "ok":
                raise _Unusable("corrupt", f"quick_check: {check}")
            if version not in (0, SCHEMA_VERSION):
                raise _Unusable("unknown", f"user_version={version}，代码只认 {SCHEMA_VERSION}")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute(_SCHEMA)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self._seq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM jobs").fetchone()[0]
            return conn
        except BaseException:
            conn.close()
            raise

    def _move_aside(self, tag: str, why: str) -> None:
        """库文件连同 -wal、-shm 改名挪开（不删）。拿着 flock 时调。"""
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = f"{self.path}.{tag}-{stamp}"
        n = 1
        while os.path.lexists(target):
            n += 1
            target = f"{self.path}.{tag}-{stamp}-{n}"
        for suffix in ("", "-wal", "-shm"):
            if os.path.lexists(self.path + suffix):
                os.replace(self.path + suffix, target + suffix)
        log.warning("任务记录库 %s 用不了（%s）：已挪到 %s，新建一个空库", self.path, why, target)

    def mark_ready(self) -> None:
        """登记过的类型都读回完了：之后可以对旧行；写线程从这时开始跑。"""
        with self._flush_lock:
            self._ready = True
        if self.ok and self._thread_wanted and self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="job-store", daemon=True)
            self._thread.start()

    def close(self) -> None:
        """写完脏记录再关。可以重复调。"""
        if not self.ok:
            return
        self._stopping = True
        self._wake.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)
        self.flush()
        with self._flush_lock:
            self.ok = False
            try:
                if self._conn is not None:
                    self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None
        self._release_lock()

    def _release_lock(self) -> None:
        if self._lock_fd is not None:
            try:
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None

    # ------------------------------------------------------------ 登记、读回

    def attach(self, name: str, table: Callable[[], dict], lock: Any) -> int:
        """接上一类任务：先把库里这一类的记录读回表里（没跑完的标成中断），之后这类的改动会落盘。
        返回读回了几条。同名再接就替换（模块重新导入）。"""
        source = _Source(name, table, lock)
        restored = []
        # 登记和读回在同一次 _flush_lock 里：写线程不会在「登记了、还没读回」时对旧行，把这一类的行当成没了删掉。
        # 锁顺序同 flush：_flush_lock → 任务锁
        with self._flush_lock:
            self._sources[name] = source
            if not self.ok:
                return 0
            rows = self._load(name)
            with lock:
                target = table()
                for job_id, rec in rows:
                    if job_id not in target:
                        target[job_id] = rec
                        restored.append(job_id)
        for job_id in restored:
            self.touch(name, job_id)
        return len(restored)

    def _load(self, name: str) -> list[tuple[str, dict]]:
        cutoff = self._now() - MAX_AGE_SECONDS
        out: list[tuple[str, dict]] = []
        with self._flush_lock:
            if not self.ok or self._conn is None:
                return out
            try:
                self._conn.execute("DELETE FROM jobs WHERE kind = ? AND updated_at < ?", (name, cutoff))
                cur = self._conn.execute(
                    "SELECT id, done, updated_at, record FROM jobs WHERE kind = ? "
                    "ORDER BY updated_at DESC LIMIT ?", (name, MAX_ROWS_PER_KIND))
                fetched = cur.fetchall()
            except sqlite3.Error as e:
                self._log_error("读回", e)
                return out
        for job_id, done, updated_at, text in fetched:
            try:
                rec = json.loads(text)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            if not done or not rec.get("done"):
                mark_interrupted(rec, updated_at)
            out.append((job_id, rec))
        return out

    # ------------------------------------------------------------ 写

    def touch(self, name: str, job_id: str) -> None:
        """记一下这条记录改过了。只拿叶子锁、不做 IO：句柄每次改完都调。"""
        if not self.ok:
            return
        with self._dirty_lock:
            self._dirty.add((name, job_id))
        self._wake.set()

    def _loop(self) -> None:
        while not self._stopping:
            self._wake.wait(timeout=SWEEP_INTERVAL)
            self._wake.clear()
            if self._stopping:
                return
            time.sleep(FLUSH_INTERVAL)   # 攒一下：这段时间里同一条记录改多少次都只写一次
            try:
                self.flush()
            except Exception as e:   # noqa: BLE001  写线程不能死
                self._log_error("写入", e)

    def flush(self, *, sweep: Optional[bool] = None) -> None:
        """把脏记录写进库。sweep=None 时到了 SWEEP_INTERVAL 才对一遍旧行；True 马上对。"""
        with self._flush_lock:
            if not self.ok or self._conn is None:
                return
            with self._dirty_lock:
                keys, self._dirty = self._dirty, set()
            writes: list[tuple] = []
            deletes: list[tuple[str, str]] = []
            for name, job_id in sorted(keys):
                source = self._sources.get(name)
                if source is None:
                    continue
                with source.lock:
                    job = source.table().get(job_id)
                    text = serialize(job) if job is not None else None
                    done = bool(job.get("done")) if job is not None else False
                    created = job.get("created_at") if job is not None else None
                key = (name, job_id)
                if text is None:
                    deletes.append(key)
                    continue
                digest = hashlib.blake2b(text.encode("utf-8"), digest_size=16).digest()
                if self._written.get(key) == digest:
                    continue
                self._seq += 1
                writes.append((name, job_id, self._seq, int(done),
                               created if isinstance(created, (int, float)) else None, self._now(), text, digest))
            now = self._now()
            if self._ready and (sweep or (sweep is None and now - self._last_sweep >= SWEEP_INTERVAL)):
                self._last_sweep = now
                deletes.extend(self._stale_rows())
            if not writes and not deletes:
                return
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    if writes:
                        self._conn.executemany(_UPSERT, [w[:7] for w in writes])
                    if deletes:
                        self._conn.executemany("DELETE FROM jobs WHERE kind = ? AND id = ?", deletes)
                    self._conn.execute("COMMIT")
                except BaseException:
                    self._conn.execute("ROLLBACK")
                    raise
            except sqlite3.Error as e:
                self._log_error("写入", e)
                with self._dirty_lock:   # 下次再试
                    self._dirty.update((w[0], w[1]) for w in writes)
                return
            for w in writes:
                self._written[(w[0], w[1])] = w[7]
            for key in deletes:
                self._written.pop(key, None)

    def _stale_rows(self) -> list[tuple[str, str]]:
        """库里有、表里已经没有的行（各模块按自己的保留规则从表里清掉了）；不再登记的类型里超过 MAX_AGE_SECONDS 的行。"""
        assert self._conn is not None
        try:
            rows = self._conn.execute("SELECT kind, id, updated_at FROM jobs").fetchall()
        except sqlite3.Error as e:
            self._log_error("对旧行", e)
            return []
        present: dict[str, set] = {}
        for name, source in self._sources.items():
            with source.lock:
                present[name] = set(source.table())
        cutoff = self._now() - MAX_AGE_SECONDS
        stale = []
        for name, job_id, updated_at in rows:
            ids = present.get(name)
            if (ids is not None and job_id not in ids) or (ids is None and updated_at < cutoff):
                stale.append((name, job_id))
        return stale

    def _log_error(self, what: str, e: BaseException) -> None:
        self._errors += 1
        if self._errors <= 5 or self._errors % 100 == 0:
            log.warning("任务记录库 %s %s失败（第 %d 次，%s: %s）：任务照旧在内存里跑",
                        self.path, what, self._errors, type(e).__name__, e)

    # ------------------------------------------------------------ 给测试和诊断用

    def rows(self, name: Optional[str] = None) -> list[tuple[str, str, int, int, str]]:
        """(kind, id, seq, done, record) 列表。"""
        with self._flush_lock:
            if self._conn is None:
                return []
            sql = "SELECT kind, id, seq, done, record FROM jobs"
            args: Iterable = ()
            if name is not None:
                sql += " WHERE kind = ?"
                args = (name,)
            return list(self._conn.execute(sql + " ORDER BY kind, id", tuple(args)))
