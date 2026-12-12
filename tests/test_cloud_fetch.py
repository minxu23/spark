"""Spark Cloud v0.6 批 6d：YouTube 补取（docs/云端规格/v0.6-内容流转.md 第六节）。

核对：被 YouTube 拦的条目记成任务；只有授权过的账号能领（别人 404）；字幕只收 VTT 或 SRT；视频 id 对不上、不是自己租着的、
重复上传都拒；租约到期回 open 并计次数、试满 3 次记 failed；每人每天最多领 50 个；订阅不在了任务取消；
传回的字幕写进订阅的字幕缓存，下一轮处理在 YouTube 仍然拦着的情况下也能做成；管理后台能授权、收回、看到任务数和提交人。
不联网，数据在 tmp_path。
"""

from __future__ import annotations

import os

import pytest

from apps.summit import pipeline, tracking
from cloud import db
from cloud.accounts import fetch_tasks, passwords, service
from cloud.api import app as api_app
from cloud.console import app as console_app
from cloud.public import subscriptions as public_subs
from cloud.public import library
from cloud.public import subtitles
from tests.test_cloud_api_catalog import Client, DOMAIN, PW
from tests.test_cloud_console_pages import Browser, login
from tests.test_cloud_processing import (YT_URL, add_sub, data_root, make_worker, net, youtube,  # noqa: F401
                                         install_guards, note_files)

ADMIN, A, B = "admin@example.com", "a@example.com", "b@example.com"
VID = "vid00000001"
SRT = b"1\n00:00:01,000 --> 00:00:03,000\nHello there.\n\n2\n00:00:03,500 --> 00:00:06,000\nThis is a test.\n"
VTT = b"WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nHello there.\n"


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 10, r=8, p=1))


@pytest.fixture
def world(data_root):
    conn = db.open_db(str(data_root))
    service.create_account(conn, ADMIN, PW, role="admin")
    for email in (A, B):
        service.create_account(conn, email, PW)
    conn.close()
    sub = add_sub(data_root, YT_URL, "演示频道", "track", source_type="youtube")
    return data_root, sub


def _conn(root):
    return db.open_db(str(root))


def _id(root, email):
    conn = _conn(root)
    try:
        return conn.execute("SELECT id FROM accounts WHERE email = ?", (email,)).fetchone()["id"]
    finally:
        conn.close()


def _tasks(root):
    conn = _conn(root)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM fetch_tasks ORDER BY created_at, rowid")]
    finally:
        conn.close()


def _grant(root, email=A):
    conn = _conn(root)
    admin_id = conn.execute("SELECT id FROM accounts WHERE email = ?", (ADMIN,)).fetchone()["id"]
    with db.transaction(conn):
        fetch_tasks.grant(conn, admin_id, email)
    conn.close()


def _open(root, sub, ids=(VID,)):
    conn = _conn(root)
    n = fetch_tasks.open_tasks(conn, "job1", sub["id"], list(ids))
    conn.close()
    return n


def _api(root):
    c = Client(api_app.create_app(str(root), DOMAIN))
    return c, {"A": c.token(A), "B": c.token(B)}


def _put(c, token, task_id, body, **q):
    q = {"video_id": VID, "lang": "en", **q}
    resp = c.c.open(f"/api/v1/fetch/{task_id}/result", method="PUT", query_string=q, data=body,
                    headers={"Host": DOMAIN, "Authorization": f"Bearer {token}", "Content-Type": "application/octet-stream"},
                    environ_base={"REMOTE_ADDR": "127.0.0.1"})
    c.responses.append(resp)
    return resp


# ---------------------------------------------------------------- 字幕解析

def test_字幕_SRT转成VTT_VTT原样收_别的格式都拒():
    out = subtitles.to_vtt(SRT)
    assert out.startswith("WEBVTT") and "00:00:01.000 --> 00:00:03.000" in out and "Hello there." in out
    assert subtitles.to_vtt(VTT).startswith("WEBVTT")
    for bad in (b"", b"just some text", b"WEBVTT\n\nno cues", b"1\n00:00:01,000 --> 00:00:02,000\n\n",
                b"<html><script>x</script></html>", b"\xff\xfe\x00\x00", b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nx\x00y",
                b"x" * (subtitles.MAX_BYTES + 1)):
        with pytest.raises(subtitles.BadSubtitle):
            subtitles.to_vtt(bad)
    for lang in ("en", "zh-Hans", "pt-BR"):
        assert subtitles.valid_lang(lang) == lang
    for lang in ("", "e", "../x", "en/../..", "x" * 20, None):
        with pytest.raises(subtitles.BadSubtitle):
            subtitles.valid_lang(lang)


# ---------------------------------------------------------------- 任务

def test_建任务_视频id不合法跳过_已有的不重复(world):
    root, sub = world
    assert _open(root, sub, [VID, "bad id!", "short", "../etc/passwd", VID, "vid00000002"]) == 2
    assert _open(root, sub) == 0
    assert [t["video_id"] for t in _tasks(root)] == [VID, "vid00000002"]


def test_领任务_没授权404_授权后领到_再领没有204_别人读不到(world):
    root, sub = world
    _open(root, sub)
    c, t = _api(root)
    assert c.call("POST", "/api/v1/fetch/claim", token=t["A"]).status_code == 404       # 没授权
    _grant(root, A)
    r = c.call("POST", "/api/v1/fetch/claim", token=t["A"])
    assert r.status_code == 200
    got = r.get_json()
    assert got["video_id"] == VID and got["want"] == "subtitle" and set(got) == {"id", "video_id", "want", "lease_until"}
    assert c.call("POST", "/api/v1/fetch/claim", token=t["A"]).status_code == 204       # 没别的了
    assert _tasks(root)[0]["status"] == "leased" and _tasks(root)[0]["leased_by"] == _id(root, A)
    assert c.call("POST", "/api/v1/fetch/claim").status_code == 401


def test_提交字幕_通过后done_写进订阅的字幕缓存_缓存格式和pipeline对得上(world):
    root, sub = world
    _open(root, sub)
    _grant(root, A)
    c, t = _api(root)
    tid = c.call("POST", "/api/v1/fetch/claim", token=t["A"]).get_json()["id"]
    assert _put(c, t["A"], tid, SRT).status_code == 200
    row = _tasks(root)[0]
    assert row["status"] == "done" and row["done_at"] and row["leased_by"] == _id(root, A)   # 提交人一直留着
    cache = os.path.join(sub["folder"], ".cache", "sources")           # YouTube 频道（track）走 tracking 的缓存目录
    assert sorted(os.listdir(cache)) == [f"{VID}.en.vtt", f"{VID}.meta.json"]
    got = pipeline.download_subtitle(VID, cache, tracking.YOUTUBE_LANG_PREFS, status={})        # 命中缓存，不联网
    assert got and got["lang"] == "en" and got["path"].endswith(f"{VID}.en.vtt")
    assert open(got["path"], encoding="utf-8").read().startswith("WEBVTT")
    assert _put(c, t["A"], tid, SRT).status_code == 409                        # 重复上传


def test_提交_各种拒绝(world):
    root, sub = world
    _open(root, sub, [VID, "vid00000002"])
    _grant(root, A)
    _grant(root, B)
    c, t = _api(root)
    tid = c.call("POST", "/api/v1/fetch/claim", token=t["A"]).get_json()["id"]
    assert _put(c, t["B"], tid, VTT).status_code == 404                        # 别人的任务
    assert _put(c, t["A"], tid, VTT, video_id="vid00000002").status_code == 409   # 视频 id 对不上
    assert _put(c, t["A"], tid, b"not a subtitle").status_code == 400
    assert _put(c, t["A"], tid, VTT, lang="../x").status_code == 400
    assert _put(c, t["A"], tid, b"x" * (2 * 1024 * 1024 + 2)).status_code == 413
    assert _put(c, t["A"], "nope", VTT).status_code == 404
    assert os.path.exists(os.path.join(sub["folder"], ".cache")) is False       # 拒绝的什么都没写
    assert _tasks(root)[0]["status"] == "leased"
    tid2 = c.call("POST", "/api/v1/fetch/claim", token=t["B"]).get_json()["id"]
    assert _put(c, t["A"], tid2, VTT).status_code == 404                        # A 不能交 B 的
    c2, t2 = c, t
    assert _put(c2, t2["A"], tid, VTT).status_code == 200


def test_没授权的账号交结果_404_管理员不授权也不行(world):
    root, sub = world
    _open(root, sub)
    _grant(root, A)
    c, t = _api(root)
    tid = c.call("POST", "/api/v1/fetch/claim", token=t["A"]).get_json()["id"]
    assert _put(c, t["B"], tid, VTT).status_code == 404
    assert c.call("POST", f"/api/v1/fetch/{tid}/fail", token=t["B"], body={"reason": "x"}).status_code == 404


def test_租约到期_回open并计次数_试满三次记failed_别人这时能领(world):
    root, sub = world
    _open(root, sub)
    _grant(root, A)
    _grant(root, B)
    conn = _conn(root)
    a, b = _id(root, A), _id(root, B)
    first = fetch_tasks.claim(conn, a, now=1000)
    assert first["lease_until"] == 1000 + fetch_tasks.LEASE_SECONDS
    assert fetch_tasks.claim(conn, b, now=1100) is None                         # 租约没到期，B 领不到
    second = fetch_tasks.claim(conn, b, now=1000 + fetch_tasks.LEASE_SECONDS)   # 到期了：回 open，B 领到
    assert second["id"] == first["id"] and conn.execute("SELECT attempts, leased_by FROM fetch_tasks").fetchone()[:] == (1, b)
    with pytest.raises(fetch_tasks.NotFound):                                    # 任务现在是 B 租着的，A 交不了
        fetch_tasks.submit(conn, library.locate(str(root)), a, first["id"], video_id=VID, lang="en", data=VTT, now=2000)
    t = 1000 + 2 * fetch_tasks.LEASE_SECONDS
    assert fetch_tasks.claim(conn, a, now=t)["id"] == first["id"]               # 第 2 次到期回 open，A 领到
    assert fetch_tasks.claim(conn, b, now=t + fetch_tasks.LEASE_SECONDS) is None   # 第 3 次到期：记 failed，没有可领的
    row = conn.execute("SELECT status, attempts, error FROM fetch_tasks").fetchone()
    assert row["status"] == "failed" and "试满" in row["error"]
    conn.close()


def test_报告取不到_次数没满放回_满了failed(world):
    root, sub = world
    _open(root, sub)
    _grant(root, A)
    conn = _conn(root)
    a = _id(root, A)
    for i, want in enumerate(("open", "open", "failed")):
        task = fetch_tasks.claim(conn, a, now=1000 + i)
        assert task
        assert fetch_tasks.fail(conn, a, task["id"], "YouTube 又拦了", now=1000 + i) == want
    assert fetch_tasks.claim(conn, a, now=2000) is None
    conn.close()


def test_每人每天最多领DAILY_LIMIT个(world, monkeypatch):
    root, sub = world
    monkeypatch.setattr(fetch_tasks, "DAILY_LIMIT", 2)
    _open(root, sub, [f"vid0000000{i}" for i in range(5)])
    _grant(root, A)
    c, t = _api(root)
    assert [c.call("POST", "/api/v1/fetch/claim", token=t["A"]).status_code for _ in range(3)] == [200, 200, 429]


def test_订阅已经不在_任务取消_410_什么都没写(world):
    root, sub = world
    _open(root, sub)
    _grant(root, A)
    c, t = _api(root)
    tid = c.call("POST", "/api/v1/fetch/claim", token=t["A"]).get_json()["id"]
    public_subs.remove(library.locate(str(root)), sub["id"])
    assert _put(c, t["A"], tid, VTT).status_code == 410
    assert _tasks(root)[0]["status"] == "cancelled"


def test_收回权限_它租着的放回去_以后不能领(world):
    root, sub = world
    _open(root, sub)
    _grant(root, A)
    conn = _conn(root)
    a, admin_id = _id(root, A), _id(root, ADMIN)
    assert fetch_tasks.claim(conn, a, now=1000)
    with db.transaction(conn):
        assert fetch_tasks.revoke(conn, admin_id, a)
    assert conn.execute("SELECT status, leased_by FROM fetch_tasks").fetchone()[:] == ("open", None)
    with pytest.raises(fetch_tasks.NotGranted):
        fetch_tasks.claim(conn, a, now=1001)
    conn.close()


# ---------------------------------------------------------------- 和处理流程接起来

def test_整条路_被拦记任务_补取字幕_YouTube仍被拦时下一轮照样处理成功(world, net, youtube, monkeypatch):
    root, sub = world
    youtube.blocked = True
    g = install_guards(monkeypatch)
    rows = make_worker(root, asr=False).run_once()
    assert rows[0]["pending_fetch"] == 2 and g.hits == []
    tasks = _tasks(root)
    assert sorted(t["video_id"] for t in tasks) == ["vid00000001", "vid00000002"]
    _grant(root, A)
    c, t = _api(root)
    for _ in range(2):
        got = c.call("POST", "/api/v1/fetch/claim", token=t["A"]).get_json()
        assert _put(c, t["A"], got["id"], SRT, video_id=got["video_id"]).status_code == 200
    assert {x["status"] for x in _tasks(root)} == {"done"}
    rows = make_worker(root, asr=False).run_once()                         # YouTube 仍然拦着
    r = rows[0]
    assert (r["status"], r["processed"]) == ("ok", 2), ({k: r[k] for k in ("status", "found", "selected", "processed", "failed", "waiting", "pending_fetch", "error")}, [c[:2] for c in youtube.ydl_calls])
    assert len(note_files(sub["folder"])) == 2
    assert _tasks(root) and {x["status"] for x in _tasks(root)} == {"done"}   # 没有新任务


# ---------------------------------------------------------------- 管理后台

def test_后台_授权_收回_看任务数和提交人_写审计(world):
    root, sub = world
    _open(root, sub)
    b = login(Browser(console_app.create_app(str(root))), ADMIN)
    assert b.post("/fetch/grant", data={"csrf": b.csrf, "email": "nobody@example.com"}).status_code == 404
    assert b.post("/fetch/grant", data={"csrf": b.csrf, "email": A}).status_code == 303
    c, t = _api(root)
    tid = c.call("POST", "/api/v1/fetch/claim", token=t["A"]).get_json()["id"]
    assert _put(c, t["A"], tid, SRT).status_code == 200
    page = b.get("/fetch").get_data(as_text=True)
    assert A in page and VID in page and "done" in page
    assert b.post("/fetch/revoke", data={"csrf": b.csrf, "id": _id(root, A)}).status_code == 303
    conn = _conn(root)
    acts = [r["action"] for r in conn.execute("SELECT action FROM audit_log WHERE action LIKE 'fetch.%' ORDER BY id")]
    conn.close()
    assert acts == ["fetch.grant", "fetch.revoke"]


def test_缓存目录和语言_播客走subtitles_频道走sources_不认的语言拒收(world):
    root, sub = world
    assert fetch_tasks._cache_for({"kind": "podcast"}) == ("subtitles", ["en"])
    name, prefs = fetch_tasks._cache_for({"kind": "track"})
    assert name == "sources" and prefs == tracking.YOUTUBE_LANG_PREFS
    _open(root, sub)
    _grant(root, A)
    c, t = _api(root)
    tid = c.call("POST", "/api/v1/fetch/claim", token=t["A"]).get_json()["id"]
    r = _put(c, t["A"], tid, VTT, lang="fr")
    assert r.status_code == 400 and "语言" in r.get_json()["error"]["message"]
    assert _tasks(root)[0]["status"] == "leased"
    assert _put(c, t["A"], tid, VTT, lang="zh-Hans").status_code == 200
