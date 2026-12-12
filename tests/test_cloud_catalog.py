"""云端第 2 步第 1 批：迁移 0003、公共目录对账、关注、会话分种类、改角色（docs/云端第2步方案.md 2.3 节、7.2 节）。

库和数据根目录都建在 tmp_path 里。不碰 ~/.spark，不联网。
"""

import io
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import threading

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import db  # noqa: E402
from cloud.__main__ import main  # noqa: E402
from cloud.accounts import follows, invites, passwords, service, sessions, store  # noqa: E402
from cloud.accounts.common import secret_hash  # noqa: E402
from cloud.db import connection, migrate  # noqa: E402
from cloud.public import catalog, library  # noqa: E402

PW = "correct horse battery"         # 假密码，只在测试里用
T0 = 1_800_000_000


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 10, r=8, p=1))


@pytest.fixture
def data_root(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    return str(d)


@pytest.fixture
def conn(data_root):
    c = db.open_db(data_root)
    yield c
    c.close()


def _account(conn, email="u@example.com", role="user"):
    return service.create_account(conn, email, PW, role=role)


def _write_subs(data_root, items):
    path = library.subscriptions_path(data_root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False)
    return path


def _sub(sid, name=None, kind="podcast"):
    return {"id": sid, "name": name or f"节目{sid}", "kind": kind, "url": f"https://example.com/{sid}",
            "folder": f"/abs/{sid}", "output_dir": "/abs"}


def _tables(conn) -> set:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


# ---------------------------------------------------------------- 迁移 0003

def test_迁移_空库建到0003(conn):
    assert migrate.current_version(conn) == migrate.latest_version() >= 3
    assert {"public_catalog", "follows", "admin_requests", "worker_state"} <= _tables(conn)
    cols = {r["name"]: r for r in conn.execute("PRAGMA table_info(sessions)")}
    assert cols["kind"]["notnull"] == 1 and cols["kind"]["dflt_value"] == "'api'"
    strict = {r["name"]: r["strict"] for r in conn.execute("SELECT name, strict FROM pragma_table_list")}
    for t in ("public_catalog", "follows", "admin_requests", "worker_state", "sessions"):
        assert strict[t] == 1, t


def _db_at_0002(data_root, tmp_path):
    """用只有 0001、0002 的迁移目录建库，模拟第 1 步留下的库。"""
    folder = tmp_path / "m0002"
    folder.mkdir()
    for name in ("0001_accounts.sql", "0002_jobs.sql"):
        shutil.copy(os.path.join(migrate.MIGRATIONS_DIR, name), folder / name)
    c = connection.connect(connection.db_path(data_root))
    assert migrate.migrate(c, str(folder)) == 2
    return c


def test_迁移_从0002带数据升到0003_一行不少_旧会话仍有效(data_root, tmp_path):
    c = _db_at_0002(data_root, tmp_path)
    try:
        assert "kind" not in {r["name"] for r in c.execute("PRAGMA table_info(sessions)")}
        # 新代码发令牌要写 kind 列，0002 的库里没有，所以会话照第 1 步代码的写法直接插
        with connection.transaction(c):   # 0002 的库没有昵称列：不经 service（它会读新列），直接用 store.insert 建
            acc = {"id": store.insert(c, "old@example.com", passwords.hash_password(PW), now=T0)}
        inv = invites.create(c, "new@example.com", now=T0)
        invites.create(c, "other@example.com", now=T0)
        tokens = {"tok-old-1": "s1", "tok-old-2": "s2"}
        for tok, sid in tokens.items():
            c.execute("INSERT INTO sessions (id, token_hash, account_id, auth_epoch, device_name, created_at,"
                      " last_used_at, expires_at) VALUES (?, ?, ?, 0, 'phone', ?, ?, ?)",
                      (sid, secret_hash(tok), acc["id"], T0, T0, T0 + sessions.TTL_SECONDS))
        c.execute("INSERT INTO sessions (id, token_hash, account_id, auth_epoch, created_at, last_used_at,"
                  " expires_at, revoked_at) VALUES ('s3', ?, ?, 0, ?, ?, ?, ?)",
                  (secret_hash("tok-revoked"), acc["id"], T0, T0, T0 + sessions.TTL_SECONDS, T0))
        c.execute("INSERT INTO login_attempts (key_hash, at) VALUES ('k', ?)", (T0,))
        c.execute("INSERT INTO jobs (id, sub_id, sub_name, kind, trigger, status, started_at, found)"
                  " VALUES ('j1', 's1', '节目', 'podcast', 'schedule', 'ok', ?, 3)", (T0,))
        before = {t: c.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall()
                  for t in ("accounts", "invites", "sessions", "login_attempts", "audit_log", "jobs")}
        before = {t: [tuple(r) for r in rows] for t, rows in before.items()}
    finally:
        c.close()

    c = db.open_db(data_root)                      # 升到最新
    try:
        assert migrate.current_version(c) == migrate.latest_version() >= 3
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []
        for t, rows in before.items():
            after = [tuple(r) for r in c.execute(f"SELECT * FROM {t} ORDER BY rowid")]
            if t == "sessions":
                assert [r[:-1] for r in after] == rows    # 原有各列逐字节不变，只在末尾多一列
                assert [r[-1] for r in after] == ["api"] * len(rows)
            elif t == "jobs":                             # 迁移 0004 在末尾加了 cost_micros、asr_cost_micros
                assert [r[:-2] for r in after] == rows
                assert [r[-2:] for r in after] == [(0, 0)] * len(rows)
            elif t == "accounts":                         # 迁移 0006 在末尾加了 nickname、nickname_key、totp_secret_enc、totp_last_step；0018 加了 count_highlights（默认 1）；0020 加了 closing_at、closing_by、purging_at、closed_at
                assert [r[:-9] for r in after] == rows
                assert [r[-9:] for r in after] == [(None, None, None, None, 1, None, None, None, None)] * len(rows)
            else:
                assert after == rows, t
        for tok in tokens:
            s = sessions.validate(c, tok, now=T0 + 10)
            assert s is not None and s.kind == "api" and s.account_id == acc["id"]
            assert sessions.validate(c, tok, now=T0 + 10, kind="console") is None
        assert sessions.validate(c, "tok-revoked", now=T0 + 10) is None
        # 升级以后邀请码照常能用来注册（新代码发的令牌是 api）
        _, issued = service.register(c, inv.code, "new@example.com", PW, now=T0 + 20)
        assert sessions.validate(c, issued.token, now=T0 + 20).kind == "api"
        for t in ("public_catalog", "follows", "admin_requests", "worker_state"):
            assert c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0
    finally:
        c.close()


def test_迁移_0003的约束生效(conn):
    aid = _account(conn)["id"]
    bad = [
        ("INSERT INTO public_catalog (sub_id, status, added_at) VALUES ('s', 'gone', 1)"),
        ("INSERT INTO public_catalog (sub_id, status, added_at, is_default) VALUES ('s', 'active', 1, 2)"),
        ("INSERT INTO follows (account_id, sub_id, source, followed_at) VALUES ('nobody', 's', 'user', 1)"),
        (f"INSERT INTO follows (account_id, sub_id, source, followed_at) VALUES ('{aid}', 's', 'admin', 1)"),
        (f"INSERT INTO admin_requests (id, action, payload, status, requested_by, requested_at)"
         f" VALUES ('r', 'rm_rf', '{{}}', 'pending', '{aid}', 1)"),
        ("INSERT INTO admin_requests (id, action, payload, status, requested_by, requested_at)"
         " VALUES ('r', 'sub_add', '{}', 'pending', 'nobody', 1)"),
        ("UPDATE sessions SET kind = 'root'"),
    ]
    sessions.issue(conn, aid)
    for sql in bad:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql)
    with pytest.raises(sqlite3.IntegrityError):            # STRICT：类型不对写不进去
        conn.execute("INSERT INTO worker_state (key, value, at) VALUES ('k', 'v', 'not-a-number')")


# ---------------------------------------------------------------- 公共目录对账

def test_对账_补行_拿掉_改名_恢复(conn, data_root):
    path = _write_subs(data_root, [_sub("a"), _sub("b", kind="track")])
    r = catalog.reconcile(conn, data_root, now=T0)
    assert sorted(r.added) == ["a", "b"] and not (r.removed or r.updated or r.restored)
    rows = {x["sub_id"]: x for x in catalog.list_all(conn)}
    assert rows["b"] == {"sub_id": "b", "is_default": False, "description": "", "status": "active",
                         "name": "节目b", "kind": "track", "added_at": T0, "removed_at": None}

    catalog.set_default(conn, "a", True, now=T0)
    catalog.set_description(conn, "a", "简介", now=T0)
    _write_subs(data_root, [_sub("a", name="新名字"), _sub("c")])          # b 少了，c 多了，a 改名
    r = catalog.reconcile(conn, data_root, now=T0 + 1)
    assert (r.added, r.removed, r.updated, r.restored) == (["c"], ["b"], ["a"], [])
    a, b = catalog.get(conn, "a"), catalog.get(conn, "b")
    assert a["name"] == "新名字" and a["is_default"] and a["description"] == "简介" and a["added_at"] == T0
    assert b["status"] == "removed" and b["removed_at"] == T0 + 1 and b["name"] == "节目b"
    assert [x["sub_id"] for x in catalog.list_all(conn, "active")] == ["a", "c"]

    _write_subs(data_root, [_sub("a", name="新名字"), _sub("b", kind="track"), _sub("c")])
    r = catalog.reconcile(conn, data_root, now=T0 + 2)
    assert r.restored == ["b"] and not (r.added or r.removed or r.updated)
    assert catalog.get(conn, "b")["status"] == "active" and catalog.get(conn, "b")["removed_at"] is None
    assert os.path.exists(path)


def test_对账_重复跑结果不变_不写subscriptions_json(conn, data_root):
    path = _write_subs(data_root, [_sub("a"), _sub("b")])
    raw = pathlib.Path(path).read_bytes()
    mtime = os.stat(path).st_mtime_ns
    catalog.reconcile(conn, data_root, now=T0)
    snap = catalog.list_all(conn)
    for i in range(3):
        r = catalog.reconcile(conn, data_root, now=T0 + 100 + i)
        assert not r.changed
        assert catalog.list_all(conn) == snap
    assert pathlib.Path(path).read_bytes() == raw and os.stat(path).st_mtime_ns == mtime
    assert sorted(os.listdir(os.path.dirname(path))) == ["subscriptions.json"]   # 没有临时文件、锁


def test_对账_没有文件_表空时当作没有订阅_表里有订阅时报错不动(conn, data_root):
    assert not catalog.reconcile(conn, data_root, now=T0).changed
    assert not os.path.exists(library.subscriptions_path(data_root))      # 不建文件
    _write_subs(data_root, [_sub("a")])
    catalog.reconcile(conn, data_root, now=T0)
    snap = catalog.list_all(conn)
    os.remove(library.subscriptions_path(data_root))
    with pytest.raises(catalog.CatalogSourceError):
        catalog.reconcile(conn, data_root, now=T0 + 1)
    assert catalog.list_all(conn) == snap and not conn.in_transaction
    _write_subs(data_root, [])                                           # 拿掉全部订阅是写空列表
    assert catalog.reconcile(conn, data_root, now=T0 + 2).removed == ["a"]
    os.remove(library.subscriptions_path(data_root))
    assert not catalog.reconcile(conn, data_root, now=T0 + 3).changed     # 表里没有 active 了


def test_对账_在写锁里读文件(conn, data_root, monkeypatch):
    # 两个进程同时对账时，读到旧文件的那个不能后提交：读文件必须在写事务里
    _write_subs(data_root, [_sub("a")])
    real = catalog.read_items
    seen = []

    def spy(root):
        seen.append(conn.in_transaction)
        return real(root)
    monkeypatch.setattr(catalog, "read_items", spy)
    catalog.reconcile(conn, data_root, now=T0)
    assert seen == [True]


def test_对账_后拿到锁的读到新文件(conn, data_root, tmp_path):
    _write_subs(data_root, [_sub("a")])
    catalog.reconcile(conn, data_root, now=T0)
    holder = db.open_db(data_root)
    try:
        holder.execute("BEGIN IMMEDIATE")              # 另一个进程正拿着写锁
        out = {}
        t = threading.Thread(target=lambda: out.update(
            r=_reconcile_in_new_conn(data_root, T0 + 1)))
        t.start()
        t.join(0.3)
        assert t.is_alive()                            # 在等锁，还没读文件
        _write_subs(data_root, [_sub("a"), _sub("b")])  # 等锁期间文件变了
        holder.execute("ROLLBACK")
        t.join(10)
        assert out["r"].added == ["b"] and not out["r"].removed
    finally:
        holder.close()


def _reconcile_in_new_conn(data_root, now):
    c = db.open_db(data_root)
    try:
        return catalog.reconcile(c, data_root, now=now)
    finally:
        c.close()


def test_对账_嵌套过深的json也算读不出来(conn, data_root):
    _write_subs(data_root, [_sub("a")])
    catalog.reconcile(conn, data_root, now=T0)
    pathlib.Path(library.subscriptions_path(data_root)).write_text("[" * 200_000 + "]" * 200_000,
                                                                     encoding="utf-8")
    with pytest.raises(catalog.CatalogSourceError):
        catalog.reconcile(conn, data_root, now=T0 + 1)
    assert catalog.get(conn, "a")["status"] == "active"


@pytest.mark.parametrize("content", ["{坏的 json", '{"a": 1}', "null"])
def test_对账_文件坏了_表一行不动(conn, data_root, content):
    _write_subs(data_root, [_sub("a")])
    catalog.reconcile(conn, data_root, now=T0)
    snap = catalog.list_all(conn)
    pathlib.Path(library.subscriptions_path(data_root)).write_text(content, encoding="utf-8")
    with pytest.raises(catalog.CatalogSourceError) as e:
        catalog.reconcile(conn, data_root, now=T0 + 1)
    assert data_root not in str(e.value)
    assert catalog.list_all(conn) == snap
    assert not conn.in_transaction


def test_对账_怪条目跳过_重复id取第一条(conn, data_root):
    _write_subs(data_root, ["字符串", 3, {"name": "没有 id"}, {"id": ""}, {"id": 5},
                            {"id": "a", "name": "第一", "kind": "podcast"},
                            {"id": "a", "name": "第二", "kind": "track"},
                            {"id": "b", "name": None, "kind": ["x"]}])
    catalog.reconcile(conn, data_root, now=T0)
    rows = {x["sub_id"]: x for x in catalog.list_all(conn)}
    assert set(rows) == {"a", "b"}
    assert rows["a"]["name"] == "第一" and rows["a"]["kind"] == "podcast"
    assert rows["b"]["name"] == "" and rows["b"]["kind"] == ""


def test_默认关注_只认active_取消不管状态_写审计(conn, data_root):
    _write_subs(data_root, [_sub("a"), _sub("b")])
    catalog.reconcile(conn, data_root, now=T0)
    assert catalog.set_default(conn, "a", True, actor="admin-x", now=T0)
    assert not catalog.set_default(conn, "nope", True)
    _write_subs(data_root, [_sub("a")])
    catalog.reconcile(conn, data_root, now=T0 + 1)
    assert not catalog.set_default(conn, "b", True)               # 已拿掉，不能设成默认
    assert catalog.set_default(conn, "a", False, now=T0 + 2)
    with pytest.raises(ValueError):
        catalog.set_default(conn, "a", 1)
    acts = conn.execute("SELECT actor, action, target, detail FROM audit_log WHERE action LIKE 'catalog.%'"
                        " ORDER BY id").fetchall()
    assert [tuple(r) for r in acts] == [("admin-x", "catalog.set_default", "a", "is_default=1"),
                                        ("admin-cli", "catalog.set_default", "a", "is_default=0")]


def test_简介_长度和字符(conn, data_root):
    _write_subs(data_root, [_sub("a")])
    catalog.reconcile(conn, data_root, now=T0)
    assert catalog.set_description(conn, "a", "  第一行\n第二行\x00\x1b  ")
    assert catalog.get(conn, "a")["description"] == "第一行\n第二行"
    with pytest.raises(ValueError):
        catalog.set_description(conn, "a", "字" * (catalog.MAX_DESCRIPTION + 1))
    assert not catalog.set_description(conn, "nope", "x")


# ---------------------------------------------------------------- 关注

@pytest.fixture
def subs(conn, data_root):
    _write_subs(data_root, [_sub("a"), _sub("b"), _sub("c")])
    catalog.reconcile(conn, data_root, now=T0)
    return data_root


def test_关注_取消_再关注_都幂等(conn, subs):
    aid = _account(conn)["id"]
    assert follows.follow(conn, aid, "a", now=T0)
    assert not follows.follow(conn, aid, "a", now=T0 + 1)
    assert follows.following(conn, aid) == ["a"]
    assert follows.unfollow(conn, aid, "a", now=T0 + 2)
    assert not follows.unfollow(conn, aid, "a", now=T0 + 3)
    assert not follows.unfollow(conn, aid, "never", now=T0 + 3)       # 没关注过也不报错
    assert follows.following(conn, aid) == []
    assert follows.rows(conn, aid) == [{"sub_id": "a", "source": "user", "followed_at": T0,
                                        "unfollowed_at": T0 + 2}]
    assert follows.follow(conn, aid, "a", now=T0 + 4)
    assert follows.rows(conn, aid) == [{"sub_id": "a", "source": "user", "followed_at": T0 + 4,
                                        "unfollowed_at": None}]


@pytest.mark.parametrize("sid", ["nope", "", None])
def test_关注_不在目录里的不能关注(conn, subs, sid):
    aid = _account(conn)["id"]
    with pytest.raises(follows.NotFollowable):
        follows.follow(conn, aid, sid, now=T0)
    assert follows.rows(conn, aid) == []


def test_关注_拿掉的不能新关注_已关注的行留着(conn, subs):
    aid = _account(conn)["id"]
    follows.follow(conn, aid, "b", now=T0)
    _write_subs(subs, [_sub("a"), _sub("c")])
    catalog.reconcile(conn, subs, now=T0 + 1)
    other = _account(conn, "v@example.com")["id"]
    with pytest.raises(follows.NotFollowable):
        follows.follow(conn, other, "b", now=T0 + 2)
    assert follows.following(conn, aid) == ["b"]
    assert not follows.follow(conn, aid, "b", now=T0 + 2)                # 正关注着：不动，不报错
    assert follows.unfollow(conn, aid, "b", now=T0 + 3)                  # 拿掉以后照样能取消
    with pytest.raises(follows.NotFollowable):
        follows.follow(conn, aid, "b", now=T0 + 4)                      # 取消以后不能再关注回来


def test_关注_两个账号互不影响(conn, subs):
    a = _account(conn)["id"]
    b = _account(conn, "v@example.com")["id"]
    follows.follow(conn, a, "a", now=T0)
    follows.follow(conn, b, "b", now=T0)
    follows.unfollow(conn, b, "a", now=T0)
    assert follows.following(conn, a) == ["a"]
    assert follows.following(conn, b) == ["b"]


def test_套默认_只套默认且active的_取消过的不重新套上(conn, subs):
    catalog.set_default(conn, "a", True)
    catalog.set_default(conn, "b", True)
    catalog.set_default(conn, "c", True)
    _write_subs(subs, [_sub("a"), _sub("b")])                             # c 被拿掉（仍标着默认）
    catalog.reconcile(conn, subs, now=T0 + 1)
    aid = _account(conn)["id"]
    follows.follow(conn, aid, "b", now=T0)
    follows.unfollow(conn, aid, "b", now=T0 + 1)
    assert follows.apply_defaults(conn, aid, now=T0 + 2) == ["a"]
    assert follows.apply_defaults(conn, aid, now=T0 + 3) == []
    assert follows.rows(conn, aid) == [
        {"sub_id": "b", "source": "user", "followed_at": T0, "unfollowed_at": T0 + 1},
        {"sub_id": "a", "source": "default", "followed_at": T0 + 2, "unfollowed_at": None}]
    follows.unfollow(conn, aid, "a", now=T0 + 4)
    assert follows.apply_defaults(conn, aid, now=T0 + 5) == []
    assert follows.following(conn, aid) == []


def test_套默认_在调用方的事务里(conn, subs):
    catalog.set_default(conn, "a", True)
    aid = _account(conn)["id"]
    with pytest.raises(RuntimeError):
        follows.apply_defaults(conn, aid, in_transaction=True)
    with pytest.raises(RuntimeError, match="回滚"):
        with connection.transaction(conn):
            assert follows.apply_defaults(conn, aid, now=T0, in_transaction=True) == ["a"]
            raise RuntimeError("回滚")
    assert follows.rows(conn, aid) == []


def test_套默认_没有默认订阅时什么都不做(conn, subs):
    aid = _account(conn)["id"]
    assert follows.apply_defaults(conn, aid, now=T0) == []


# ---------------------------------------------------------------- 会话分种类

def test_会话_两种互相不能代用(conn):
    aid = _account(conn)["id"]
    api = sessions.issue(conn, aid, now=T0)
    con = sessions.issue(conn, aid, now=T0, kind="console")
    assert sessions.validate(conn, api.token, now=T0).kind == "api"
    assert sessions.validate(conn, api.token, now=T0, kind="api") is not None
    assert sessions.validate(conn, api.token, now=T0, kind="console") is None
    assert sessions.validate(conn, con.token, now=T0) is None
    assert sessions.validate(conn, con.token, now=T0, kind="api") is None
    s = sessions.validate(conn, con.token, now=T0, kind="console")
    assert s is not None and s.kind == "console" and s.account_id == aid
    kinds = sorted(r[0] for r in conn.execute("SELECT kind FROM sessions"))
    assert kinds == ["api", "console"]


@pytest.mark.parametrize("bad", ["", "API", "admin", None])
def test_会话_种类不对就报错(conn, bad):
    aid = _account(conn)["id"]
    with pytest.raises(ValueError):
        sessions.issue(conn, aid, kind=bad)
    issued = sessions.issue(conn, aid)
    with pytest.raises(ValueError):
        sessions.validate(conn, issued.token, kind=bad)
    assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1


def test_会话_console_30分钟不用失效(conn):
    aid = _account(conn)["id"]
    con = sessions.issue(conn, aid, now=T0, kind="console")
    assert con.expires_at == T0 + sessions.CONSOLE_IDLE_SECONDS
    assert sessions.validate(conn, con.token, now=T0 + sessions.CONSOLE_IDLE_SECONDS, kind="console") is None
    con = sessions.issue(conn, aid, now=T0, kind="console")
    t = T0
    for _ in range(5):                                   # 一直在用：每次顺延
        t += sessions.CONSOLE_IDLE_SECONDS - 1
        s = sessions.validate(conn, con.token, now=t, kind="console")
        assert s is not None and s.expires_at == t + sessions.CONSOLE_IDLE_SECONDS


def test_会话_console_最长12小时(conn):
    aid = _account(conn)["id"]
    con = sessions.issue(conn, aid, now=T0, kind="console")
    limit = T0 + sessions.CONSOLE_MAX_SECONDS
    t = T0
    while t + 600 < limit:
        t += 600
        s = sessions.validate(conn, con.token, now=t, kind="console")
        assert s is not None and s.expires_at <= limit
    assert sessions.validate(conn, con.token, now=limit - 1, kind="console").expires_at == limit
    assert sessions.validate(conn, con.token, now=limit, kind="console") is None


def test_会话_console_短时间内再用不写库(conn):
    aid = _account(conn)["id"]
    con = sessions.issue(conn, aid, now=T0, kind="console")
    s = sessions.validate(conn, con.token, now=T0 + sessions.CONSOLE_TOUCH_EVERY - 1, kind="console")
    assert s.expires_at == T0 + sessions.CONSOLE_IDLE_SECONDS
    row = conn.execute("SELECT last_used_at, expires_at FROM sessions").fetchone()
    assert tuple(row) == (T0, T0 + sessions.CONSOLE_IDLE_SECONDS)


def test_会话_console_顺延时发现刚被作废_不放行(conn, monkeypatch):
    aid = _account(conn)["id"]
    con = sessions.issue(conn, aid, now=T0, kind="console")
    real = sessions.transaction

    def revoke_first(c):
        c.execute("UPDATE sessions SET revoked_at = 1")
        return real(c)
    monkeypatch.setattr(sessions, "transaction", revoke_first)
    assert sessions.validate(conn, con.token, now=T0 + sessions.CONSOLE_TOUCH_EVERY, kind="console") is None


def test_会话_api的规则不变(conn):
    aid = _account(conn)["id"]
    api = sessions.issue(conn, aid, now=T0)
    assert api.expires_at == T0 + sessions.TTL_SECONDS
    s = sessions.validate(conn, api.token, now=T0 + sessions.TOUCH_EVERY)
    assert s.expires_at == T0 + sessions.TOUCH_EVERY + sessions.TTL_SECONDS


# ---------------------------------------------------------------- 改角色

def test_改角色_全部会话失效_写审计(conn):
    acc = _account(conn)
    api = sessions.issue(conn, acc["id"], now=T0)
    con = sessions.issue(conn, acc["id"], now=T0, kind="console")
    got = store.set_role(conn, "U@example.com", "admin", now=T0 + 1)
    assert got["role"] == "admin"
    assert sessions.validate(conn, api.token, now=T0 + 2) is None
    assert sessions.validate(conn, con.token, now=T0 + 2, kind="console") is None
    assert conn.execute("SELECT COUNT(*) FROM sessions WHERE revoked_at IS NULL").fetchone()[0] == 0
    row = conn.execute("SELECT actor, target, detail FROM audit_log WHERE action = 'account.set_role'").fetchone()
    assert tuple(row) == ("admin-cli", acc["id"], "from=user to=admin sessions_revoked=2")
    fresh = sessions.issue(conn, acc["id"], now=T0 + 3)
    assert sessions.validate(conn, fresh.token, now=T0 + 3).role == "admin"


def test_改角色_角色没变也作废会话(conn):
    acc = _account(conn)
    api = sessions.issue(conn, acc["id"], now=T0)
    store.set_role(conn, acc["email"], "user", now=T0 + 1)
    assert sessions.validate(conn, api.token, now=T0 + 2) is None


def _epoch(conn, account_id):
    return conn.execute("SELECT auth_epoch FROM accounts WHERE id = ?", (account_id,)).fetchone()[0]


def test_改角色_auth_epoch加一_角色没变也加一(conn):
    acc = _account(conn)
    e0 = _epoch(conn, acc["id"])
    store.set_role(conn, acc["email"], "admin", now=T0 + 1)
    e1 = _epoch(conn, acc["id"])
    assert e1 == e0 + 1
    store.set_role(conn, acc["email"], "admin", now=T0 + 2)
    assert _epoch(conn, acc["id"]) == e1 + 1


def test_改角色_参数不对(conn):
    _account(conn)
    with pytest.raises(ValueError):
        store.set_role(conn, "u@example.com", "root")
    with pytest.raises(store.AccountNotFound):
        store.set_role(conn, "nobody@example.com", "admin")


# ---------------------------------------------------------------- 命令

def _admin(data_root, *argv, monkeypatch=None, stdin=None):
    if stdin is not None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    return main(["admin", *argv, "--data-root", data_root], env={})


def test_命令_set_role(data_root, capsys, monkeypatch):
    assert _admin(data_root, "account", "add", "u@example.com", "--password-stdin",
                  monkeypatch=monkeypatch, stdin=PW + "\n") == 0
    c = db.open_db(data_root)
    try:
        aid = store.get(c, "u@example.com")["id"]
        issued = sessions.issue(c, aid)
    finally:
        c.close()
    capsys.readouterr()
    assert _admin(data_root, "account", "set-role", "u@example.com", "admin") == 0
    out, err = capsys.readouterr()
    assert "user → admin" in out and not err
    c = db.open_db(data_root)
    try:
        assert store.get(c, "u@example.com")["role"] == "admin"
        assert sessions.validate(c, issued.token) is None
    finally:
        c.close()
    assert _admin(data_root, "account", "set-role", "nobody@example.com", "admin") == 1
    assert "没有这个账号" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        _admin(data_root, "account", "set-role", "u@example.com", "root")


def test_命令_follow_apply_defaults(data_root, capsys, monkeypatch):
    _admin(data_root, "account", "add", "u@example.com", "--password-stdin", monkeypatch=monkeypatch,
           stdin=PW + "\n")
    _write_subs(data_root, [_sub("a"), _sub("b")])
    c = db.open_db(data_root)
    try:
        catalog.reconcile(c, data_root, now=T0)
        catalog.set_default(c, "a", True)
        aid = store.get(c, "u@example.com")["id"]
    finally:
        c.close()
    capsys.readouterr()
    assert _admin(data_root, "follow", "apply-defaults", "u@example.com") == 0
    assert "新套上 1 个" in capsys.readouterr().out
    assert _admin(data_root, "follow", "apply-defaults", "u@example.com") == 0
    assert "新套上 0 个" in capsys.readouterr().out
    c = db.open_db(data_root)
    try:
        assert follows.following(c, aid) == ["a"]
    finally:
        c.close()
    assert _admin(data_root, "follow", "apply-defaults", "nobody@example.com") == 1
    assert "没有这个账号" in capsys.readouterr().err
