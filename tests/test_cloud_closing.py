"""Spark Cloud v0.7 批 7c：账号注销（docs/云端规格/v0.7-社交与数据主权.md 第五节）。

核对：申请要密码；本人别的会话作废、当前这个保留；注销中的账号只能用白名单接口（所有接口逐个扫）；
取消；清除开始后不能取消；最后一个管理员不能注销；到期清除：私有库整个删除、个人数据删除、账号变墓碑、
邮箱昵称释放、广场已发布的剪藏留下；清到一半崩溃能接着做；一个账号出错不影响别的账号；旧昵称 90 天后清空。
不联网，数据在 tmp_path。
"""

from __future__ import annotations

import os
import pathlib

import pytest

from cloud import db
from cloud.accounts import closing, nicknames, passwords, service, sessions
from cloud.api import app as api_app
from cloud.private import files, vaults
from tests.test_cloud_api_catalog import DOMAIN, PW, Client

A, B, C, ADMIN, ADMIN2 = "a@example.com", "b@example.com", "c@example.com", "root@example.com", "root2@example.com"
DAY = closing.DAY
T0 = 1_800_000_000


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 10, r=8, p=1))


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "cloud-data"
    root.mkdir()
    (root / vaults.USERS_DIR).mkdir(mode=0o700)
    conn = db.open_db(str(root))
    for email in (A, B, C):
        service.create_account(conn, email, PW)
    service.create_account(conn, ADMIN, PW, role="admin")
    ids = {r["email"]: r["id"] for r in conn.execute("SELECT id, email FROM accounts")}
    nicknames.change(conn, ids[A], "阿甲")
    nicknames.change(conn, ids[B], "阿乙")
    conn.commit()
    conn.close()
    app = api_app.create_app(str(root), DOMAIN)
    c = Client(app)
    return {"root": root, "ids": ids, "c": c, "app": app, "t": {e: c.token(e) for e in (A, B, C)}}


def _conn(env):
    return db.open_db(str(env["root"]))


def _close(env, who=A, password=PW, token=None):
    return env["c"].call("POST", "/api/v1/account/closing", token=token or env["t"][who], body={"password": password})


def _row(env, who):
    c = _conn(env)
    try:
        return dict(c.execute("SELECT * FROM accounts WHERE id = ?", (env["ids"][who],)).fetchone())
    finally:
        c.close()


def _vault(env, who=A):
    pv = vaults.locate(str(env["root"]), env["ids"][who])
    vaults.ensure(pv)
    cache = files.AccountCache(env["ids"][who])
    files.write(pv, cache, "Spark/笔记/随手记.md", "# 随手记\n".encode(), if_none_match=True)
    return pv


def test_申请要密码(env):
    assert _close(env, password="不对的密码呀呀呀呀").status_code == 403
    assert _row(env, A)["closing_at"] is None
    assert env["c"].call("POST", "/api/v1/account/closing", token=env["t"][A], body={}).status_code == 400
    assert env["c"].call("POST", "/api/v1/account/closing").status_code == 401
    r = _close(env)
    assert r.status_code == 200
    state = r.get_json()["closing"]
    assert state["by"] == "self" and state["purge_at"] == state["at"] + 30 * DAY
    assert _close(env).get_json()["error"]["code"] == "account_closing"      # 已在注销中：门先拦（申请接口不在白名单）


def test_申请以后_本人别的会话作废_当前保留_不加auth_epoch(env):
    other = env["c"].token(A)
    epoch = _row(env, A)["auth_epoch"]
    assert _close(env).status_code == 200
    assert _row(env, A)["auth_epoch"] == epoch
    assert env["c"].call("GET", "/api/v1/auth/session", token=env["t"][A]).status_code == 200
    assert env["c"].call("GET", "/api/v1/auth/session", token=other).status_code == 401


def test_申请以后_私人订阅停用_排队的任务取消(env):
    c = _conn(env)
    aid = env["ids"][A]
    c.execute("INSERT INTO private_feeds (id, account_id, title, kind, host, identity, config, created_at, next_at)"
              " VALUES ('f1', ?, 't', 'podcast', 'h', x'01', x'02', 1, 1)", (aid,))
    c.execute("INSERT INTO private_report_jobs (id, account_id, kind, title, sources, credential, status, created_at,"
              " updated_at) VALUES ('j1', ?, 'insight', 't', '[]', x'01', 'queued', 1, 1)", (aid,))
    c.commit()
    c.close()
    assert _close(env).status_code == 200
    c = _conn(env)
    assert c.execute("SELECT enabled FROM private_feeds WHERE id = 'f1'").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM private_report_jobs WHERE id = 'j1'").fetchone()[0] == 0
    c.close()


def test_get_account_注销中带closing(env):
    r = env["c"].call("GET", "/api/v1/account", token=env["t"][A])
    assert r.status_code == 200 and "closing" not in r.get_json() and r.get_json()["nickname"] == "阿甲"
    _close(env)
    got = env["c"].call("GET", "/api/v1/account", token=env["t"][A]).get_json()
    assert got["closing"]["by"] == "self"


ALLOWED = {"closing.get_account", "export.download", "closing.cancel_closing", "auth.logout", "auth.session"}


def test_注销中_除白名单外所有接口一律403(env):
    _close(env)
    tok = env["t"][A]
    rules = [r for r in env["app"].url_map.iter_rules() if r.endpoint != "static"]
    checked = 0
    for rule in rules:
        if rule.endpoint in api_app.PUBLIC_ENDPOINTS or rule.endpoint in ALLOWED:
            continue
        for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
            path = rule.rule.replace("<path:", "<").replace("<", "x").replace(">", "")
            import re
            path = re.sub(r"<[^>]+>", "x", rule.rule)
            r = env["c"].call(method, path, token=tok, body={} if method in ("POST", "PUT") else None)
            assert r.status_code == 403 and r.get_json()["error"]["code"] == "account_closing", (method, path, r.status_code)
            checked += 1
    assert checked > 30
    msg = env["c"].call("GET", "/api/v1/private/tree", token=tok).get_json()["error"]["message"]
    assert "清除" in msg


def test_注销中能导出_能退出(env):
    _vault(env)
    _close(env)
    assert env["c"].call("GET", "/api/v1/account/export", token=env["t"][A]).status_code == 200
    assert env["c"].call("POST", "/api/v1/auth/logout", token=env["t"][A]).status_code == 200


def test_取消(env):
    _close(env)
    tok = env["t"][A]
    assert env["c"].call("POST", "/api/v1/account/closing/cancel", token=tok, body={"password": "不对的密码呀呀呀呀"}).status_code == 403
    assert env["c"].call("POST", "/api/v1/account/closing/cancel", token=tok, body={"password": PW}).status_code == 200
    assert _row(env, A)["closing_at"] is None
    assert env["c"].call("GET", "/api/v1/private/tree", token=tok).status_code == 200      # 门开了
    r = env["c"].call("POST", "/api/v1/account/closing/cancel", token=tok, body={"password": PW})
    assert r.status_code == 409 and r.get_json()["error"]["code"] == "not_closing"


def test_清除开始后不能取消(env):
    _close(env)
    c = _conn(env)
    t = _row(env, A)["closing_at"] + 30 * DAY
    assert closing.claim(c, env["ids"][A], now=t)
    with pytest.raises(closing.ClosingError) as e:
        closing.cancel(c, env["ids"][A], actor_id=env["ids"][A])
    assert e.value.code == "already_purging"
    c.close()


def test_不满30天不能抢占(env):
    _close(env)
    c = _conn(env)
    at = _row(env, A)["closing_at"]
    assert closing.due(c, now=at + 30 * DAY - 1) == [] and not closing.claim(c, env["ids"][A], now=at + 30 * DAY - 1)
    assert closing.due(c, now=at + 30 * DAY) == [env["ids"][A]]
    c.close()


def test_最后一个管理员不能注销_管理员不能自己发起(env):
    c = _conn(env)
    admin = env["ids"][ADMIN]
    with pytest.raises(closing.ClosingError) as e:
        closing.request(c, admin, actor_id=admin)
    assert e.value.code == "last_admin"
    service.create_account(c, ADMIN2, PW, role="admin")
    a2 = c.execute("SELECT id FROM accounts WHERE email = ?", (ADMIN2,)).fetchone()[0]
    closing.request(c, a2, actor_id=admin)                          # 管理员 1 给管理员 2 发起：可以
    with pytest.raises(closing.ClosingError) as e:
        closing.request(c, admin, actor_id=a2)                      # 现在只剩管理员 1 是正常的
    assert e.value.code == "last_admin"
    assert c.execute("SELECT auth_epoch FROM accounts WHERE id = ?", (a2,)).fetchone()[0] == 1   # 管理员发起：auth_epoch 加一
    c.close()


def _prepare_full(env):
    """账号 A 有：私有库、笔记、推荐、关注、广场草稿、已发布剪藏、未批准的建议、会话；B 有一份笔记作对照。"""
    pv = _vault(env, A)
    _vault(env, B)
    c = _conn(env)
    a, b = env["ids"][A], env["ids"][B]
    for who, kind in ((a, "note"), (b, "note")):
        c.execute("INSERT INTO public_notes (id, account_id, path, kind, quote, before, start, \"end\", doc_sha, text,"
                  " visibility, created_at, updated_at, published_at) VALUES (?, ?, 'x.md', ?, 'q', '', 0, 1, 's', 't',"
                  " 'public', 1, 1, 1)", (f"n-{who}", who, kind))
    c.execute("INSERT INTO recommendations (id, account_id, path, note, first_at, updated_at) VALUES ('r1', ?, 'x.md', '', 1, 1)", (a,))
    for sid, status in (("s-draft", "draft"), ("s-active", "active")):
        c.execute("INSERT INTO square_items (id, path, link_key, title, created_by, created_at, status)"
                  " VALUES (?, ?, ?, 'T', ?, 1, ?)", (sid, f"p/{sid}.md", sid, a, status))
    c.execute("INSERT INTO subscription_suggestions (id, account_id, kind, url, identity, title, created_at, status)"
              " VALUES ('g1', ?, 'podcast', 'https://e.example/x', 'i1', 'T', 1, 'pending')", (a,))
    c.execute("INSERT INTO subscription_suggestions (id, account_id, kind, url, identity, title, created_at, status)"
              " VALUES ('g2', ?, 'podcast', 'https://e.example/y', 'i2', 'T', 1, 'approved')", (a,))
    c.commit()
    c.close()
    return pv


def test_到期清除_个人数据没了_账号变墓碑_别人的不动(env):
    pv = _prepare_full(env)
    a, b = env["ids"][A], env["ids"][B]
    _close(env)
    at = _row(env, A)["closing_at"]
    c = _conn(env)
    out = closing.run_due(c, str(env["root"]), now=at + 30 * DAY)
    assert out == {"closed": 1, "failed": 0}
    assert not os.path.exists(pv.root)
    assert os.path.isdir(vaults.locate(str(env["root"]), b).root)
    row = _row(env, A)
    assert row["email"] == f"closed-{a}@closed.invalid" and row["password_hash"] == "!" and row["status"] == "disabled"
    assert row["nickname"] is None and row["nickname_key"] is None and row["closed_at"] == at + 30 * DAY
    for table in ("public_notes", "recommendations", "sessions"):
        assert c.execute(f"SELECT COUNT(*) FROM {table} WHERE account_id = ?", (a,)).fetchone()[0] == 0, table
    assert c.execute("SELECT COUNT(*) FROM public_notes WHERE account_id = ?", (b,)).fetchone()[0] == 1
    st = dict(c.execute("SELECT id, status FROM square_items").fetchall())
    assert st == {"s-draft": "removed", "s-active": "active"}           # 广场已发布的留下，草稿收回
    sug = dict(c.execute("SELECT id, status FROM subscription_suggestions").fetchall())
    assert sug == {"g2": "approved"}
    assert c.execute("SELECT detail FROM audit_log WHERE action = 'account.closed'").fetchone()[0] == ""
    assert "a@example.com" not in str([tuple(r) for r in c.execute("SELECT * FROM audit_log WHERE action LIKE 'account.clos%'")])
    c.close()


def test_清除后_登录不了_邮箱和昵称释放(env):
    _close(env)
    at = _row(env, A)["closing_at"]
    c = _conn(env)
    closing.run_due(c, str(env["root"]), now=at + 30 * DAY)
    r = env["c"].call("POST", "/api/v1/auth/login", body={"email": A, "password": PW})
    assert r.status_code in (401, 403)
    service.create_account(c, A, PW)                                    # 同一个邮箱能再用
    new = c.execute("SELECT id FROM accounts WHERE email = ?", (A,)).fetchone()[0]
    assert new != env["ids"][A]
    nicknames.change(c, new, "阿甲")                                    # 昵称释放了
    c.close()


def test_清到一半崩溃_下一轮接着做(env, monkeypatch):
    pv = _vault(env)
    _close(env)
    at = _row(env, A)["closing_at"]
    c = _conn(env)
    real = closing.finish

    def boom(*a, **k):
        raise OSError("磁盘出错")

    monkeypatch.setattr(closing, "finish", boom)
    out = closing.run_due(c, str(env["root"]), now=at + 30 * DAY)
    assert out["failed"] == 1 and out["closed"] == 0
    assert not os.path.exists(pv.root) and _row(env, A)["purging_at"] is not None and _row(env, A)["closed_at"] is None
    monkeypatch.setattr(closing, "finish", real)
    assert closing.run_due(c, str(env["root"]), now=at + 31 * DAY)["closed"] == 1
    assert _row(env, A)["closed_at"] == at + 31 * DAY
    c.close()


def test_一个账号出错_不影响别的账号(env, monkeypatch):
    _vault(env, A)
    _vault(env, B)
    for who in (A, B):
        _close(env, who)
    at = max(_row(env, A)["closing_at"], _row(env, B)["closing_at"])
    real = closing.purge_files

    def flaky(root, account_id):
        if account_id == env["ids"][A]:
            raise OSError("坏了")
        return real(root, account_id)

    monkeypatch.setattr(closing, "purge_files", flaky)
    c = _conn(env)
    out = closing.run_due(c, str(env["root"]), now=at + 30 * DAY)
    assert out == {"closed": 1, "failed": 1}
    assert _row(env, B)["closed_at"] is not None and _row(env, A)["closed_at"] is None
    c.close()


def test_账号目录是符号链接_只删链接不删目标(env, tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("别删")
    pv = vaults.locate(str(env["root"]), env["ids"][A])
    os.symlink(victim, pv.root)
    closing.purge_files(str(env["root"]), env["ids"][A])
    assert not os.path.lexists(pv.root) and (victim / "keep.txt").read_text() == "别删"


def test_目录不在也算成功(env):
    closing.purge_files(str(env["root"]), env["ids"][C])


def test_旧昵称保留90天后清空(env):
    _close(env)
    at = _row(env, A)["closing_at"]
    c = _conn(env)
    closing.run_due(c, str(env["root"]), now=at + 30 * DAY)
    n = c.execute("SELECT COUNT(*) FROM nickname_changes WHERE account_id = ? AND new_nickname != ''", (env["ids"][A],)).fetchone()[0]
    assert n == 1
    assert closing.purge_nickname_history(c, now=at + 30 * DAY + 89 * DAY) == 0
    assert closing.purge_nickname_history(c, now=at + 30 * DAY + 90 * DAY) == 1
    assert c.execute("SELECT COUNT(*) FROM nickname_changes WHERE account_id = ? AND new_nickname != ''", (env["ids"][A],)).fetchone()[0] == 0
    c.close()


def test_清除对已清除的账号是空操作(env):
    _close(env)
    at = _row(env, A)["closing_at"]
    c = _conn(env)
    closing.run_due(c, str(env["root"]), now=at + 30 * DAY)
    assert closing.due(c, now=at + 99 * DAY) == [] and closing.finish(c, env["ids"][A]) is False
    with pytest.raises(closing.ClosingError):
        closing.request(c, env["ids"][A], actor_id=env["ids"][ADMIN])
    c.close()


def test_注销中的管理员不能登后台(env):
    from cloud.console import auth as console_auth
    c = _conn(env)
    service.create_account(c, ADMIN2, PW, role="admin")
    a2 = c.execute("SELECT id FROM accounts WHERE email = ?", (ADMIN2,)).fetchone()[0]
    assert console_auth.login(c, ADMIN2, PW)[0] == a2
    closing.request(c, a2, actor_id=env["ids"][ADMIN])
    with pytest.raises(console_auth.LoginFailed):
        console_auth.login(c, ADMIN2, PW)
    closing.cancel(c, a2, actor_id=env["ids"][ADMIN])
    assert console_auth.login(c, ADMIN2, PW)[0] == a2
    c.close()


def test_账号只取自令牌_带别人的账号id也只注销自己(env):
    r = env["c"].call("POST", "/api/v1/account/closing", token=env["t"][B],
                      body={"password": PW, "account_id": env["ids"][A], "email": A})
    assert r.status_code == 200
    assert _row(env, B)["closing_at"] is not None and _row(env, A)["closing_at"] is None
    assert _row(env, C)["closing_at"] is None


def test_墓碑账号不能被启用_清除开始后私有库不再被写(env):
    from cloud.accounts import store
    from cloud.private import report_jobs
    _close(env)
    at = _row(env, A)["closing_at"]
    c = _conn(env)
    aid = env["ids"][A]
    assert report_jobs.account_active(c, aid)
    closing.claim(c, aid, now=at + 30 * DAY)
    assert not report_jobs.account_active(c, aid)
    closing.run_due(c, str(env["root"]), now=at + 30 * DAY)
    tomb = c.execute("SELECT email FROM accounts WHERE id = ?", (aid,)).fetchone()[0]
    with pytest.raises(store.AccountNotFound):
        store.set_status(c, tomb, "active")
    assert _row(env, A)["status"] == "disabled"
    c.close()


def test_清除_保存的服务商钥匙密文也删掉_别人的不动(env):
    """线上版本把用户的钥匙密文存在 private_workbench_settings。账号行留着（墓碑），外键级联不会触发，要显式删。"""
    a, b = env["ids"][A], env["ids"][B]
    c = _conn(env)
    for acct in (a, b):
        c.execute("INSERT INTO private_workbench_settings (account_id, provider, credential, model) VALUES (?, 'openrouter', ?, 'm')",
                  (acct, b"\x01\x02"))
        c.execute("INSERT INTO private_workbench_settings (account_id, provider, credential, model) VALUES (?, 'openai', ?, '')",
                  (acct, b"\x03"))
    c.commit()
    c.close()
    _close(env)
    at = _row(env, A)["closing_at"]
    c = _conn(env)
    assert closing.run_due(c, str(env["root"]), now=at + 30 * DAY) == {"closed": 1, "failed": 0}
    assert c.execute("SELECT COUNT(*) FROM private_workbench_settings WHERE account_id = ?", (a,)).fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM private_workbench_settings WHERE account_id = ?", (b,)).fetchone()[0] == 2
    c.close()
