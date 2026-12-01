"""/api/v1/ 幂等记录落盘（core/api_v1/idempotency.py，阶段 E2）。

- 已完成的结果存进 SQLite：换一个存储对象（相当于服务重启）照样重放同样的状态码、响应头、内容；
- 「执行中」不落盘：重启后同一个键当成新的；
- 两个入口（scope）互不相干；保留期、条数上限；
- 库坏了、版本不认识：挪开（不删）再新建；打不开、写不进：退回内存，不拦请求。
都在临时目录里，不碰 ~/.spark。
"""

import os
import sqlite3

import pytest
from werkzeug.test import Client

from core.api_v1 import app as api_app
from core.api_v1 import idempotency
from core.api_v1.idempotency import IdempotencyStore

V = {api_app.CLIENT_VERSION_HEADER: str(api_app.MIN_CLIENT_VERSION)}


def _store(path, **kw):
    return IdempotencyStore(path=str(path), **kw)


def test_重启后重放同一个结果(tmp_path):
    p = tmp_path / "idem.sqlite3"
    a = _store(p)
    assert a.begin("k", "fp")[0] == "new"
    a.finish("k", "fp", 409, [("Content-Type", "application/json")], b'{"x": 1}')
    a.close()
    b = _store(p)
    state, e = b.begin("k", "fp")
    assert state == "done" and (e.status, e.headers, e.body) == (409, [("Content-Type", "application/json")], b'{"x": 1}')
    assert b.begin("k", "other")[0] == "mismatch"


def test_执行中不落盘_重启后当成新的(tmp_path):
    p = tmp_path / "idem.sqlite3"
    a = _store(p)
    assert a.begin("k", "fp")[0] == "new"
    assert a.begin("k", "fp")[0] == "pending"
    b = _store(p)
    assert b.begin("k", "fp")[0] == "new"
    a.abandon("k", "fp")
    assert a.begin("k", "fp")[0] == "new"


def test_两个入口互不相干(tmp_path):
    p = tmp_path / "idem.sqlite3"
    local, dev = _store(p, scope="local"), _store(p, scope="device")
    local.begin("k", "fp")
    local.finish("k", "fp", 200, [], b"local")
    assert dev.begin("k", "fp")[0] == "new"
    assert _store(p, scope="local").begin("k", "fp")[1].body == b"local"


def test_保留期按墙上时钟_跨重启也过期(tmp_path):
    p = tmp_path / "idem.sqlite3"
    now = [1_000_000.0]
    a = _store(p, ttl=60, clock=lambda: now[0])
    a.begin("k", "fp")
    a.finish("k", "fp", 200, [], b"x")
    now[0] += 59
    assert _store(p, ttl=60, clock=lambda: now[0]).begin("k", "fp")[0] == "done"
    now[0] += 2
    assert _store(p, ttl=60, clock=lambda: now[0]).begin("k", "fp")[0] == "new"


def test_条数上限_先删最早到期的(tmp_path):
    p = tmp_path / "idem.sqlite3"
    now = [1000.0]
    a = _store(p, max_entries=3, clock=lambda: now[0])
    for k in "abcde":
        now[0] += 1
        assert a.begin(k, "fp")[0] == "new"
        a.finish(k, "fp", 200, [], k.encode())
    rows = sqlite3.connect(p).execute("SELECT key FROM idem ORDER BY key").fetchall()
    assert [r[0] for r in rows] == ["c", "d", "e"]
    b = _store(p, max_entries=3, clock=lambda: now[0])
    assert b.begin("a", "fp")[0] == "new" and b.begin("e", "fp")[0] == "done"


@pytest.mark.parametrize("junk,tag", [(b"not a database at all, just text" * 10, "corrupt"),
                                      (b"SQLite format 3\x00" + b"\x01" * 200, "corrupt")])
def test_库坏了_挪开不删_新建(tmp_path, junk, tag):
    p = tmp_path / "idem.sqlite3"
    p.write_bytes(junk)
    a = _store(p)
    assert a.begin("k", "fp")[0] == "new"
    a.finish("k", "fp", 200, [], b"ok")
    moved = [n for n in os.listdir(tmp_path) if n.startswith(f"idem.sqlite3.{tag}-")]
    assert len(moved) == 1 and (tmp_path / moved[0]).read_bytes() == junk
    assert _store(p).begin("k", "fp")[1].body == b"ok"


def test_版本不认识_挪开(tmp_path):
    p = tmp_path / "idem.sqlite3"
    c = sqlite3.connect(p)
    c.execute("PRAGMA user_version = 99")
    c.execute("CREATE TABLE x (a)")
    c.commit()
    c.close()
    a = _store(p)
    assert a.begin("k", "fp")[0] == "new"
    a.finish("k", "fp", 200, [], b"ok")
    assert any(n.startswith("idem.sqlite3.unknown-") for n in os.listdir(tmp_path))


def test_打不开_退回内存_照常工作(tmp_path):
    p = tmp_path / "is-a-dir"
    p.mkdir()
    a = _store(p)
    assert a.begin("k", "fp")[0] == "new"
    a.finish("k", "fp", 200, [], b"mem")
    assert a.begin("k", "fp")[1].body == b"mem"
    assert p.is_dir() and os.listdir(p) == []


def test_写不进库_这一条留在内存里(tmp_path, monkeypatch):
    p = tmp_path / "idem.sqlite3"
    a = _store(p)
    a.begin("warm", "fp")
    a.finish("warm", "fp", 200, [], b"")
    monkeypatch.setattr(a, "_store_db", lambda *args: False)
    a.begin("k", "fp")
    a.finish("k", "fp", 201, [], b"mem")
    assert a.begin("k", "fp")[1].body == b"mem"
    assert _store(p).begin("k", "fp")[0] == "new"   # 没落盘：重启后丢


def test_不写请求时不建库文件(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_HOME", str(tmp_path / "home"))
    c = Client(api_app.create_app(api_app.LOCAL))
    assert c.get("/health").status_code == 200
    assert not os.path.exists(idempotency.default_path())


def test_create_app默认落盘_重启后重放(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_HOME", str(tmp_path / "home"))
    calls = []

    def build():
        app = api_app.create_app(api_app.LOCAL)

        def w():
            calls.append(1)
            return {"n": len(calls)}
        app.add_url_rule("/w", "w", w, methods=["POST"])
        return Client(app)

    h = V | {"Idempotency-Key": "k-app"}
    assert build().post("/w", headers=h).get_json() == {"n": 1}
    assert os.path.isfile(idempotency.default_path())
    r = build().post("/w", headers=h)
    assert r.get_json() == {"n": 1} and r.headers.get("Idempotency-Replayed") == "true"
    assert r.headers.get("Content-Type") == "application/json"
    assert calls == [1]


def test_默认保留期30天_条数上限10000(tmp_path):
    p = tmp_path / "idem.sqlite3"
    now = [1_000_000.0]
    a = _store(p, clock=lambda: now[0])
    assert a.ttl == 30 * 86400 and a.max_entries == 10000
    a.begin("k", "fp")
    a.finish("k", "fp", 200, [], b"x")
    now[0] += 29 * 86400
    assert _store(p, clock=lambda: now[0]).begin("k", "fp")[0] == "done"
    now[0] += 2 * 86400
    assert _store(p, clock=lambda: now[0]).begin("k", "fp")[0] == "new"
