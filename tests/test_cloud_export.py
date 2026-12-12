"""Spark Cloud v0.7 批 7b：导出 Markdown 笔记库（docs/云端规格/v0.7-社交与数据主权.md 第四节）。

核对：压缩包里有私有文件（路径不变）、回收区文件、每篇有笔记的公共文章一个 Markdown、阅读列表、关注、我的推荐、说明；
没有别人的批注、私人订阅的地址、令牌；同一账号同时只能一个导出（409）、全服务同时最多 2 个（503）、24 小时最多 3 次（429）；
流结束或断线以后租约释放；读不出的文件进说明，不拖垮整个导出。不联网，数据在 tmp_path。
"""

from __future__ import annotations

import io
import os
import json
import pathlib
import zipfile

import pytest

from cloud import db
from cloud.accounts import export_data, nicknames, passwords, service
from cloud.api import app as api_app
from cloud.private import files, vaults
from cloud.public import library
from tests.test_cloud_api_catalog import DOMAIN, PW, Client

A, B = "a@example.com", "b@example.com"
DOC = "Spark/信息/订阅一/20261105_文章一.md"
BODY = "# 文章一\n\n这是第一段，里面有一句话值得划线。\n"
SECRET_URL = "https://secret.example.com/feed?token=SECRETTOKEN123"


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 10, r=8, p=1))


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "cloud-data"
    root.mkdir()
    (root / vaults.USERS_DIR).mkdir(mode=0o700)
    conn = db.open_db(str(root))
    for email in (A, B):
        service.create_account(conn, email, PW)
    ids = {r["email"]: r["id"] for r in conn.execute("SELECT id, email FROM accounts")}
    nicknames.change(conn, ids[A], "阿甲")
    nicknames.change(conn, ids[B], "阿乙")
    conn.execute("INSERT INTO private_feeds (id, account_id, title, kind, host, identity, config, created_at, next_at)"
                 " VALUES ('f1', ?, '我的私订', 'podcast', 'secret.example.com', x'01', ?, 1, 1)",
                 (ids[A], SECRET_URL.encode()))
    conn.commit()
    conn.close()
    lib = library.locate(str(root))
    library.ensure(lib)
    doc = pathlib.Path(lib.vault_root) / DOC
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text(BODY, encoding="utf-8")
    app = api_app.create_app(str(root), DOMAIN)
    c = Client(app)
    pv = vaults.locate(str(root), ids[A])
    vaults.ensure(pv)
    cache = files.AccountCache(ids[A])
    files.write(pv, cache, "Spark/笔记/随手记.md", "# 随手记\n\n私有内容\n".encode(), if_none_match=True)
    files.write(pv, cache, "Spark/笔记/删掉的.md", "# 删掉的\n".encode(), if_none_match=True)
    files.delete(pv, cache, "Spark/笔记/删掉的.md", if_match=files.blob_sha_bytes("# 删掉的\n".encode()))
    return {"root": root, "ids": ids, "c": c, "t": {e: c.token(e) for e in (A, B)}, "pv": pv}


def _note(env, who, **body):
    r = env["c"].call("POST", "/api/v1/public-notes", token=env["t"][who], body={"path": DOC, **body})
    assert r.status_code == 201, r.get_data(as_text=True)
    return r.get_json()


def _export(env, who=A, *, read=True):
    r = env["c"].call("GET", "/api/v1/account/export", token=env["t"][who])
    if read and r.status_code == 200:
        r.get_data()                      # 读完整个流：生成器的 finally 释放租约
        r.close()
    return r


def _zip(resp) -> zipfile.ZipFile:
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return zipfile.ZipFile(io.BytesIO(resp.get_data()))


def test_要登录(env):
    assert env["c"].call("GET", "/api/v1/account/export").status_code == 401


def test_压缩包里有什么(env):
    _note(env, A, kind="highlight", quote="这是第一段，里面有一句话")
    n = _note(env, A, kind="note", quote="值得划线", text="我的批注")
    _note(env, A, kind="reflection", text="我的读后感")
    env["c"].call("PUT", f"/api/v1/public-notes/{n['id']}", token=env["t"][A], body={"visibility": "public"})
    _note(env, B, kind="note", quote="这是第一段", text="乙的批注，不能出现在甲的导出里")
    r = _export(env)
    assert r.headers["Content-Type"] == "application/zip" and "spark-export-" in r.headers["Content-Disposition"]
    z = _zip(r)
    names = set(z.namelist())
    assert {"Spark/笔记/随手记.md", f"公共文章笔记/{DOC}", "阅读列表.md", "关注.md", "我的推荐.md", "说明.txt"} <= names
    assert any(n.startswith("回收区/") and n.endswith("删掉的.md") for n in names)
    assert z.read("Spark/笔记/随手记.md").decode() == "# 随手记\n\n私有内容\n"
    notes = z.read(f"公共文章笔记/{DOC}").decode()
    assert "我的读后感" in notes and "我的批注（公开中）" in notes and "> 这是第一段，里面有一句话" in notes
    assert "乙的批注" not in notes
    blob = b"".join(z.read(n) for n in z.namelist())
    assert b"SECRETTOKEN123" not in blob and b"secret.example.com" not in blob and env["t"][A].encode() not in blob
    assert "我的私订" in z.read("关注.md").decode()
    assert z.testzip() is None


def test_每个账号只导出自己的(env):
    z = _zip(_export(env, B))
    assert "Spark/笔记/随手记.md" not in z.namelist()
    assert z.read("阅读列表.md").decode().strip().endswith("没有星标和稍后再读。")


def test_同时只能一个_断线或结束后释放_次数限制(env, monkeypatch):
    conn = db.open_db(str(env["root"]))
    started = export_data.acquire(conn, env["ids"][A])
    assert _export(env).status_code == 409 and _export(env).get_json()["error"]["code"] == "export_running"
    export_data.release(conn, env["ids"][A], started + 999)            # 别人的租约号：不删
    assert _export(env).status_code == 409
    export_data.release(conn, env["ids"][A], started)
    conn.close()
    assert _export(env).status_code == 200                              # 读完整个流以后租约释放
    assert _export(env).status_code == 200
    r = _export(env)
    assert r.status_code == 429 and "Retry-After" in r.headers          # 24 小时 3 次：前面 acquire 一次加这里两次
    assert _export(env, B).status_code == 200                           # 别人不受影响


def test_全服务同时最多两个(env, monkeypatch):
    conn = db.open_db(str(env["root"]))
    monkeypatch.setattr(export_data, "GLOBAL_MAX", 1)
    export_data.acquire(conn, env["ids"][B])
    r = _export(env)
    assert r.status_code == 503 and r.get_json()["error"]["code"] == "export_busy"
    conn.close()


def test_过期的租约不挡路(env):
    conn = db.open_db(str(env["root"]))
    export_data.acquire(conn, env["ids"][A], now=1000)
    conn.close()
    assert _export(env).status_code == 200                              # 租约在 1970 年就到期了


def test_读不出的文件进说明_不拖垮导出(env, monkeypatch):
    real = files.open_file

    def flaky(pv, rel):
        if rel.endswith("随手记.md"):
            raise files._not_found()
        return real(pv, rel)

    monkeypatch.setattr(files, "open_file", flaky)
    z = _zip(_export(env))
    assert "Spark/笔记/随手记.md" not in z.namelist()
    assert "Spark/笔记/随手记.md" in z.read("说明.txt").decode()


def test_导出里的路径都安全(env):
    names = _zip(_export(env)).namelist()
    assert all(not n.startswith("/") and ".." not in n.split("/") and "\\" not in n for n in names)


def test_导出不写日志里的文件名(env, caplog):
    import logging
    with caplog.at_level(logging.DEBUG):
        _export(env)
    assert "随手记" not in caplog.text and "SECRETTOKEN123" not in caplog.text


def test_流没读完时占着租约_关掉响应就释放(env):
    first = _export(env, read=False)
    assert first.status_code == 200
    assert _export(env).status_code == 409                              # 还在传
    first.close()                                                       # 客户端断线
    assert _export(env).status_code == 200


def test_导出不含保存的服务商钥匙(env, tmp_path, monkeypatch):
    from cloud.private import report_jobs
    keyfile = tmp_path / "test-report-key"
    keyfile.write_bytes(os.urandom(32))
    monkeypatch.setenv(report_jobs.KEY_ENV, str(keyfile))
    env["c"].c.application.extensions["spark_report_cipher"] = report_jobs.load_cipher()   # env 夹具先建应用，后设钥匙文件
    key = "fixture-saved-key-export-0001"
    r = env["c"].call("PUT", "/api/v1/workbench/settings", token=env["t"][A],
                      body={"provider": "openrouter", "key": key, "model": "example/m"})
    assert r.status_code == 200, r.get_data(as_text=True)
    c = db.open_db(str(env["root"]))
    cipher = c.execute("SELECT credential FROM private_workbench_settings").fetchone()[0]
    c.close()
    z = _zip(_export(env))
    blob = b"".join(z.read(n) for n in z.namelist())
    assert key.encode() not in blob and bytes(cipher) not in blob and b"example/m" not in blob
