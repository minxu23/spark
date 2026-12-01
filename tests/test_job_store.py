"""任务记录落盘（core/job_store，C5）。

- 进程被硬杀后重启：没跑完的标成「中断」，跑完的结果还在，状态接口不再 404；
- 旧快照覆盖不了新快照（seq），重开库后 seq 接着往上数；
- 多线程同时改，最后库里的跟内存里的一致；
- 清旧行跟内存同一套保留规则；
- 库文件坏了、被锁住：服务照常跑，只在内存里。"""

import json
import logging
import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from unittest import mock

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from core import job_store, jobs  # noqa: E402


def _registry(table: dict, lock=None, name: str = "k") -> jobs.JobRegistry:
    reg = jobs.JobRegistry()
    reg.register(name, table=lambda: table, lock=lock or threading.Lock())
    return reg


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "jobs.sqlite3")


# ---------------------------------------------------------------- 进程中断后重启

_CHILD = textwrap.dedent("""
    import os, signal, sys, threading
    sys.path.insert(0, sys.argv[1])
    from core import jobs
    table = {}
    reg = jobs.JobRegistry()
    reg.register("k", table=lambda: table, lock=threading.Lock())
    store = reg.enable_persistence(sys.argv[2])
    assert store.ok
    run = reg.start("k", "run", {"done": False, "stage": "转写", "error": None, "log": [], "created_at": 1.0})
    for i in range(300):
        run.edit(lambda job, i=i: job["log"].append(f"第 {i} 行"))
    paused = reg.start("k", "paused", {"done": False, "phase": "排队", "paused": True, "ok": False})
    fin = reg.start("k", "fin", {"done": False, "stage": "queued", "error": None, "log": []})
    fin.update(done=True, stage="done", result={"rows": [1, 2], "path": "/x"})
    store.flush()
    os.kill(os.getpid(), signal.SIGKILL)   # 模拟崩溃：不走 atexit，不关库
""")


def test_进程被硬杀后重启_没跑完的标成中断_跑完的还在(db, tmp_path):
    env = dict(os.environ, SPARK_HOME=str(tmp_path / "home"))
    proc = subprocess.run([sys.executable, "-c", _CHILD, REPO, db], env=env, capture_output=True, text=True,
                          timeout=60)
    assert proc.returncode == -9, proc.stderr

    table = {}
    reg = _registry(table)
    store = reg.enable_persistence(db, thread=False)
    assert store.ok and set(table) == {"run", "paused", "fin"}

    run = table["run"]
    assert run["done"] is True and run["interrupted"] is True
    assert run["error"] == job_store.INTERRUPTED_MESSAGE and run["stage"] == "中断"
    assert run["log"][-1] == f"⚠️ {job_store.INTERRUPTED_MESSAGE}"
    assert len(run["log"]) == job_store.LOG_LINES + 1 and run["log"][-2] == "第 299 行"
    assert isinstance(run["finished_at"], float)

    paused = table["paused"]
    assert paused["done"] and paused["phase"] == "中断" and paused["paused"] is False and paused["ok"] is False

    fin = table["fin"]
    assert fin["done"] and fin["stage"] == "done" and fin["result"] == {"rows": [1, 2], "path": "/x"}
    assert "interrupted" not in fin and fin["error"] is None

    # 读回来的写回库里（done=1）：再重启不会再追加一次中断提示
    store.flush()
    assert {r[1]: r[3] for r in store.rows("k")} == {"run": 1, "paused": 1, "fin": 1}
    reg.disable_persistence()
    table2 = {}
    _registry(table2).enable_persistence(db, thread=False)
    assert table2["run"]["log"].count(f"⚠️ {job_store.INTERRUPTED_MESSAGE}") == 1


def test_重启后会议任务的状态接口返回中断_不是404(db):
    import spark
    from werkzeug.test import Client

    seed = {}
    reg = _registry(seed, name="summit")
    store = reg.enable_persistence(db, thread=False)
    reg.start("summit", "abc123", {"id": "abc123", "log": ["开始"], "stage": "processing", "current": 1,
                                   "total": 3, "done": False, "error": None, "result": None,
                                   "created_at": time.time()})
    store.flush()
    reg.disable_persistence()

    with mock.patch.dict(spark.summit_server.JOBS, {}, clear=True):
        jobs.REGISTRY.enable_persistence(db, thread=False)
        resp = Client(spark.application).get("/summit/api/status/abc123")
        assert resp.status_code == 200
        body = json.loads(resp.get_data(as_text=True))
        assert body["done"] is True and body["stage"] == "中断"
        assert body["error"] == job_store.INTERRUPTED_MESSAGE
        missing = Client(spark.application).get("/summit/api/status/nope")
        assert missing.status_code == 404


def test_表里已有同号的记录不被读回的覆盖(db):
    table = {}
    reg = _registry(table)
    store = reg.enable_persistence(db, thread=False)
    reg.start("k", "j", {"done": False, "v": "旧"})
    store.flush()
    reg.disable_persistence()

    table2 = {"j": {"done": False, "v": "内存里的"}}
    _registry(table2).enable_persistence(db, thread=False)
    assert table2["j"] == {"done": False, "v": "内存里的"}


def test_后登记的类型登记时就接上(db):
    seed = {}
    reg = _registry(seed, name="late")
    store = reg.enable_persistence(db, thread=False)
    reg.start("late", "j", {"done": True, "result": 7})
    store.flush()
    reg.disable_persistence()

    reg2 = jobs.JobRegistry()
    reg2.enable_persistence(db, thread=False)
    table = {}
    reg2.register("late", table=lambda: table, lock=threading.Lock())
    assert table == {"j": {"done": True, "result": 7}}


# ---------------------------------------------------------------- 新旧顺序

def test_旧快照覆盖不了新快照(db):
    table = {}
    reg = _registry(table)
    store = reg.enable_persistence(db, thread=False)
    h = reg.start("k", "j", {"done": False, "n": 1})
    store.flush()
    h.update(n=2)
    store.flush()
    (_, _, seq, _, record), = store.rows("k")
    assert json.loads(record)["n"] == 2
    # 一份更早的快照（seq 小）晚到：不覆盖
    store._conn.execute(job_store._UPSERT, ("k", "j", seq - 1, 0, None, time.time(), json.dumps({"n": 1})))
    (_, _, seq_after, _, record), = store.rows("k")
    assert seq_after == seq and json.loads(record)["n"] == 2


def test_重开库后seq接着往上数_新写入不会被当成旧的(db):
    table = {}
    reg = _registry(table)
    store = reg.enable_persistence(db, thread=False)
    h = reg.start("k", "j", {"done": True, "n": 1})
    for n in range(2, 6):
        h.update(n=n)
        store.flush()
    reg.disable_persistence()

    table2 = {}
    reg2 = _registry(table2)
    store2 = reg2.enable_persistence(db, thread=False)
    reg2.handle("k", "j").update(n=99)
    store2.flush()
    (_, _, _, _, record), = store2.rows("k")
    assert json.loads(record)["n"] == 99


def test_多线程同时改_最后库里的跟内存一致(db, monkeypatch):
    monkeypatch.setattr(job_store, "FLUSH_INTERVAL", 0.005)
    table = {}
    reg = _registry(table)
    store = reg.enable_persistence(db, thread=True)
    handles = [reg.start("k", f"j{i}", {"done": False, "log": [], "n": 0}) for i in range(4)]
    errors = []

    def work(h, t):
        try:
            for i in range(150):
                def apply(job, i=i):
                    job["log"].append(f"{t}-{i}")
                    job["n"] += 1
                h.edit(apply)
                h.should_stop()
        except Exception as e:   # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=work, args=(handles[t % 4], t)) for t in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    handles[0].update(done=True)
    store.flush()
    assert not errors
    stored = {r[1]: json.loads(r[4]) for r in store.rows("k")}
    for jid, job in table.items():
        assert job["n"] == 300
        assert stored[jid]["n"] == 300
        assert stored[jid]["log"] == job["log"][-job_store.LOG_LINES:]
    assert stored["j0"]["done"] is True


def test_只读的查询不记脏(db):
    table = {}
    reg = _registry(table)
    store = reg.enable_persistence(db, thread=False)
    h = reg.start("k", "j", {"done": False})
    store.flush()
    h.should_stop(), h.is_paused(), h.snapshot()
    assert store._dirty == set()
    h.cancel()
    assert store._dirty == {("k", "j")}


# ---------------------------------------------------------------- 存什么

def test_钥匙去掉_转不了的值不出错_日志截短(db):
    table = {}
    reg = _registry(table)
    store = reg.enable_persistence(db, thread=False)
    reg.start("k", "j", {"done": False, "params": {"api_key": "sk-秘密", "model": "m"}, "tags": {"b"},
                         "when": object(), "log": [str(i) for i in range(1000)]})
    store.flush()
    (_, _, _, _, record), = store.rows("k")
    assert "sk-秘密" not in record
    rec = json.loads(record)
    assert rec["params"] == {"model": "m"} and rec["tags"] == ["b"] and isinstance(rec["when"], str)
    assert rec["log"] == [str(i) for i in range(1000 - job_store.LOG_LINES, 1000)]
    assert len(table["j"]["log"]) == 1000   # 内存里的不动


def test_各种写法的钥匙键名都去掉_正常字段留着():
    rec = {"done": False, "anthropic_api_key": "s1", "llm_api_key": "s2", "x-api-key": "s3", "apiKey": "s4",
           "refresh_token": "s5", "Authorization": "s6", "cookie": "s7", "client_secret": "s8",
           "db_password": "s9", "nested": [{"openrouter_api_key": "s10", "ok": 1}],
           "output_key": "/out", "title_key": "t", "max_tokens": 5, "tokens": 9, "key": "k", "cookies_ok": True}
    text = job_store.serialize(rec)
    for i in range(1, 11):
        assert f'"s{i}"' not in text
    assert json.loads(text) == {"done": False, "nested": [{"ok": 1}], "output_key": "/out", "title_key": "t",
                                "max_tokens": 5, "tokens": 9, "key": "k", "cookies_ok": True}


def test_太大的记录从最大的字段清起_小字段和键都留着(db, monkeypatch):
    monkeypatch.setattr(job_store, "MAX_RECORD_BYTES", 1000)
    text = job_store.serialize({"done": True, "error": None, "stage": "done", "result": {"x": "y" * 5000},
                                "config": {"model": "m"}, "log": ["a"], "summary": "z" * 300})
    assert json.loads(text) == {"done": True, "error": None, "stage": "done", "result": None,
                                "config": {"model": "m"}, "log": ["a"], "summary": "z" * 300, "_truncated": True}
    text = job_store.serialize({"done": True, "log": ["x" * 600], "result": {"x": "y" * 600}})
    rec = json.loads(text)
    assert len(text.encode()) <= 1000 and rec["_truncated"] and set(rec) == {"done", "log", "result", "_truncated"}


# ---------------------------------------------------------------- 清旧行

def test_内存里清掉的_库里也删(db):
    table = {}
    reg = _registry(table)
    store = reg.enable_persistence(db, thread=False)
    reg.start("k", "old", {"done": True, "created_at": 1.0, "finished_at": 1.0})
    reg.start("k", "new", {"done": True, "created_at": time.time(), "finished_at": time.time()})
    reg.start("k", "run", {"done": False, "created_at": 1.0})
    store.flush()
    assert [r[1] for r in store.rows("k")] == ["new", "old", "run"]
    jobs.prune_finished(table, retention_seconds=3600)   # 各模块 admit 里清内存表的同一个函数
    assert set(table) == {"new", "run"}
    store.flush(sweep=True)
    assert [r[1] for r in store.rows("k")] == ["new", "run"]


def test_读回时超过保留时间的不读_直接删(db):
    table = {}
    reg = _registry(table)
    store = reg.enable_persistence(db, thread=False)
    reg.start("k", "stale", {"done": True})
    reg.start("k", "fresh", {"done": True})
    store.flush()
    store._conn.execute("UPDATE jobs SET updated_at = ? WHERE id = 'stale'",
                        (time.time() - job_store.MAX_AGE_SECONDS - 10,))
    reg.disable_persistence()

    table2 = {}
    store2 = _registry(table2).enable_persistence(db, thread=False)
    assert set(table2) == {"fresh"}
    assert [r[1] for r in store2.rows("k")] == ["fresh"]


# ---------------------------------------------------------------- 出错不拦服务

def _seed(db, kind, job_id, rec):
    table = {}
    reg = _registry(table, name=kind)
    store = reg.enable_persistence(db, thread=False)
    reg.start(kind, job_id, rec)
    store.flush()
    reg.disable_persistence()


def test_库文件坏了_连同wal和shm挪开_新建空库照常落盘(db, caplog):
    with open(db, "wb") as f:
        f.write(b"this is not a sqlite database" * 100)
    for suffix in ("-wal", "-shm"):
        with open(db + suffix, "wb") as f:
            f.write(b"junk" + suffix.encode())
    table = {}
    reg = _registry(table)
    with caplog.at_level(logging.WARNING, logger="core.job_store"):
        store = reg.enable_persistence(db, thread=False)
    assert store.ok is True
    assert any("已挪到" in r.getMessage() for r in caplog.records)
    folder = os.path.dirname(db)
    moved = sorted(n for n in os.listdir(folder) if ".corrupt-" in n)
    assert len(moved) == 3 and {n.rsplit("-", 1)[-1] for n in moved if n.endswith(("-wal", "-shm"))} == {"wal", "shm"}
    main = next(n for n in moved if not n.endswith(("-wal", "-shm")))
    with open(os.path.join(folder, main), "rb") as f:
        assert f.read().startswith(b"this is not a sqlite database")   # 原样挪开，不删
    reg.start("k", "j", {"done": True, "result": 1})
    store.flush()
    assert [r[1] for r in store.rows("k")] == ["j"]


def test_文件头对但内容坏了_也挪开新建(db):
    with open(db, "wb") as f:
        f.write(b"SQLite format 3\x00" + b"\xff" * 8000)
    table = {}
    store = _registry(table).enable_persistence(db, thread=False)
    assert store.ok is True
    assert [n for n in os.listdir(os.path.dirname(db)) if ".corrupt-" in n]


def test_能打开但quick_check报错_也挪开新建(db):
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t (x)")
    conn.executemany("INSERT INTO t VALUES (?)", [("a" * 1000,) for _ in range(200)])
    conn.commit()
    conn.close()
    with open(db, "r+b") as f:   # 改坏第 6 页里一个单元格的偏移：库能打开，quick_check 返回问题描述而不是抛错
        f.seek(4096 * 5 + 8)
        f.write(b"\x00\x05")
    assert sqlite3.connect(db).execute("PRAGMA quick_check").fetchone()[0] != "ok"
    store = _registry({}).enable_persistence(db, thread=False)
    assert store.ok is True
    assert [n for n in os.listdir(os.path.dirname(db)) if ".corrupt-" in n]


def test_库的版本比代码新_挪开新建(db):
    _seed(db, "k", "old", {"done": True})
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    table = {}
    store = _registry(table).enable_persistence(db, thread=False)
    assert store.ok and table == {}
    folder = os.path.dirname(db)
    moved = [n for n in os.listdir(folder) if ".unknown-" in n and not n.endswith(("-wal", "-shm"))]
    assert len(moved) == 1
    old = sqlite3.connect(os.path.join(folder, moved[0]))
    assert old.execute("PRAGMA user_version").fetchone()[0] == 99
    assert old.execute("SELECT id FROM jobs").fetchall() == [("old",)]
    old.close()
    assert sqlite3.connect(db).execute("PRAGMA user_version").fetchone()[0] == job_store.SCHEMA_VERSION


def test_库打不开_服务照常跑_只在内存里(db, caplog):
    os.makedirs(db)   # 路径是个目录：打不开，但不是库坏了，不挪
    table = {}
    reg = _registry(table)
    with caplog.at_level(logging.WARNING, logger="core.job_store"):
        store = reg.enable_persistence(db, thread=False)
    assert store.ok is False
    assert any("打不开" in r.getMessage() for r in caplog.records)
    assert os.path.isdir(db) and not [n for n in os.listdir(os.path.dirname(db)) if ".corrupt-" in n]
    h = reg.start("k", "j", {"done": False})
    h.update(done=True, result=1)
    assert table["j"]["result"] == 1 and reg.active_count() == 0
    store.flush()
    reg.disable_persistence()


def test_另一个进程一直占着库_等一会儿后只在内存里(db, monkeypatch, caplog):
    from core import paths
    import fcntl
    monkeypatch.setattr(job_store, "LOCK_WAIT_SECONDS", 0.3)
    folder = paths.lock_dir()
    os.makedirs(folder, exist_ok=True)
    fd = os.open(os.path.join(folder, "jobs-store.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        table = {}
        reg = _registry(table)
        t0 = time.monotonic()
        with caplog.at_level(logging.WARNING, logger="core.job_store"):
            store = reg.enable_persistence(db, thread=False)
        assert time.monotonic() - t0 >= 0.3
        assert store.ok is False
        assert any("还被另一个进程占着" in r.getMessage() for r in caplog.records)
        reg.start("k", "j", {"done": False})
        assert "j" in table
    finally:
        os.close(fd)


_HOLDER = textwrap.dedent("""
    import sys, threading, time
    sys.path.insert(0, sys.argv[1])
    from core import jobs
    table = {}
    reg = jobs.JobRegistry()
    reg.register("k", table=lambda: table, lock=threading.Lock())
    store = reg.enable_persistence(sys.argv[2], thread=False)
    assert store.ok
    reg.start("k", "j", {"done": False, "stage": "跑着", "error": None})
    store.flush()
    open(sys.argv[3], "w").close()
    time.sleep(1.5)            # 旧进程还在收尾，拿着锁
    reg.disable_persistence()  # 放锁
""")


def test_快速重启_旧进程收尾时新进程等到锁再读回(db, tmp_path):
    marker = tmp_path / "ready"
    env = dict(os.environ, SPARK_HOME=os.environ["SPARK_HOME"])
    proc = subprocess.Popen([sys.executable, "-c", _HOLDER, REPO, db, str(marker)], env=env,
                            stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 30
        while not marker.exists():
            assert proc.poll() is None, proc.stderr.read()
            assert time.monotonic() < deadline
            time.sleep(0.05)
        table = {}
        t0 = time.monotonic()
        store = _registry(table).enable_persistence(db, thread=False)
        waited = time.monotonic() - t0
    finally:
        proc.wait(timeout=30)
    assert proc.returncode == 0
    assert store.ok and waited >= 0.5
    assert table["j"]["done"] and table["j"]["stage"] == "中断"


def test_后登记的类型在读回空档里插一次对旧行_读回不丢(db):
    _seed(db, "late", "j1", {"done": True, "result": 1})
    _seed(db, "late", "j2", {"done": False, "stage": "跑着"})
    reg = jobs.JobRegistry()
    store = reg.enable_persistence(db, thread=False)   # 这时还没登记 late：mark_ready 已经做了
    real_load = store._load
    swept = []

    def load_with_flush(name):
        # 空档：登记了 late、还没读回时，另一个线程来对旧行
        t = threading.Thread(target=lambda: (store.flush(sweep=True), swept.append(True)))
        t.start()
        t.join(timeout=0.3)
        return real_load(name)

    store._load = load_with_flush
    table = {}
    reg.register("late", table=lambda: table, lock=threading.Lock())
    deadline = time.monotonic() + 5
    while not swept and time.monotonic() < deadline:
        time.sleep(0.01)
    assert swept
    assert set(table) == {"j1", "j2"}
    store.flush(sweep=True)
    assert [r[1] for r in store.rows("late")] == ["j1", "j2"]


def test_都读回完之前不对旧行(db):
    _seed(db, "b", "j", {"done": True})
    store = job_store.JobStore(db, thread=False)
    assert store.open()
    store._sources["b"] = job_store._Source("b", lambda: {}, threading.Lock())   # 登记了、表还是空的
    store.flush(sweep=True)
    assert [r[1] for r in store.rows("b")] == ["j"]
    store.mark_ready()
    store.flush(sweep=True)
    assert store.rows("b") == []
    store.close()


def test_写的时候库被锁住_记日志_放开后补写(db, monkeypatch, caplog):
    monkeypatch.setattr(job_store, "BUSY_TIMEOUT_MS", 50)
    table = {}
    reg = _registry(table)
    store = reg.enable_persistence(db, thread=False)
    h = reg.start("k", "j", {"done": False, "n": 1})
    other = sqlite3.connect(db, isolation_level=None)
    other.execute("BEGIN EXCLUSIVE")
    try:
        with caplog.at_level(logging.WARNING, logger="core.job_store"):
            store.flush()
        assert any("写入失败" in r.getMessage() for r in caplog.records)
        assert h.snapshot()["n"] == 1 and reg.active_count() == 1   # 任务照常在内存里
    finally:
        other.execute("ROLLBACK")
        other.close()
    store.flush()   # 没再改过：上次没写进去的这次补上
    (_, _, _, _, record), = store.rows("k")
    assert json.loads(record)["n"] == 1
    h.update(n=2)
    store.flush()
    (_, _, _, _, record), = store.rows("k")
    assert json.loads(record)["n"] == 2


def test_测试里不许把任务记录库建在真的spark目录下(monkeypatch):
    import pwd
    real = os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".spark")
    monkeypatch.setenv("SPARK_HOME", real)
    with pytest.raises(RuntimeError, match="真的 ~/.spark"):
        job_store.default_path()
    with pytest.raises(RuntimeError):
        job_store.JobStore()
