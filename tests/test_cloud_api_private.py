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

import io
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

    def call(self, method, path, *, token=None, query=None, headers=None, data=None, json=None,
             stream=None, length=None):
        """data：整段请求体（带 Content-Length，空的也带 0）。stream、length：自己给请求流和 Content-Length
        （length 是 None 时不带 Content-Length）。"""
        h = {"Host": DOMAIN, **(headers or {})}
        if token is not None:
            h["Authorization"] = f"Bearer {token}"
        kw = {"headers": h, "environ_base": {"REMOTE_ADDR": "127.0.0.1"}, "query_string": query}
        if data is not None:
            kw["input_stream"], kw["content_length"] = io.BytesIO(data), len(data)
        if stream is not None:          # 测试客户端会按流的长度改写 Content-Length，所以直接改 environ
            from werkzeug.test import EnvironBuilder
            env = EnvironBuilder(path, method=method, **kw).get_environ()
            env["wsgi.input"] = stream
            if length is None:
                env.pop("CONTENT_LENGTH", None)
                env.pop("HTTP_CONTENT_LENGTH", None)
            else:
                env["CONTENT_LENGTH"] = str(length)
            from werkzeug.test import run_wsgi_app
            app_iter, status, headers = run_wsgi_app(self.app, env, buffered=True)
            return self.app.response_class(b"".join(app_iter), status=status, headers=headers)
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
    ("Spark/笔记/a.txt", "bad_type"), ("Spark/笔记/.md", "bad_path"),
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
                      "max_entries", "upload_types", "trash"}   # v0.4 第 2 批加 upload_types，第 3 批加 trash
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
    私有文件、广场剪藏和录音上传在登录后各有自己的上限。"""
    from cloud.api import workbench
    from cloud.private import audio

    app, ta = world["app"], world["ta"]
    seen_put = seen_audio = False
    for rule in app.url_map.iter_rules():
        url = rule.rule.replace("<sub_id>", "p1").replace("<feed_id>", "a" * 32).replace("<job_id>", "a" * 32)
        for m in sorted(rule.methods - {"HEAD", "OPTIONS"}):
            for tok in (ta, None):
                headers = {"Host": DOMAIN}
                if tok:
                    headers["Authorization"] = f"Bearer {tok}"
                with app.test_request_context(url, method=m, headers=headers,
                                              environ_base={"REMOTE_ADDR": "127.0.0.1"}):
                    app.preprocess_request()
                    limit = request.max_content_length
                if rule.endpoint == api_app.PRIVATE_PUT_ENDPOINT and tok:     # v0.4：三类上限里最大的（PDF）
                    assert limit == 50 * MB
                    seen_put = True
                elif rule.endpoint == workbench.TRANSCRIBE_ENDPOINT and tok:
                    assert limit == audio.MAX_REQUEST_BYTES == 24 * MB
                    seen_audio = True
                elif rule.endpoint in api_app.SQUARE_CLIP_BODY_MAX and tok:   # v0.3 第 c 批：剪藏正文 13 MB、图片 20 MB
                    assert limit == {"square_clips.create": 13 * MB, "square_clips.put_image": 20 * MB}[rule.endpoint]
                elif rule.endpoint in api_app.FETCH_BODY_MAX and tok:        # v0.6 批 6d：补取回来的字幕，最多 2 MiB（多 1 字节）
                    assert limit == 2 * MB + 1
                else:
                    assert limit == api_app.MAX_BODY_BYTES == 64 * KB, (m, url, tok is not None)
    assert seen_put and seen_audio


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
        c.put(ta, f"Spark/笔记/{name}.txt", body)              # 400 bad_type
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


# ---------------------------------------------------------------- v0.4 第 2 批：图片和 PDF 上传
# 规格：docs/云端规格/v0.4-私有区上传和回收区.md 第 1 节、2.7 节的 upload_types、第 3 节的新错误码。

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 24
GIF = b"GIF89a" + b"\x00" * 24
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x00" * 16
PDF = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n" + b"\x00" * 16
UPLOADS = [("图.png", PNG, "image/png"), ("图.jpg", JPG, "image/jpeg"), ("图.jpeg", JPG, "image/jpeg"),
           ("图.gif", GIF, "image/gif"), ("图.webp", WEBP, "image/webp"), ("文.pdf", PDF, "application/pdf")]
PDF_PATH = "Spark/笔记/论文.pdf"
IMG_PATH = "Spark/笔记/图.png"


class _Stream:
    """假的请求流：按 data 给字节，记下每次 read 要了多少。stop_at：读到这个位置就返回空（当作断开）；
    error_at：读到这个位置抛 OSError（当作连接出错）。on_read(已给出的字节数)：每次读之前调一下。"""

    def __init__(self, data, *, stop_at=None, error_at=None, on_read=None):
        self.data, self.pos, self.sizes = data, 0, []
        self.stop_at, self.error_at, self.on_read = stop_at, error_at, on_read

    def read(self, n=-1):
        self.sizes.append(n)
        if self.on_read:
            self.on_read(self.pos)
        if self.error_at is not None and self.pos >= self.error_at:
            raise OSError("连接断了")
        end = len(self.data) if n is None or n < 0 else self.pos + n
        if self.stop_at is not None:
            end = min(end, self.stop_at)
        out = self.data[self.pos:end]
        self.pos += len(out)
        return out


def _tmp_names(world, who="a"):
    return sorted(p.name for p in (_user_dir(world, who) / vaults.TMP_DIR).iterdir())


def _big(head: bytes, size: int) -> bytes:
    return head + b"\x00" * (size - len(head))


def test_上传_六种扩展名_GET回对应类型_pdf带attachment(world):
    c, ta = world["c"], world["ta"]
    for name, body, ctype in UPLOADS:
        path = f"Spark/笔记/{name}"
        r = c.put(ta, path, body)
        assert r.status_code == 201, (name, r.get_json())
        sha = files.blob_sha_bytes(body)
        assert r.get_json()["sha"] == sha and r.headers["ETag"] == f'"{sha}"'
        r = c.get(ta, path)
        assert r.status_code == 200 and r.get_data() == body
        assert r.headers["Content-Type"] == ctype
        assert r.headers["ETag"] == f'"{sha}"'
        assert r.headers["X-Content-Type-Options"] == "nosniff" and "sandbox" in r.headers["Content-Security-Policy"]
        if name.endswith(".pdf"):
            assert r.headers["Content-Disposition"] == "attachment"
        else:
            assert "Content-Disposition" not in r.headers
    # 清单里照样列出来，sha 是 git blob sha
    got = {f["path"]: f["sha"] for f in c.tree(ta)["files"]}
    assert got == {f"Spark/笔记/{n}": files.blob_sha_bytes(b) for n, b, _ in UPLOADS}
    # 扩展名不分大小写
    assert c.put(ta, "Spark/笔记/大写.PNG", PNG).status_code == 201
    assert c.put(ta, "Spark/笔记/大写.Pdf", PDF).status_code == 201


@pytest.mark.parametrize("name, body", [
    ("x.png", PDF), ("x.pdf", "就是一段文字".encode("utf-8")), ("x.jpg", PNG), ("x.gif", b"GIF88a" + b"\x00" * 10),
    ("x.webp", b"RIFF\x00\x00\x00\x00WAVE" + b"\x00" * 10), ("x.png", b""), ("x.pdf", b"%PD"),
    ("x.png", b"<svg xmlns='http://www.w3.org/2000/svg'><script>1</script></svg>"),
])
def test_上传_文件头跟扩展名对不上_400_什么都没写(world, name, body):
    c, ta = world["c"], world["ta"]
    c.tree(ta)
    before = snapshot(_user_dir(world))
    r = c.put(ta, f"Spark/笔记/{name}", body)
    assert r.status_code == 400 and _err(r) == "type_mismatch"
    assert snapshot(_user_dir(world)) == before


def test_上传_大文件文件头不对_一个字节都没写进tmp(world):
    c, ta = world["c"], world["ta"]
    c.tree(ta)
    before = snapshot(_user_dir(world))
    body = _big(b"%PDF-", 9 * MB)
    s = _Stream(body)
    r = c.call("PUT", FILE, token=ta, query={"path": IMG_PATH}, headers={"If-None-Match": "*"},
               stream=s, length=len(body))
    assert r.status_code == 400 and _err(r) == "type_mismatch"
    assert s.pos <= 1 * MB                   # 只读了文件头那一块就停了
    assert snapshot(_user_dir(world)) == before


@pytest.mark.parametrize("path", ["Spark/笔记/x.svg", "Spark/笔记/x.html", "Spark/笔记/x", "Spark/笔记/x.pdf.svg",
                                  "Spark/笔记/x.txt", "Spark/笔记/x.SVG"])
def test_上传_不在白名单_400_bad_type(world, path):
    c, ta = world["c"], world["ta"]
    c.tree(ta)
    before = snapshot(_user_dir(world))
    r = c.put(ta, path, b"<svg/>")
    assert r.status_code == 400 and _err(r) == "bad_type"
    assert "png" in r.get_json()["error"]["message"]
    assert snapshot(_user_dir(world)) == before


def test_上传_分类上限边界_图片20MB_PDF50MB(world):
    c, ta = world["c"], world["ta"]
    r = c.put(ta, "Spark/笔记/满.png", _big(PNG, 20 * MB))
    assert r.status_code == 201 and r.get_json()["size"] == 20 * MB
    r = c.put(ta, "Spark/笔记/超.png", _big(PNG, 20 * MB + 1))
    assert r.status_code == 413 and _err(r) == "too_large" and "20 MB" in r.get_json()["error"]["message"]
    r = c.put(ta, "Spark/笔记/满.pdf", _big(PDF, 50 * MB))
    assert r.status_code == 201 and r.get_json()["size"] == 50 * MB
    assert c.get(ta, "Spark/笔记/满.pdf").get_data() == _big(PDF, 50 * MB)
    r = c.put(ta, "Spark/笔记/超.pdf", _big(PDF, 50 * MB + 1))
    assert r.status_code == 413 and _err(r) == "too_large" and "50 MB" in r.get_json()["error"]["message"]
    # .md 照旧 8 MB：多 1 字节就 413（不按 PDF 的 50 MB 放）
    r = c.put(ta, "Spark/笔记/超.md", b"a" * (8 * MB + 1))
    assert r.status_code == 413 and _err(r) == "too_large"
    for p in ("Spark/笔记/超.png", "Spark/笔记/超.pdf", "Spark/笔记/超.md"):
        assert c.get(ta, p).status_code == 404
    assert _tmp_names(world) == []


def test_上传_超上限按ContentLength挡_不收请求体(world):
    c, ta = world["c"], world["ta"]
    c.tree(ta)
    for path, size in ((IMG_PATH, 20 * MB + 1), (PDF_PATH, 50 * MB + 1), (NOTE, 8 * MB + 1)):
        s = _Stream(b"")
        r = c.call("PUT", FILE, token=ta, query={"path": path}, headers={"If-None-Match": "*"}, stream=s, length=size)
        assert r.status_code == 413 and _err(r) == "too_large", path
        assert s.sizes == [], path            # 一个字节都没读
    assert _tmp_names(world) == []


def test_上传_大于8MB的不进内存_按块读_临时文件在tmp(world):
    c, ta = world["c"], world["ta"]
    c.tree(ta)
    seen = []

    def look(pos):
        if pos >= 4 * MB and not seen:
            seen.append(_tmp_names(world))
    body = _big(PDF, 12 * MB + 123)
    s = _Stream(body, on_read=look)
    r = c.call("PUT", FILE, token=ta, query={"path": PDF_PATH}, headers={"If-None-Match": "*"},
               stream=s, length=len(body))
    assert r.status_code == 201, r.get_json()
    assert r.get_json()["sha"] == files.blob_sha_bytes(body)
    assert max(s.sizes) <= 1 * MB, max(s.sizes)            # 每次最多要 1 MiB
    assert len(s.sizes) >= 12
    assert len(seen) == 1 and len(seen[0]) == 1 and seen[0][0].endswith(".tmp")   # 收到一半时临时文件在 tmp/
    assert _tmp_names(world) == []                         # 放到位以后 tmp/ 空了
    assert c.get(ta, PDF_PATH).get_data() == body


def test_上传_8MB以内照旧读进内存(world, monkeypatch):
    c, ta = world["c"], world["ta"]
    called = []
    monkeypatch.setattr(files, "stage_stream", lambda *a, **k: called.append(1))
    assert c.put(ta, PDF_PATH, _big(PDF, 8 * MB)).status_code == 201
    assert called == []


def test_上传_第3个同时的大文件_503_busy(tmp_path):
    from cloud.api import guard
    data = make_data_root(tmp_path, [(EMAIL_A, "user")])
    assert guard.MAX_PRIVATE_BIG_UPLOADS_IN_FLIGHT == 2
    app = api_app.create_app(str(data), DOMAIN)
    gate = app.extensions["spark_private_big_gate"]
    assert gate.limit == 2
    c = Client(app)
    ta = c.token(EMAIL_A)
    assert gate.try_enter() and gate.try_enter()          # 两个大文件在传
    s = _Stream(_big(PDF, 9 * MB))
    r = c.call("PUT", FILE, token=ta, query={"path": PDF_PATH}, headers={"If-None-Match": "*"},
               stream=s, length=9 * MB)
    assert r.status_code == 503 and _err(r) == "busy" and r.headers["Retry-After"] == "5"
    assert s.sizes == []
    assert c.put(ta, "Spark/笔记/小.pdf", PDF).status_code == 201     # 小文件不受这道闸门挡
    gate.leave()
    assert c.put(ta, PDF_PATH, _big(PDF, 9 * MB)).status_code == 201
    r = c.put(ta, PDF_PATH, _big(PDF, 9 * MB))                       # 出错（412）也放回位置
    assert r.status_code == 412
    assert gate.try_enter()                                          # 还剩一个位置（另一个仍被占着）
    gate.leave()
    gate.leave()


def test_上传_没带ContentLength_411(world):
    c, ta = world["c"], world["ta"]
    c.tree(ta)
    for path, body in ((PDF_PATH, PDF), (NOTE, b"x")):
        r = c.call("PUT", FILE, token=ta, query={"path": path}, headers={"If-None-Match": "*"},
                   stream=io.BytesIO(body), length=None)
        assert r.status_code == 411 and _err(r) == "length_required"
        assert c.get(ta, path).status_code == 404
    assert _tmp_names(world) == []


@pytest.mark.parametrize("how", ["stop", "error"])
def test_上传_大文件传一半断开_tmp不留_库里没有(world, how):
    c, ta = world["c"], world["ta"]
    c.tree(ta)
    before = snapshot(_user_dir(world))
    body = _big(PDF, 10 * MB)
    kw = {"stop_at": 5 * MB} if how == "stop" else {"error_at": 5 * MB}
    r = c.call("PUT", FILE, token=ta, query={"path": PDF_PATH}, headers={"If-None-Match": "*"},
               stream=_Stream(body, **kw), length=len(body))
    assert r.status_code == 400
    assert _tmp_names(world) == []
    assert snapshot(_user_dir(world)) == before
    assert c.get(ta, PDF_PATH).status_code == 404


def test_上传_小文件传一半断开_库里没有(world):
    c, ta = world["c"], world["ta"]
    c.tree(ta)
    before = snapshot(_user_dir(world))
    r = c.call("PUT", FILE, token=ta, query={"path": PDF_PATH}, headers={"If-None-Match": "*"},
               stream=_Stream(_big(PDF, 1 * MB), stop_at=1000), length=1 * MB)
    assert r.status_code == 400
    assert snapshot(_user_dir(world)) == before


@pytest.mark.parametrize("path, body", [(IMG_PATH, PNG), (PDF_PATH, PDF), (PDF_PATH, _big(PDF, 9 * MB)),
                                        ("Spark/笔记/大图.webp", _big(WEBP, 9 * MB))])
def test_上传_条件写对图片PDF照样生效(world, path, body):
    """逐条跑 .md 的条件写用例：428、400、412 带 current_sha 和 ETag、重发判成功、覆盖、删除要 If-Match。"""
    c, ta = world["c"], world["ta"]
    r = c.put(ta, path, body, create=False)
    assert r.status_code == 428 and _err(r) == "precondition_required"
    for h in ({"If-Match": "*"}, {"If-Match": "W/\"" + "a" * 40 + "\""}, {"If-Match": "a" * 40, "If-None-Match": "*"},
              {"If-None-Match": "\"" + "a" * 40 + "\""}):
        r = c.call("PUT", FILE, token=ta, query={"path": path}, headers=h, data=body)
        assert r.status_code == 400 and _err(r) == "bad_precondition", h
    r = c.put(ta, path, body, sha="0" * 40)
    assert r.status_code == 412 and r.get_json()["error"]["current_sha"] is None
    assert c.get(ta, path).status_code == 404
    sha = files.blob_sha_bytes(body)
    assert c.put(ta, path, body).status_code == 201
    r = c.put(ta, path, body)                                # 重发：current_sha 就是自己这份
    assert r.status_code == 412 and r.get_json()["error"]["current_sha"] == sha
    assert r.headers["ETag"] == f'"{sha}"'
    body2 = body[:-1] + b"\x01"
    r = c.put(ta, path, body2, sha="f" * 40)
    assert r.status_code == 412 and r.get_json()["error"]["current_sha"] == sha
    r = c.put(ta, path, body2, sha=sha)
    assert r.status_code == 200 and r.get_json()["created"] is False
    sha2 = files.blob_sha_bytes(body2)
    assert c.get(ta, path).headers["ETag"] == f'"{sha2}"'
    assert c.call("DELETE", FILE, token=ta, query={"path": path}).status_code == 428
    assert c.delete(ta, path, sha).status_code == 412
    r = c.delete(ta, path, sha2)
    assert r.status_code == 200 and r.get_json()["trashed"] is True
    assert c.get(ta, path).status_code == 404
    assert _tmp_names(world) == []


def test_上传_总量快满_按ContentLength_413_不收请求体_删除照常(tmp_path):
    data, u0 = _baseline(tmp_path)
    c, ta = _app_with(data, quota_bytes=u0["used_bytes"] + 3 * MB)
    r = c.put(ta, IMG_PATH, _big(PNG, 2 * MB))
    assert r.status_code == 201
    user = data / vaults.USERS_DIR / account_id(data, EMAIL_A)
    before = snapshot(user)
    for size in (2 * MB, 9 * MB):                     # 小文件和走临时文件的大文件都在收请求体前挡
        s = _Stream(b"")
        r = c.call("PUT", FILE, token=ta, query={"path": PDF_PATH}, headers={"If-None-Match": "*"},
                   stream=s, length=size)
        assert r.status_code == 413 and _err(r) == "quota_exceeded", size
        assert "已用" in r.get_json()["error"]["message"] and "回收区" in r.get_json()["error"]["message"]
        assert s.sizes == []
    assert snapshot(user) == before
    assert list((user / vaults.TMP_DIR).iterdir()) == []
    # 满了也能删
    r = c.delete(ta, IMG_PATH, files.blob_sha_bytes(_big(PNG, 2 * MB)))
    assert r.status_code == 200


def test_上传_大文件_用量缓存过期_不把自己的临时文件算两遍(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "USAGE_TTL", 0.0)
    data, u0 = _baseline(tmp_path)
    size = 9 * MB
    c, ta = _app_with(data, quota_bytes=u0["used_bytes"] + files.disk_bytes(size))   # 正好放得下
    r = c.put(ta, PDF_PATH, _big(PDF, size))
    assert r.status_code == 201, r.get_json()
    u = c.call("GET", "/api/v1/private/usage", token=ta).get_json()
    assert u["used_bytes"] == u0["used_bytes"] + files.disk_bytes(size)
    r = c.put(ta, "Spark/笔记/再一个.pdf", PDF)
    assert r.status_code == 413 and _err(r) == "quota_exceeded"


def test_上传_大文件_默认缓存_用量不算两遍_还能接着建(tmp_path):
    """用量缓存照默认 60 秒：大文件放到位以后，缓存里的用量不含已经去掉的临时文件。"""
    data, u0 = _baseline(tmp_path)
    size = 9 * MB
    c, ta = _app_with(data, quota_bytes=u0["used_bytes"] + files.disk_bytes(size) + 2 * files.BLOCK)
    assert c.put(ta, PDF_PATH, _big(PDF, size)).status_code == 201
    u = c.call("GET", "/api/v1/private/usage", token=ta).get_json()
    assert u["used_bytes"] == u0["used_bytes"] + files.disk_bytes(size)
    assert u["entries"] == u0["entries"] + 1
    assert c.put(ta, "Spark/笔记/小.md", "x").status_code == 201


def test_上传_大文件收完再比一次总量_超了不留临时文件(tmp_path, monkeypatch):
    """Content-Length 那一次放过去以后（别处同时写满了），锁里按实际大小再比一次：413，tmp/ 不留东西。"""
    data, u0 = _baseline(tmp_path)
    c, ta = _app_with(data, quota_bytes=u0["used_bytes"] + 10 * MB)
    monkeypatch.setattr(files, "precheck_quota", lambda *a, **k: None)
    user = data / vaults.USERS_DIR / account_id(data, EMAIL_A)
    (user / vaults.VAULT_DIR / "Spark" / "笔记" / "别处写的.md").write_bytes(b"x" * (5 * MB))
    r = c.put(ta, PDF_PATH, _big(PDF, 9 * MB))
    assert r.status_code == 413 and _err(r) == "quota_exceeded"
    assert list((user / vaults.TMP_DIR).iterdir()) == []
    assert c.get(ta, PDF_PATH).status_code == 404


def test_上传_条目数上限对图片照样生效(tmp_path):
    data, u0 = _baseline(tmp_path)
    c, ta = _app_with(data, max_entries=u0["entries"] + 1)
    assert c.put(ta, IMG_PATH, PNG).status_code == 201
    r = c.put(ta, PDF_PATH, PDF)
    assert r.status_code == 413 and _err(r) == "too_many_entries"
    assert c.get(ta, PDF_PATH).status_code == 404


def test_用量_upload_types跟配置一致_trash带保留天数(tmp_path):
    data = make_data_root(tmp_path, [(EMAIL_A, "user")])
    c, ta = _app_with(data)
    u = c.call("GET", "/api/v1/private/usage", token=ta).get_json()
    assert u["upload_types"] == {".md": 8 * MB, ".png": 20 * MB, ".jpg": 20 * MB, ".jpeg": 20 * MB,
                                 ".gif": 20 * MB, ".webp": 20 * MB, ".pdf": 50 * MB}
    assert u["trash"] == {"retention_days": 30}         # v0.4 第 3 批：有回收区接口
    c, ta = _app_with(data, pdf_max_bytes=30 * MB, image_max_bytes=3 * MB, trash_days=7)
    u = c.call("GET", "/api/v1/private/usage", token=ta).get_json()
    assert u["upload_types"][".pdf"] == 30 * MB and u["upload_types"][".webp"] == 3 * MB
    assert u["trash"] == {"retention_days": 7}
    # 上传按改过的上限挡
    r = c.put(ta, IMG_PATH, _big(PNG, 3 * MB + 1))
    assert r.status_code == 413 and _err(r) == "too_large"


def test_server把图片PDF上限交给接口应用(tmp_path, monkeypatch):
    from cloud.api import server
    from cloud.config import CloudConfig
    data = make_data_root(tmp_path, [])
    (data / "cloud.json").write_text('{"private_image_mb": 4, "private_pdf_mb": 9}', encoding="utf-8")
    got = {}

    def fake_make_server(host, port, app, **kw):
        got["limits"] = app.extensions["spark_private_limits"]
        raise OSError("不真的绑端口")

    monkeypatch.setattr(server, "make_server", fake_make_server)
    with pytest.raises(OSError):
        server.build_server(CloudConfig(data_root=str(data), domain=DOMAIN, port=0))
    assert (got["limits"].image_max_bytes, got["limits"].pdf_max_bytes) == (4 * MB, 9 * MB)


# ---------------------------------------------------------------- v0.4 第 2 批审查：孤儿临时文件、每账号一个大上传

def test_上传_传大文件前清掉tmp里过时的临时文件_用量随之下降(world):
    c, ta = world["c"], world["ta"]
    c.tree(ta)
    tmp = _user_dir(world) / vaults.TMP_DIR
    old_time = __import__("time").time() - files.STALE_TMP_SECONDS - 60
    stale = tmp / ("a" * 32 + ".tmp")                     # 进程被杀留下的
    stale.write_bytes(b"x" * (3 * MB))
    os.utime(stale, (old_time, old_time))
    fresh = tmp / ("b" * 32 + ".tmp")                     # 别的请求正在传的
    fresh.write_bytes(b"y" * 100)
    other = tmp / "别的名字.tmp"                           # 不是我们起的名字：不动
    other.write_bytes(b"z")
    os.utime(other, (old_time, old_time))
    link = tmp / ("c" * 32 + ".tmp")                      # 符号链接：不动，也不跟过去
    target = world["data"] / "外面的文件"
    target.write_bytes(b"outside")
    os.utime(target, (old_time, old_time))
    os.symlink(target, link)
    u0 = c.call("GET", "/api/v1/private/usage", token=ta).get_json()
    assert u0["used_bytes"] >= 3 * MB
    assert c.put(ta, PDF_PATH, _big(PDF, 9 * MB)).status_code == 201
    assert not stale.exists()
    assert fresh.read_bytes() == b"y" * 100 and other.exists() and link.is_symlink()
    assert target.read_bytes() == b"outside"
    u = c.call("GET", "/api/v1/private/usage", token=ta).get_json()
    assert u["used_bytes"] == u0["used_bytes"] - files.disk_bytes(3 * MB) + files.disk_bytes(9 * MB)


def test_清理过时临时文件_只在锁里_返回清了几个(world):
    c, ta = world["c"], world["ta"]
    c.tree(ta)
    pv = vaults.locate(str(world["data"]), world["a"])
    cache = world["app"].extensions["spark_private_caches"].get(world["a"])
    tmp = _user_dir(world) / vaults.TMP_DIR
    (tmp / ("d" * 32 + ".tmp")).write_bytes(b"1")
    now = __import__("time").time()
    assert files.sweep_stale_tmp(pv, cache, now=now) == 0                       # 新的不动
    assert files.sweep_stale_tmp(pv, cache, now=now + files.STALE_TMP_SECONDS + 5) == 1
    assert _tmp_names(world) == []
    with vaults.vault_lock(pv, 1.0):                                           # 别人拿着锁：503，不清
        (tmp / ("e" * 32 + ".tmp")).write_bytes(b"1")
        with pytest.raises(files.ApiError) as ex:
            files.sweep_stale_tmp(pv, cache, now=now + 10 * files.STALE_TMP_SECONDS, lock_timeout=0.05)
        assert ex.value.status == 503
    assert len(_tmp_names(world)) == 1


def test_上传_同一账号同时只传一个大文件_别的账号照样能传(world):
    c, ta, tb = world["c"], world["ta"], world["tb"]
    c.tree(ta)
    cache_a = world["app"].extensions["spark_private_caches"].get(world["a"])
    assert cache_a.big_upload.acquire(blocking=False)              # A 已经有一个在传
    s = _Stream(_big(PDF, 9 * MB))
    r = c.call("PUT", FILE, token=ta, query={"path": PDF_PATH}, headers={"If-None-Match": "*"},
               stream=s, length=9 * MB)
    assert r.status_code == 503 and _err(r) == "busy" and r.headers["Retry-After"] == "5"
    assert s.sizes == []
    assert c.put(tb, PDF_PATH, _big(PDF, 9 * MB)).status_code == 201       # B 不受影响
    assert c.put(ta, "Spark/笔记/小.pdf", PDF).status_code == 201           # A 的小文件不受影响
    gate = world["app"].extensions["spark_private_big_gate"]
    assert gate.try_enter() and gate.try_enter()                            # 503 时全局位置也放回了
    gate.leave()
    gate.leave()
    cache_a.big_upload.release()
    # 出错以后能再传：文件头不对、412、断开，每次都放回本账号的位置
    r = c.put(ta, IMG_PATH, _big(PDF, 9 * MB))
    assert r.status_code == 400 and _err(r) == "type_mismatch"
    assert c.put(ta, PDF_PATH, _big(PDF, 9 * MB)).status_code == 201
    assert c.put(ta, PDF_PATH, _big(PDF, 9 * MB)).status_code == 412
    r = c.call("PUT", FILE, token=ta, query={"path": "Spark/笔记/断.pdf"}, headers={"If-None-Match": "*"},
               stream=_Stream(_big(PDF, 9 * MB), stop_at=MB), length=9 * MB)
    assert r.status_code == 400
    assert c.put(ta, "Spark/笔记/再传.pdf", _big(PDF, 9 * MB)).status_code == 201
    assert cache_a.big_upload.acquire(blocking=False)
    cache_a.big_upload.release()


# ---------------------------------------------------------------- v0.4 第 3 批：流式 .md 结尾半个 UTF-8 字符

def test_上传_大md结尾半个UTF8字符_跟内存路径一样400_什么都没写(tmp_path):
    """private_file_mb 调到 8 以上时，大 .md 走流式。结尾半个字符要跟内存路径一样回 400 not_utf8。
    （集成会话变异：流式解码不带 final=True 时这条要失败。）"""
    data = make_data_root(tmp_path, [(EMAIL_A, "user")])
    c, ta = _app_with(data, file_max_bytes=16 * MB)
    half = "中".encode("utf-8")[:2]
    r = c.put(ta, "Spark/笔记/小.md", b"a" * 100 + half)                 # 内存路径
    assert r.status_code == 400
    small_code = _err(r)
    c.tree(ta)
    user = data / vaults.USERS_DIR / account_id(data, EMAIL_A)
    before = snapshot(user / vaults.VAULT_DIR)
    body = b"a" * (9 * MB - 2) + half
    s = _Stream(body)
    r = c.call("PUT", FILE, token=ta, query={"path": "Spark/笔记/大.md"}, headers={"If-None-Match": "*"},
               stream=s, length=len(body))
    assert r.status_code == 400 and _err(r) == small_code == "not_utf8"
    assert max(s.sizes) <= files._CHUNK                                     # 确实走了流式
    assert snapshot(user / vaults.VAULT_DIR) == before
    assert list((user / vaults.TMP_DIR).iterdir()) == []
    ok = b"a" * (9 * MB - 3) + "中".encode("utf-8")                         # 完整的字符照常收
    assert c.put(ta, "Spark/笔记/大.md", ok).status_code == 201
