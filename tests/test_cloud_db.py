"""cloud/db：迁移、权限、WAL、两个进程同时读写（docs/云端第1步方案.md 第 3 节、第 10 节第 4 批）。

库都建在 tmp_path 里。不碰 ~/.spark，不联网。
"""

import os
import pathlib
import sqlite3
import stat
import subprocess
import sys
import textwrap

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import db  # noqa: E402
from cloud.db import connection, migrate  # noqa: E402


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def _tables(conn) -> set:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


# ---------------------------------------------------------------- 迁移

def test_迁移_空库建到最新(tmp_path):
    conn = db.open_db(str(tmp_path))
    try:
        latest = migrate.latest_version()
        assert latest >= 1
        assert migrate.current_version(conn) == latest
        assert {"schema_migrations", "accounts", "invites", "sessions", "login_attempts",
                "audit_log"} <= _tables(conn)
        rows = [r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
        assert rows == list(range(1, latest + 1))
    finally:
        conn.close()


def test_迁移_重复跑不出错也不重复记号(tmp_path):
    for _ in range(3):
        conn = db.open_db(str(tmp_path))
        assert migrate.migrate(conn) == migrate.latest_version()
        conn.close()
    conn = db.open_db(str(tmp_path))
    n = conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
    conn.close()
    assert n == migrate.latest_version()


def test_迁移_库比代码新就报错(tmp_path):
    conn = db.open_db(str(tmp_path))
    conn.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (999, 0)")
    with pytest.raises(migrate.MigrationError, match="比代码认得的"):
        migrate.migrate(conn)
    conn.close()


def test_迁移_中途出错整号回滚(tmp_path):
    folder = tmp_path / "m"
    folder.mkdir()
    (folder / "0001_ok.sql").write_text("CREATE TABLE a (x INTEGER) STRICT;\n", encoding="utf-8")
    (folder / "0002_bad.sql").write_text("CREATE TABLE b (x INTEGER) STRICT;\nTHIS IS NOT SQL;\n",
                                         encoding="utf-8")
    data = tmp_path / "data"
    data.mkdir()
    conn = connection.connect(connection.db_path(str(data)))
    with pytest.raises(sqlite3.OperationalError):
        migrate.migrate(conn, str(folder))
    assert migrate.current_version(conn) == 1
    assert "a" in _tables(conn) and "b" not in _tables(conn)
    assert not conn.in_transaction
    conn.close()


def test_迁移_编号要连续(tmp_path):
    (tmp_path / "0001_a.sql").write_text("SELECT 1;", encoding="utf-8")
    (tmp_path / "0003_c.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(migrate.MigrationError, match="连续"):
        migrate.available(str(tmp_path))


def test_迁移_文件名不合规就报错(tmp_path):
    (tmp_path / "1_a.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(migrate.MigrationError, match="不合规"):
        migrate.available(str(tmp_path))


def test_表是STRICT_类型不对写不进去(tmp_path):
    conn = db.open_db(str(tmp_path))
    with pytest.raises(sqlite3.Error):
        conn.execute("INSERT INTO audit_log (at, actor, action) VALUES ('不是整数', 'x', 'y')")
    conn.close()


# ---------------------------------------------------------------- 设置和权限

def test_库的设置_WAL_外键_等锁时间(tmp_path):
    conn = db.open_db(str(tmp_path))
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == connection.BUSY_TIMEOUT_MS
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1      # NORMAL
    finally:
        conn.close()


def test_权限_库文件0600_目录0700_wal和shm也是0600(tmp_path):
    old = os.umask(0o022)   # 常见的默认 umask：不收紧的话新文件是 0644
    try:
        conn = db.open_db(str(tmp_path))
    finally:
        os.umask(old)
    try:
        with db.transaction(conn):
            conn.execute("INSERT INTO audit_log (at, actor, action) VALUES (1, 't', 'x')")
        path = connection.db_path(str(tmp_path))
        assert _mode(path) == 0o600
        assert _mode(os.path.dirname(path)) == 0o700
        for side in ("-wal", "-shm"):
            assert os.path.exists(path + side), side
            assert _mode(path + side) == 0o600, side
    finally:
        conn.close()


def test_权限_已有的宽权限会被收紧(tmp_path):
    conn = db.open_db(str(tmp_path))
    conn.close()
    path = connection.db_path(str(tmp_path))
    os.chmod(path, 0o644)
    os.chmod(os.path.dirname(path), 0o755)
    conn = db.open_db(str(tmp_path))
    conn.close()
    assert _mode(path) == 0o600
    assert _mode(os.path.dirname(path)) == 0o700


def test_数据根目录不存在_不建_报错(tmp_path):
    missing = tmp_path / "没有这个目录"
    with pytest.raises(FileNotFoundError):
        db.open_db(str(missing))
    assert not missing.exists()


def test_外键生效(tmp_path):
    conn = db.open_db(str(tmp_path))
    with pytest.raises(sqlite3.IntegrityError):
        with db.transaction(conn):
            conn.execute("INSERT INTO sessions (id, token_hash, account_id, auth_epoch, created_at, last_used_at,"
                         " expires_at) VALUES ('s', 'h', '没有这个账号', 0, 1, 1, 2)")
    conn.close()


# ---------------------------------------------------------------- 两个进程同时读写

_WORKER = textwrap.dedent("""
    import os, sys, time
    sys.path.insert(0, sys.argv[1])
    data, name, go, rounds = sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5])
    deadline = time.time() + 30
    while not os.path.exists(go):
        if time.time() > deadline:
            sys.exit("等不到开始信号")
        time.sleep(0.005)
    from cloud import db
    from cloud.accounts import passwords, ratelimit, sessions, store
    passwords.CURRENT = passwords.Params(n=2 ** 10, r=8, p=1)
    conn = db.open_db(data)          # 两个进程同时跑迁移
    with db.transaction(conn):
        aid = store.insert(conn, name + "@example.com", passwords.hash_password("x" * 12))
    for i in range(rounds):
        with db.transaction(conn):
            conn.execute("INSERT INTO audit_log (at, actor, action) VALUES (?, ?, 'ping')", (i, name))
        conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()          # 读
        issued = sessions.issue(conn, aid, "d", now=1000 + i)
        assert sessions.validate(conn, issued.token, now=2000 + i) is not None   # 读 + 顺延（写）
        try:
            ratelimit.reserve(conn, ratelimit.key("login", name, "a@example.com"), now=10 ** 6 + i)
        except ratelimit.RateLimited:
            pass
    conn.close()
    print("ok", name)
""")


def test_两个进程同时读写_不报库被锁住(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    script = tmp_path / "worker.py"
    script.write_text(_WORKER, encoding="utf-8")
    go = tmp_path / "go"
    rounds = 150
    env = {k: v for k, v in os.environ.items() if not k.startswith("SPARK_")}
    procs = [subprocess.Popen([sys.executable, "-I", str(script), str(ROOT), str(data), name, str(go), str(rounds)],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
             for name in ("p1", "p2")]
    go.write_text("go", encoding="utf-8")
    results = [p.communicate(timeout=120) for p in procs]
    for p, (out, err) in zip(procs, results):
        assert "locked" not in err.lower(), err
        assert p.returncode == 0, err
        assert out.startswith("ok"), out
    conn = db.open_db(str(data))
    try:
        assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE action = 'ping'").fetchone()[0] == 2 * rounds
        assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 2 * rounds
        assert conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == migrate.latest_version()
    finally:
        conn.close()


def test_连接不能跨线程共用_直接报错(tmp_path):
    import threading
    conn = db.open_db(str(tmp_path))
    errors = []

    def other():
        try:
            with db.transaction(conn):
                pass
        except sqlite3.ProgrammingError as e:
            errors.append(e)
    th = threading.Thread(target=other)
    th.start()
    th.join()
    conn.close()
    assert len(errors) == 1


def test_事务里出错_连接不留在事务里(tmp_path):
    conn = db.open_db(str(tmp_path))
    with pytest.raises(RuntimeError):
        with db.transaction(conn):
            conn.execute("INSERT INTO audit_log (at, actor, action) VALUES (1, 't', 'x')")
            raise RuntimeError
    assert not conn.in_transaction
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0
    conn.close()


# ---------------------------------------------------------------- 迁移 0006（Spark Cloud v0.3 第 b 批）

def _folder_upto(tmp_path, n):
    """只含 0001 到 000n 的迁移文件夹：模拟只认得到 n 号的旧代码。"""
    import shutil
    folder = tmp_path / f"migrations_upto_{n}"
    folder.mkdir()
    for number, path in migrate.available():
        if number <= n:
            shutil.copy(path, folder / os.path.basename(path))
    return folder


def _db_at_0005(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    conn = connection.connect(connection.db_path(str(data)))
    assert migrate.migrate(conn, str(_folder_upto(tmp_path, 5))) == 5
    return data, conn


def test_迁移0006_从0005升上来_已有账号昵称为空_新表都是STRICT(tmp_path):
    data, conn = _db_at_0005(tmp_path)
    conn.execute("INSERT INTO accounts (id, email, password_hash, role, status, auth_epoch, created_at,"
                 " password_changed_at) VALUES ('a1', 'a@example.com', 'x', 'user', 'active', 0, 1, 1)")
    jobs_before = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'jobs'").fetchone()[0]
    assert migrate.migrate(conn) == migrate.latest_version() and migrate.latest_version() >= 6
    row = conn.execute("SELECT nickname, nickname_key, totp_secret_enc, totp_last_step FROM accounts").fetchone()
    assert tuple(row) == (None, None, None, None)
    strict = ("nickname_changes", "recommendations", "recommend_blocks", "square_items", "accounts")
    for name in strict:
        assert conn.execute("SELECT strict FROM pragma_table_list WHERE name = ?", (name,)).fetchone()[0] == 1, name
    assert conn.execute("SELECT sql FROM sqlite_master WHERE name = 'jobs'").fetchone()[0] == jobs_before   # jobs 不动
    idx = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"accounts_nickname_key", "square_items_link_live", "recommendations_path"} <= idx
    conn.close()


def test_迁移0006_部分唯一索引_昵称键可以有很多NULL_同一个键不行(tmp_path):
    conn = db.open_db(str(tmp_path))
    for i in range(3):
        conn.execute("INSERT INTO accounts (id, email, password_hash, role, status, auth_epoch, created_at,"
                     " password_changed_at) VALUES (?, ?, 'x', 'user', 'active', 0, 1, 1)", (f"u{i}", f"u{i}@example.com"))
    conn.execute("UPDATE accounts SET nickname = 'a', nickname_key = 'a' WHERE id = 'u0'")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE accounts SET nickname = 'A', nickname_key = 'a' WHERE id = 'u1'")
    conn.close()


def test_迁移0006_square_items_同一篇只能有一行active或hidden_草稿和removed不占(tmp_path):
    conn = db.open_db(str(tmp_path))
    conn.execute("INSERT INTO accounts (id, email, password_hash, role, status, auth_epoch, created_at,"
                 " password_changed_at) VALUES ('u0', 'u0@example.com', 'x', 'user', 'active', 0, 1, 1)")

    def add(i, status, link="k", path=None):
        conn.execute("INSERT INTO square_items (id, path, link_key, title, created_by, created_at, status)"
                     " VALUES (?, ?, ?, 't', 'u0', 1, ?)", (f"s{i}", path or f"Spark/广场/{i}.md", link, status))
    add(1, "draft")
    add(2, "draft")                      # 两个人各有一份草稿
    add(3, "removed")
    add(4, "active")
    add(40, "draft", link="k9", path="Spark/广场/4.md")       # 草稿的路径可以跟已公开的副本相同
    add(41, "draft", link="k9", path="Spark/广场/41.md")
    add(42, "draft", link="k9", path="Spark/广场/41.md")      # 也可以跟别的草稿相同
    with pytest.raises(sqlite3.IntegrityError):
        add(43, "hidden", link="k8", path="Spark/广场/4.md")  # 但 active、hidden 的路径要唯一
    with pytest.raises(sqlite3.IntegrityError):
        add(5, "active")
    with pytest.raises(sqlite3.IntegrityError):
        add(6, "hidden")
    with pytest.raises(sqlite3.IntegrityError):
        add(7, "bogus", link="k2")       # CHECK
    conn.execute("UPDATE square_items SET status = 'removed' WHERE id = 's4'")
    add(8, "active")                     # 撤到回收区以后，同一篇可以重新进来
    conn.close()


def test_迁移0006_重复跑只做一次(tmp_path):
    data, conn = _db_at_0005(tmp_path)
    conn.close()
    for _ in range(3):
        conn = connection.connect(connection.db_path(str(data)))
        assert migrate.migrate(conn) == migrate.latest_version()
        conn.close()
    conn = connection.connect(connection.db_path(str(data)))
    n = conn.execute("SELECT COUNT(*) FROM schema_migrations WHERE version = 6").fetchone()[0]
    cols = [r[1] for r in conn.execute("PRAGMA table_info(accounts)")]
    conn.close()
    assert n == 1 and cols.count("nickname") == 1             # 再跑一次 ALTER 会报重复列；这里证明没再跑


def test_迁移0006_两个进程同时升级_后到的跳过(tmp_path):
    data, conn = _db_at_0005(tmp_path)
    conn.close()
    script = textwrap.dedent("""
        import sys, time
        sys.path.insert(0, %r)
        from cloud.db import connection, migrate
        conn = connection.connect(connection.db_path(%r))
        while time.time() < float(sys.argv[1]):
            time.sleep(0.001)
        print(migrate.migrate(conn))
        conn.close()
    """) % (str(ROOT), str(data))
    import time
    start = str(time.time() + 1.5)
    procs = [subprocess.Popen([sys.executable, "-c", script, start], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) for _ in range(2)]
    outs = [p.communicate(timeout=60) for p in procs]
    assert [p.returncode for p in procs] == [0, 0], outs
    assert [o[0].strip() for o in outs] == [str(migrate.latest_version())] * 2
    conn = connection.connect(connection.db_path(str(data)))
    assert conn.execute("SELECT COUNT(*) FROM schema_migrations WHERE version = 6").fetchone()[0] == 1
    conn.close()


def test_迁移0006_只认得到0005的代码在0006的库上拒绝启动(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    conn = db.open_db(str(data))                                # 升到最新（0006 以上）
    assert migrate.current_version(conn) >= 6
    with pytest.raises(migrate.MigrationError, match="比代码认得的"):
        migrate.migrate(conn, str(_folder_upto(tmp_path, 5)))
    conn.close()


# ---- 迁移做不下去时的话（2026-12-12 走查 P3：以前只报 OperationalError）

def test_迁移做不下去_报迁移号和升级提示_仍是OperationalError(tmp_path):
    folder = tmp_path / "mig"
    folder.mkdir()
    (folder / "0001_ok.sql").write_text("CREATE TABLE a (x INTEGER) STRICT;\n", encoding="utf-8")
    (folder / "0002_bad.sql").write_text("THIS IS NOT SQL;\n", encoding="utf-8")
    data = tmp_path / "data"
    data.mkdir()
    conn = connection.connect(connection.db_path(str(data)))
    with pytest.raises(migrate.MigrationFailed) as info:
        migrate.migrate(conn, str(folder))
    assert isinstance(info.value, sqlite3.OperationalError) and isinstance(info.value, migrate.MigrationError)
    text = str(info.value)
    assert "迁移 0002 做不下去" in text and "要先升级迁移" in text and "local-dev.sh reset" in text
    assert str(tmp_path) not in text                                          # 不带路径
    conn.close()


def test_迁移做不下去_旧库编号对不上_表已经存在(tmp_path):
    """12-11 的本机库：当时的 0014 是别的内容，迁移改号后 0015 起要建的表已经在库里。"""
    data = tmp_path / "data"
    data.mkdir()
    conn = db.open_db(str(data))
    conn.execute("DELETE FROM schema_migrations WHERE version > 14")          # 假装库只做到 14
    conn.close()
    conn = connection.connect(connection.db_path(str(data)))
    with pytest.raises(migrate.MigrationError, match=r"迁移 0015 做不下去.*already exists"):
        migrate.migrate(conn)
    assert migrate.current_version(conn) == 14 and not conn.in_transaction
    conn.close()


@pytest.mark.parametrize("module_name", ["cloud.api.server", "cloud.console.server"])
def test_启动时迁移出错_打一句人话_不只是类名(module_name, monkeypatch, capsys):
    import importlib
    mod = importlib.import_module(module_name)
    monkeypatch.setattr(mod.passwords, "warm_up", lambda: None)

    def boom(*args, **kwargs):
        raise migrate.MigrationFailed("迁移 0015 做不下去（OperationalError：table x already exists）。要先升级迁移")

    monkeypatch.setattr(mod, "build_server", boom)
    cfg = type("Cfg", (), {"port": 1})()
    args = (cfg, cfg) if module_name.endswith("console.server") else (cfg,)
    assert mod.run(*args) == 1
    err = capsys.readouterr().err
    assert "启动失败：迁移 0015 做不下去" in err and "要先升级迁移" in err
