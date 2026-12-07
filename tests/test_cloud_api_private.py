"""云端第 2 步第 4 批：私有区接口（docs/云端第2步方案.md 3.5 节、7.2 节第 4 批）。

核对：
- 清单、读、带条件的写（428、412 带当前 sha、201/200）、删进回收区、用量。
- 写的规矩：只收 Spark/<七个顶层目录>/ 下的 .md；名字超长、撞名被拒；正文要 UTF-8。
- 请求体上限：PUT /private/file 放大到单个文件上限；别的接口（逐条核对）仍是 64 KB。
- 超过总量上限回 413 quota_exceeded，库、回收区、tmp/ 都没变。
- 访问日志里没有私有文件的路径、内容。
- users/ 不在时 503；第一次访问时建库骨架。
- 「全局读取一调就抛错」的替身开着跑通（autouse）。

用户之间的隔离在 tests/test_cloud_isolation.py。
数据根目录、数据库都在 tmp_path 里。不联网，不碰 ~/.spark 和真实笔记库。测试里的假密码、令牌不打印。
"""

from __future__ import annotations

import logging
import os
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from flask import request  # noqa: E402

from cloud import db  # noqa: E402
from cloud.accounts import passwords, service  # noqa: E402
from cloud.api import app as api_app  # noqa: E402
from cloud.private import files, vaults  # noqa: E402
from tests.test_cloud_processing import install_guards  # noqa: E402

DOMAIN = "spark.example.com"
PW = "correct horse battery"          # 假密码，只在测试里用
EMAIL_A = "a@example.com"
EMAIL_B = "b@example.com"
FILE = "/api/v1/private/file"
NOTE = "Spark/笔记/第一篇.md"
KB = 1024
MB = 1024 * KB


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 10, r=8, p=1))


@pytest.fixture(autouse=True)
def guards(monkeypatch):
    g = install_guards(monkeypatch)
    yield g
    assert g.hits == [] and g.spawned == [], (g.hits, g.spawned)


# ---------------------------------------------------------------- 客户端、数据根目录

class Client:
    def __init__(self, app):
        self.app = app
        self.c = app.test_client()

    def call(self, method, path, *, token=None, query=None, headers=None, data=None, json=None):
        h = {"Host": DOMAIN, **(headers or {})}
        if token is not None:
            h["Authorization"] = f"Bearer {token}"
        kw = {"headers": h, "environ_base": {"REMOTE_ADDR": "127.0.0.1"}, "query_string": query}
        if data is not None:
            kw["data"] = data
        if json is not None:
            kw["json"] = json
        return self.c.open(path, method=method, **kw)

    def token(self, email, pw=PW):
        r = self.call("POST", "/api/v1/auth/login", json={"email": email, "password": pw})
        assert r.status_code == 200
        return r.get_json()["token"]

    # 私有区的几个简写
    def put(self, token, path, body, *, create=True, sha=None, headers=None):
        h = dict(headers or {})
        if sha is not None:
            h["If-Match"] = f'"{sha}"'
        elif create:
            h["If-None-Match"] = "*"
        if isinstance(body, str):
            body = body.encode("utf-8")
        return self.call("PUT", FILE, token=token, query={"path": path}, headers=h, data=body)

    def get(self, token, path):
        return self.call("GET", FILE, token=token, query={"path": path})

    def delete(self, token, path, sha):
        return self.call("DELETE", FILE, token=token, query={"path": path}, headers={"If-Match": sha})

    def tree(self, token):
        r = self.call("GET", "/api/v1/private/tree", token=token)
        assert r.status_code == 200, r.get_data(as_text=True)[:200]
        return r.get_json()


def make_data_root(tmp_path, accounts) -> pathlib.Path:
    """建数据根目录、库、users/（0700，admin init 建的那一级）和账号。accounts：[(邮箱, 角色)]。"""
    data = tmp_path / "data"
    data.mkdir()
    (data / vaults.USERS_DIR).mkdir(mode=0o700)
    conn = db.open_db(str(data))
    try:
        for email, role in accounts:
            service.create_account(conn, email, PW, role=role)
    finally:
        conn.close()
    return data


def account_id(data, email) -> str:
    conn = db.open_db(str(data))
    try:
        return conn.execute("SELECT id FROM accounts WHERE email = ?", (email,)).fetchone()["id"]
    finally:
        conn.close()


def snapshot(base: pathlib.Path) -> dict:
    """base 下全部东西：{相对路径: (种类, 内容的 sha 或链接目标, 权限)}。不跟随符号链接。"""
    out = {}
    if not base.exists():
        return out
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        for name in dirnames + filenames:
            p = pathlib.Path(dirpath) / name
            st = p.lstat()
            rel = str(p.relative_to(base))
            if p.is_symlink():
                out[rel] = ("link", os.readlink(p), st.st_mode & 0o777)
            elif p.is_dir():
                out[rel] = ("dir", None, st.st_mode & 0o777)
            else:
                out[rel] = ("file", files.blob_sha_bytes(p.read_bytes()), st.st_mode & 0o777)
    return out


def _err(resp):
    return resp.get_json()["error"]["code"]


@pytest.fixture
def world(tmp_path):
    data = make_data_root(tmp_path, [(EMAIL_A, "user"), (EMAIL_B, "user")])
    app = api_app.create_app(str(data), DOMAIN)
    c = Client(app)
    return {"data": data, "app": app, "c": c, "ta": c.token(EMAIL_A), "tb": c.token(EMAIL_B),
            "a": account_id(data, EMAIL_A), "b": account_id(data, EMAIL_B)}


def _user_dir(world, who="a") -> pathlib.Path:
    return world["data"] / vaults.USERS_DIR / world[who]


# ---------------------------------------------------------------- 建库、清单、读、写、删、用量

def test_不登录_全部401(world):
    c = world["c"]
    for m, p in (("GET", "/api/v1/private/tree"), ("GET", FILE), ("PUT", FILE), ("DELETE", FILE),
                 ("GET", "/api/v1/private/usage")):
        for tok in (None, "x" * 43):
            r = c.call(m, p, token=tok, query={"path": NOTE})
            assert r.status_code == 401 and _err(r) == "unauthorized"
    assert not _user_dir(world).exists()


def test_第一次访问建库骨架_空清单(world):
    c, ta = world["c"], world["ta"]
    assert not _user_dir(world).exists()
    assert c.tree(ta) == {"version": 1, "files": []}
    vault = _user_dir(world) / vaults.VAULT_DIR / "Spark"
    for name in vaults.PRIVATE_TOP_DIRS:
        assert (vault / name).is_dir()
    assert not _user_dir(world, "b").exists()          # 只建了本人的


def test_写_读_清单_覆盖_删(world):
    c, ta, data = world["c"], world["ta"], world["data"]
    body = "# 第一篇\n内容\n"
    r = c.put(ta, NOTE, body)
    assert r.status_code == 201
    out = r.get_json()
    sha = files.blob_sha_bytes(body.encode("utf-8"))
    assert out["sha"] == sha and out["created"] is True and out["path"] == NOTE
    assert r.headers["ETag"] == f'"{sha}"'

    r = c.get(ta, NOTE)
    assert r.status_code == 200 and r.get_data(as_text=True) == body
    assert r.headers["ETag"] == f'"{sha}"'
    assert r.headers["Content-Type"].startswith("text/markdown")

    t = c.tree(ta)
    assert [(f["path"], f["sha"], f["size"]) for f in t["files"]] == [(NOTE, sha, len(body.encode()))]

    body2 = "# 第一篇\n改过了\n"
    r = c.put(ta, NOTE, body2, sha=sha)
    assert r.status_code == 200 and r.get_json()["created"] is False
    sha2 = r.get_json()["sha"]
    assert c.get(ta, NOTE).get_data(as_text=True) == body2

    r = c.delete(ta, NOTE, sha2)
    assert r.status_code == 200 and r.get_json() == {"path": NOTE, "sha": sha2, "trashed": True}
    assert c.get(ta, NOTE).status_code == 404
    assert c.tree(ta)["files"] == []
    trashed = [p for p in (_user_dir(world) / vaults.TRASH_DIR).rglob("第一篇.md")]
    assert len(trashed) == 1 and trashed[0].read_text(encoding="utf-8") == body2
    assert data.exists()


def test_条件_428_412带当前sha(world):
    c, ta = world["c"], world["ta"]
    r = c.put(ta, NOTE, "x", create=False)
    assert r.status_code == 428 and _err(r) == "precondition_required"
    assert c.put(ta, NOTE, "v1").status_code == 201
    sha = files.blob_sha_bytes(b"v1")
    r = c.put(ta, NOTE, "v2")                                   # 已在还带 If-None-Match
    assert r.status_code == 412 and r.get_json()["error"]["current_sha"] == sha
    assert r.headers["ETag"] == f'"{sha}"'
    r = c.put(ta, NOTE, "v2", sha="0" * 40)
    assert r.status_code == 412 and r.get_json()["error"]["current_sha"] == sha
    r = c.put(ta, "Spark/笔记/不在.md", "v", sha="0" * 40)
    assert r.status_code == 412 and r.get_json()["error"]["current_sha"] is None
    # 重发：第一次其实成功了，再发一次得到 412，current_sha 就是自己这份
    r = c.put(ta, "Spark/笔记/重发.md", "同样")
    assert r.status_code == 201
    r = c.put(ta, "Spark/笔记/重发.md", "同样")
    assert r.status_code == 412 and r.get_json()["error"]["current_sha"] == files.blob_sha_bytes("同样".encode())
    # 删除要带 If-Match
    r = c.call("DELETE", FILE, token=ta, query={"path": NOTE})
    assert r.status_code == 428
    r = c.delete(ta, NOTE, "f" * 40)
    assert r.status_code == 412 and r.get_json()["error"]["current_sha"] == sha
    assert c.get(ta, NOTE).get_data() == b"v1"


@pytest.mark.parametrize("headers", [
    {"If-Match": "W/\"" + "a" * 40 + "\""}, {"If-Match": "*"}, {"If-Match": "a" * 40 + ", " + "b" * 40},
    {"If-Match": "A" * 40}, {"If-None-Match": "\"" + "a" * 40 + "\""},
    {"If-Match": "a" * 40, "If-None-Match": "*"},
])
def test_条件写法不对_400(world, headers):
    c, ta = world["c"], world["ta"]
    r = c.call("PUT", FILE, token=ta, query={"path": NOTE}, headers=headers, data=b"x")
    assert r.status_code == 400 and _err(r) == "bad_precondition"
    assert c.get(ta, NOTE).status_code == 404


@pytest.mark.parametrize("path, code", [
    ("笔记/a.md", "bad_path"), ("Spark/a.md", "bad_path"), ("Spark/别的/a.md", "bad_path"),
    ("Spark/笔记/a.txt", "not_markdown"), ("Spark/笔记/.md", "bad_path"),
    ("Spark/笔记/" + "长" * 67 + ".md", "name_too_long"),
    ("../a.md", "bad_path"), ("/Spark/笔记/a.md", "bad_path"), ("Spark/笔记/.hidden.md", "bad_path"),
    ("Spark\\笔记\\a.md", "bad_path"), ("Spark/笔记/a\x00.md", "bad_path"),
])
def test_写的路径规矩(world, path, code):
    c, ta = world["c"], world["ta"]
    c.tree(ta)
    before = snapshot(_user_dir(world))
    r = c.put(ta, path, "x")
    assert r.status_code == 400 and _err(r) == code
    assert snapshot(_user_dir(world)) == before


def test_撞名_只差大小写或NFC_NFD_409(world):
    import unicodedata
    c, ta = world["c"], world["ta"]
    assert c.put(ta, "Spark/笔记/Note.md", "x").status_code == 201
    r = c.put(ta, "Spark/笔记/note.md", "y")
    assert r.status_code == 409 and _err(r) == "name_conflict"
    nfc = unicodedata.normalize("NFC", "Spark/笔记/café.md")
    nfd = unicodedata.normalize("NFD", nfc)
    assert c.put(ta, nfc, "x").status_code == 201
    r = c.put(ta, nfd, "y")
    assert r.status_code == 409 and _err(r) == "name_conflict"


def test_正文不是UTF8_400(world):
    r = world["c"].put(world["ta"], NOTE, b"\xff\xfe")
    assert r.status_code == 400 and _err(r) == "not_utf8"


@pytest.mark.parametrize("query", [{}, {"path": ""}, [("path", NOTE), ("path", NOTE)]])
def test_path参数没给或给两个_400(world, query):
    c, ta = world["c"], world["ta"]
    for m in ("GET", "PUT", "DELETE"):
        r = c.call(m, FILE, token=ta, query=query, headers={"If-None-Match": "*"} if m == "PUT" else None,
                   data=b"x" if m == "PUT" else None)
        assert r.status_code == 400 and _err(r) == "bad_path", (m, query)


def test_读_不在_点开头_tmp_目录_都404(world):
    c, ta = world["c"], world["ta"]
    c.tree(ta)
    vault = _user_dir(world) / vaults.VAULT_DIR
    (vault / "Spark/笔记/x.tmp").write_text("t")
    for p in ("Spark/笔记/不在.md", "Spark/笔记", "Spark/笔记/x.tmp"):
        r = c.get(ta, p)
        assert r.status_code == 404 and _err(r) == "not_found", p
    assert c.get(ta, "Spark/.layout").status_code == 400


def test_用量_按占盘算(world):
    c, ta = world["c"], world["ta"]
    r = c.call("GET", "/api/v1/private/usage", token=ta)
    assert r.status_code == 200
    u = r.get_json()
    assert u["quota_bytes"] == 2048 * MB and u["file_max_bytes"] == 8 * MB and u["max_entries"] == 50_000
    assert set(u) == {"used_bytes", "vault_bytes", "trash_bytes", "quota_bytes", "file_max_bytes", "entries",
                      "max_entries"}
    base, entries = u["used_bytes"], u["entries"]
    c.put(ta, NOTE, "12345")                                # 5 字节也占一个 BLOCK
    u = c.call("GET", "/api/v1/private/usage", token=ta).get_json()
    assert u["used_bytes"] == base + files.BLOCK and u["entries"] == entries + 1
    c.put(ta, "Spark/笔记/子/孙/x.md", "")                   # 空文件、两层新目录
    u = c.call("GET", "/api/v1/private/usage", token=ta).get_json()
    assert u["used_bytes"] == base + 4 * files.BLOCK and u["entries"] == entries + 4


def test_disk_bytes():
    assert [files.disk_bytes(n) for n in (0, 1, 4096, 4097, 8192)] == [4096, 4096, 4096, 8192, 8192]


def test_users目录不在_503_不顺手建(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    conn = db.open_db(str(data))
    service.create_account(conn, EMAIL_A, PW)
    conn.close()
    c = Client(api_app.create_app(str(data), DOMAIN))
    ta = c.token(EMAIL_A)
    for m, p in (("GET", "/api/v1/private/tree"), ("GET", FILE), ("GET", "/api/v1/private/usage")):
        r = c.call(m, p, token=ta, query={"path": NOTE})
        assert r.status_code == 503 and _err(r) == "private_unavailable"
    r = c.put(ta, NOTE, "x")
    assert r.status_code == 503 and _err(r) == "private_unavailable"
    assert not (data / vaults.USERS_DIR).exists()


# ---------------------------------------------------------------- 总量上限、条目数、层数

def _baseline(tmp_path):
    """建好数据根目录和 A 的库骨架，返回 (data, 骨架的用量)。"""
    data = make_data_root(tmp_path, [(EMAIL_A, "user")])
    c = Client(api_app.create_app(str(data), DOMAIN))
    u = c.call("GET", "/api/v1/private/usage", token=c.token(EMAIL_A)).get_json()
    return data, u


def _app_with(data, **kw):
    c = Client(api_app.create_app(str(data), DOMAIN, private_limits=files.Limits(**kw)))
    return c, c.token(EMAIL_A)


def _du(base: pathlib.Path) -> int:
    """实际分配的字节数（st_blocks × 512），文件和目录都算。"""
    total = 0
    for dirpath, dirnames, filenames in os.walk(base):
        for name in dirnames + filenames:
            total += (pathlib.Path(dirpath) / name).lstat().st_blocks * 512
    return total


def test_超过总量上限_413_库没变(tmp_path):
    data, u0 = _baseline(tmp_path)
    B = files.BLOCK
    c, ta = _app_with(data, quota_bytes=u0["used_bytes"] + B + 100)
    assert c.put(ta, "Spark/笔记/a.md", "a" * 400).status_code == 201
    user = data / vaults.USERS_DIR / account_id(data, EMAIL_A)
    before = snapshot(user)
    r = c.put(ta, "Spark/笔记/b.md", "b" * 700)
    assert r.status_code == 413 and _err(r) == "quota_exceeded"
    assert snapshot(user) == before
    assert list((user / vaults.TMP_DIR).iterdir()) == []
    # 覆盖时按差额算：占盘没变就还在上限内，多占一个 BLOCK 就超
    r = c.put(ta, "Spark/笔记/a.md", "a" * 900, sha=files.blob_sha_bytes(b"a" * 400))
    assert r.status_code == 200
    r = c.put(ta, "Spark/笔记/a.md", "a" * 5000, sha=files.blob_sha_bytes(b"a" * 900))
    assert r.status_code == 413 and _err(r) == "quota_exceeded"
    assert c.get(ta, "Spark/笔记/a.md").get_data() == b"a" * 900


def test_删掉的也算用量_写了删删了写不能绕过上限(tmp_path):
    data, u0 = _baseline(tmp_path)
    c, ta = _app_with(data, quota_bytes=u0["used_bytes"] + 5 * files.BLOCK)
    r = c.put(ta, "Spark/笔记/a.md", "a" * 600)
    assert c.delete(ta, "Spark/笔记/a.md", r.get_json()["sha"]).status_code == 200
    # 回收区里：文件、.origin、格子目录、日期目录，共 4 个 BLOCK
    u = c.call("GET", "/api/v1/private/usage", token=ta).get_json()
    assert u["used_bytes"] == u0["used_bytes"] + 4 * files.BLOCK
    assert c.put(ta, "Spark/笔记/b.md", "b" * 600).status_code == 201
    r = c.put(ta, "Spark/笔记/c.md", "c" * 600)
    assert r.status_code == 413 and _err(r) == "quota_exceeded"


def test_审查手法一_深路径空正文_400_什么都没建(world):
    c, ta = world["c"], world["ta"]
    c.tree(ta)
    before = snapshot(_user_dir(world))
    r = c.put(ta, "Spark/笔记/" + "a/" * 500 + "x.md", b"")
    assert r.status_code == 400 and _err(r) == "too_deep"
    r = c.put(ta, "Spark/笔记/" + "a/" * 12 + "x.md", b"")        # Spark/ 往下 13 层
    assert r.status_code == 400 and _err(r) == "too_deep"
    assert snapshot(_user_dir(world)) == before
    r = c.put(ta, "Spark/笔记/" + "a/" * 11 + "x.md", b"")        # 正好 12 层：可以
    assert r.status_code == 201
    r = c.call("DELETE", FILE, token=ta, query={"path": "Spark/笔记/" + "a/" * 12 + "x.md"},
               headers={"If-Match": "0" * 40})
    assert r.status_code == 400 and _err(r) == "too_deep"


def test_审查手法二_大量1字节文件_用量按占盘涨_不小于实际占用(world):
    c, ta = world["c"], world["ta"]
    u0 = c.call("GET", "/api/v1/private/usage", token=ta).get_json()
    for i in range(200):
        assert c.put(ta, f"Spark/笔记/批/{i:03d}.md", "x").status_code == 201
    u = c.call("GET", "/api/v1/private/usage", token=ta).get_json()
    assert u["used_bytes"] == u0["used_bytes"] + 201 * files.BLOCK      # 200 个文件加一个新目录
    assert u["entries"] == u0["entries"] + 201
    assert u["used_bytes"] >= _du(_user_dir(world) / vaults.VAULT_DIR)
    # 换一个进程（新应用、没有缓存）现算，结果一样
    fresh = Client(api_app.create_app(str(world["data"]), DOMAIN))
    got = fresh.call("GET", "/api/v1/private/usage", token=fresh.token(EMAIL_A)).get_json()
    assert got["used_bytes"] == u["used_bytes"] and got["entries"] == u["entries"]


def test_条目数上限_413_库没变(tmp_path):
    data, u0 = _baseline(tmp_path)
    c, ta = _app_with(data, max_entries=u0["entries"] + 3)
    assert c.put(ta, "Spark/笔记/x/y.md", "1").status_code == 201        # 多 2 个
    user = data / vaults.USERS_DIR / account_id(data, EMAIL_A)
    before = snapshot(user)
    r = c.put(ta, "Spark/笔记/z/w.md", "2")                              # 再多 2 个就超
    assert r.status_code == 413 and _err(r) == "too_many_entries"
    assert snapshot(user) == before
    assert c.put(ta, "Spark/笔记/x/v.md", "3").status_code == 201        # 只多 1 个：正好到上限
    r = c.put(ta, "Spark/笔记/x/u.md", "4")
    assert r.status_code == 413 and _err(r) == "too_many_entries"
    r = c.put(ta, "Spark/笔记/x/y.md", "覆盖不加条目", sha=files.blob_sha_bytes(b"1"))
    assert r.status_code == 200


def test_写的并发闸门_满了503_别的接口不受影响(tmp_path):
    from cloud.api import guard
    data = make_data_root(tmp_path, [(EMAIL_A, "user")])
    gate = guard.AuthGate(1)
    c = Client(api_app.create_app(str(data), DOMAIN, private_write_gate=gate))
    ta = c.token(EMAIL_A)
    assert gate.try_enter()                     # 占住唯一的位置
    r = c.put(ta, NOTE, "x")
    assert r.status_code == 503 and _err(r) == "busy" and r.headers["Retry-After"] == "2"
    assert c.tree(ta)["files"] == []
    assert c.get(ta, NOTE).status_code == 404
    gate.leave()
    assert c.put(ta, NOTE, "x").status_code == 201
    assert c.put(ta, NOTE, "y").status_code == 412            # 出错也放回位置
    assert c.put(ta, NOTE, "z", sha=files.blob_sha_bytes(b"x")).status_code == 200
    assert gate.try_enter()
    gate.leave()


def test_写的并发闸门_默认4个():
    from cloud.api import guard
    app = api_app.create_app("/nonexistent", DOMAIN)
    assert guard.MAX_PRIVATE_WRITES_IN_FLIGHT == 4
    assert app.extensions["spark_private_write_gate"].limit == 4


def test_读请求体的闸门_默认8个():
    from cloud.api import guard
    app = api_app.create_app("/nonexistent", DOMAIN)
    assert guard.MAX_PRIVATE_BODY_READS_IN_FLIGHT == 8
    assert app.extensions["spark_private_read_gate"].limit == 8


def test_读请求体的闸门_满了503_写闸门不动(tmp_path):
    """第 2 步第 9 批：慢慢传的客户端只占读的位置。读的位置满了回 503，写盘的位置一个都没被占。"""
    from cloud.api import guard
    data = make_data_root(tmp_path, [(EMAIL_A, "user")])
    read_gate, write_gate = guard.AuthGate(1), guard.AuthGate(1)
    c = Client(api_app.create_app(str(data), DOMAIN, private_write_gate=write_gate, private_read_gate=read_gate))
    ta = c.token(EMAIL_A)
    assert read_gate.try_enter()                # 占住唯一的读位置（当作有人在慢慢传）
    r = c.put(ta, NOTE, "x")
    assert r.status_code == 503 and _err(r) == "busy" and r.headers["Retry-After"] == "2"
    assert c.tree(ta)["files"] == []
    assert write_gate.try_enter()               # 写的位置还空着
    write_gate.leave()
    read_gate.leave()
    assert c.put(ta, NOTE, "x").status_code == 201
    # 两道闸门都放回了位置（出错也放回：413 过大、412 条件不对）
    r = c.put(ta, "Spark/笔记/大.md", b"a" * (8 * MB + 1))
    assert r.status_code == 413
    assert c.put(ta, NOTE, "y").status_code == 412
    assert read_gate.try_enter() and write_gate.try_enter()
    read_gate.leave()
    write_gate.leave()


class _RecordingGate:
    def __init__(self, name, events, check=None):
        self.name, self.events, self.check, self.limit = name, events, check, 1

    def try_enter(self):
        if self.check:
            self.check()
        self.events.append(f"{self.name}+")
        return True

    def leave(self):
        self.events.append(f"{self.name}-")


def test_读完请求体才进写闸门(tmp_path):
    data = make_data_root(tmp_path, [(EMAIL_A, "user")])
    events = []

    def body_already_read():
        # 进写闸门的时候，请求体已经读完了：流里读不出东西
        assert request.stream.read(1) == b""
        events.append("body-done")

    read_gate = _RecordingGate("read", events)
    write_gate = _RecordingGate("write", events, check=body_already_read)
    c = Client(api_app.create_app(str(data), DOMAIN, private_write_gate=write_gate, private_read_gate=read_gate))
    ta = c.token(EMAIL_A)
    assert c.put(ta, NOTE, "正文" * 1000).status_code == 201
    assert events == ["read+", "read-", "body-done", "write+", "write-"]
    assert c.get(ta, NOTE).get_data(as_text=True) == "正文" * 1000


# ---------------------------------------------------------------- 请求体上限

def test_PUT私有文件_收得下8MB_多一个字节413(world):
    c, ta = world["c"], world["ta"]
    big = b"a" * (100 * KB)
    r = c.put(ta, "Spark/笔记/大.md", big)
    assert r.status_code == 201
    full = b"b" * (8 * MB)
    r = c.put(ta, "Spark/笔记/满.md", full)
    assert r.status_code == 201 and r.get_json()["size"] == 8 * MB
    r = c.put(ta, "Spark/笔记/超.md", full + b"c")
    assert r.status_code == 413
    assert c.get(ta, "Spark/笔记/超.md").status_code == 404


def test_PUT私有文件_没登录_仍按64KB挡(world):
    r = world["c"].put(None, NOTE, b"a" * (100 * KB))
    assert r.status_code in (401, 413)
    assert not _user_dir(world).exists()


def test_别的接口请求体上限仍是64KB_逐条核对(world):
    """对接口应用的每一条路由、每个方法：走一遍 before_request 以后，本次请求的上限是 64 KB；
    只有 PUT /private/file 是单个文件的上限，广场剪藏的两条（登录后）各有自己的上限。"""
    app, ta = world["app"], world["ta"]
    seen_put = False
    for rule in app.url_map.iter_rules():
        url = rule.rule.replace("<sub_id>", "p1")
        for m in sorted(rule.methods - {"HEAD", "OPTIONS"}):
            for tok in (ta, None):
                headers = {"Host": DOMAIN}
                if tok:
                    headers["Authorization"] = f"Bearer {tok}"
                with app.test_request_context(url, method=m, headers=headers,
                                              environ_base={"REMOTE_ADDR": "127.0.0.1"}):
                    app.preprocess_request()
                    limit = request.max_content_length
                if rule.endpoint == api_app.PRIVATE_PUT_ENDPOINT and tok:
                    assert limit == 8 * MB
                    seen_put = True
                elif rule.endpoint in api_app.SQUARE_CLIP_BODY_MAX and tok:   # v0.3 第 c 批：剪藏正文 13 MB、图片 20 MB
                    assert limit == {"square_clips.create": 13 * MB, "square_clips.put_image": 20 * MB}[rule.endpoint]
                else:
                    assert limit == api_app.MAX_BODY_BYTES == 64 * KB, (m, url, tok is not None)
    assert seen_put


def test_别的接口真发大请求体_413(world):
    c, ta = world["c"], world["ta"]
    pad = "x" * (65 * KB)
    r = c.call("POST", "/api/v1/auth/login", json={"email": EMAIL_A, "password": PW, "pad": pad})
    assert r.status_code == 413 and _err(r) == "payload_too_large"
    r = c.call("POST", "/api/v1/auth/password", token=ta,
               json={"old_password": PW, "new_password": PW + "x", "pad": pad})
    assert r.status_code == 413
    assert c.tree(ta)["version"] == 1                       # 令牌没被换掉


# ---------------------------------------------------------------- 日志

def test_访问日志里没有私有文件的路径和内容(world, caplog):
    c, ta = world["c"], world["ta"]
    name = "秘密文件名-9f3a2c"
    path = f"Spark/笔记/{name}.md"
    body = "正文暗号-7b1e44"
    with caplog.at_level(logging.DEBUG):
        r = c.put(ta, path, body)
        sha = r.get_json()["sha"]
        c.get(ta, path)
        c.tree(ta)
        c.put(ta, path, body + "改", sha="0" * 40)            # 412
        c.put(ta, f"Spark/笔记/{name}.txt", body)              # 400
        c.get(ta, f"Spark/笔记/{name}-不在.md")                 # 404
        c.delete(ta, path, sha)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "/api/v1/private/file" in text                   # 访问日志确实记了
    assert name not in text and body not in text and "Spark/笔记" not in text
    assert "%E7%A7%98" not in text.upper()                   # 百分号编码的「秘」也没有


# ---------------------------------------------------------------- 缓存按账号

def test_缓存一个账号一份(world):
    c, ta, tb, app = world["c"], world["ta"], world["tb"], world["app"]
    c.put(ta, NOTE, "A 的")
    c.put(tb, NOTE, "B 的")
    c.tree(ta)
    c.tree(tb)
    reg = app.extensions["spark_private_caches"]
    ca, cb = reg.get(world["a"]), reg.get(world["b"])
    assert ca is not cb
    assert ca.sha[NOTE][1] == files.blob_sha_bytes("A 的".encode())
    assert cb.sha[NOTE][1] == files.blob_sha_bytes("B 的".encode())


def test_server按配置把上限交给接口应用(tmp_path, monkeypatch):
    from cloud.api import server
    from cloud.config import CloudConfig
    data = make_data_root(tmp_path, [])
    (data / "cloud.json").write_text('{"private_quota_mb": 3, "private_file_mb": 1, "private_max_entries": 77}',
                                     encoding="utf-8")
    got = {}

    def fake_make_server(host, port, app, **kw):
        got["limits"] = app.extensions["spark_private_limits"]
        raise OSError("不真的绑端口")

    monkeypatch.setattr(server, "make_server", fake_make_server)
    cfg = CloudConfig(data_root=str(data), domain=DOMAIN, port=0)
    with pytest.raises(OSError):
        server.build_server(cfg)
    assert got["limits"] == files.Limits(quota_bytes=3 * MB, file_max_bytes=1 * MB, max_entries=77)


def test_server_配置写错_打印原文_返回1(tmp_path, capsys):
    from cloud.api import server
    from cloud.config import CloudConfig
    data = make_data_root(tmp_path, [])
    (data / "cloud.json").write_text('{"private_max_entries": 0}', encoding="utf-8")
    cfg = CloudConfig(data_root=str(data), domain=DOMAIN, port=0)
    assert server.run(cfg) == 1
    err = capsys.readouterr().err
    assert "private_max_entries" in err and "收到 0" in err


# ---------------------------------------------------------------- 下载的 Content-Type（review 修复 3）

@pytest.mark.parametrize("name", ["x.html", "x.svg", "x.js"])
def test_私有_下载_非md一律octet_stream加attachment(world, name):
    c, ta = world["c"], world["ta"]
    c.tree(ta)                                           # 先建库骨架
    path = f"Spark/{vaults.PRIVATE_TOP_DIRS[0]}/{name}"
    (_user_dir(world) / vaults.VAULT_DIR / path).write_bytes(b"<script>1</script>")
    r = c.get(ta, path)
    assert r.status_code == 200
    assert r.headers["Content-Type"] == "application/octet-stream"
    assert r.headers["Content-Disposition"] == "attachment"


def test_私有_下载_pdf发application_pdf加attachment(world):
    c, ta = world["c"], world["ta"]
    c.tree(ta)
    path = f"Spark/{vaults.PRIVATE_TOP_DIRS[0]}/x.pdf"
    (_user_dir(world) / vaults.VAULT_DIR / path).write_bytes(b"%PDF-1.4 x")
    r = c.get(ta, path)
    assert r.status_code == 200
    assert r.headers["Content-Type"] == "application/pdf"
    assert r.headers["Content-Disposition"] == "attachment"
    assert r.headers["X-Content-Type-Options"] == "nosniff"


def test_私有_下载_md不带attachment(world):
    c, ta = world["c"], world["ta"]
    assert c.put(ta, NOTE, "# x\n").status_code == 201
    r = c.get(ta, NOTE)
    assert r.headers["Content-Type"].startswith("text/markdown") and "Content-Disposition" not in r.headers
