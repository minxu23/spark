"""云端第 2 步第 5 批：worker 执行管理请求、对账、心跳（docs/云端第2步方案.md 4.5 节、7.2 节第 5 批、8.1 第 6 条）。

数据根目录都在 tmp_path。不联网：订阅源、模型换成假的（tests/test_cloud_processing 的 net），
主机名解析换成替身（urlguard.resolve），不碰 ~/.spark。
"""

from __future__ import annotations

import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
import textwrap
import time

import pytest

from cloud import db
from cloud.__main__ import main
from cloud.accounts import follows, store
from cloud.db import transaction
from cloud.public import admin_requests, catalog, library
from cloud.public import subscriptions as public_subs
from cloud.worker import jobs, scheduler, urlguard
from cloud.worker import requests as admin_work
from tests.test_cloud_processing import offline_child_env
from tests.test_cloud_processing import (ENV, FEED_URL, MODEL_KEY, _items, _rss, install_guards,  # noqa: F401
                                         make_worker, net, note_files)

ROOT = pathlib.Path(__file__).resolve().parent.parent
PUBLIC_IP = "93.184.216.34"
POD_URL = "https://pod.example.com/rss"


class Resolver:
    """主机名解析的替身：按主机名给地址，没登记的给一个公网地址。记下每次调用。"""

    def __init__(self):
        self.answers: dict[str, list[str]] = {}
        self.calls: list[tuple[str, int]] = []

    def __call__(self, host, port):
        self.calls.append((host, port))
        ans = self.answers.get(host, [PUBLIC_IP])
        if isinstance(ans, Exception):
            raise ans
        return list(ans)


@pytest.fixture
def resolver(monkeypatch):
    r = Resolver()
    monkeypatch.setattr(urlguard, "resolve", r)
    return r


@pytest.fixture
def root(tmp_path):
    d = tmp_path / "cloud-data"
    d.mkdir()
    library.ensure(library.locate(str(d)))
    return d


def _conn(root):
    return db.open_db(str(root))


def _account(root, email="admin@example.com", role="admin") -> str:
    conn = _conn(root)
    try:
        with transaction(conn):
            return store.insert(conn, email, "not-a-real-hash", role=role)
    finally:
        conn.close()


def _submit(root, action, payload, by) -> str:
    conn = _conn(root)
    try:
        return admin_requests.submit(conn, action, payload, by)
    finally:
        conn.close()


def _req(root, req_id) -> dict:
    conn = _conn(root)
    try:
        return admin_requests.get(conn, req_id)
    finally:
        conn.close()


def _catalog(root, sub_id):
    conn = _conn(root)
    try:
        return catalog.get(conn, sub_id)
    finally:
        conn.close()


def _subs(root) -> list[dict]:
    return public_subs.list_all(library.locate(str(root)))


def _add_direct(root, url=FEED_URL, name="测试资讯", kind="track") -> dict:
    return public_subs.add(library.locate(str(root)), url=url, name=name, kind=kind, source_type="rss")


# ---------------------------------------------------------------- 链接核对（8.1 第 6 条）

@pytest.mark.parametrize("addr", [
    "169.254.169.254",          # 元数据
    "fd00:ec2::254",            # 另一种元数据（IPv6 内网段）
    "127.0.0.1", "::1", "0.0.0.0", "::",
    "10.1.2.3", "172.16.0.1", "192.168.1.1", "100.64.0.1", "fd12::1",
    "fe80::1", "fe80::1%en0",
    "224.0.0.1", "ff02::1", "240.0.0.1", "255.255.255.255",
    "::ffff:127.0.0.1", "::ffff:169.254.169.254",
    "64:ff9b::a9fe:a9fe",       # NAT64 里夹着 169.254.169.254
    "2002:7f00:1::",            # 6to4 里夹着 127.0.0.1
    "::10.0.0.1",               # 老式的 IPv4 兼容写法
    "not-an-ip",
])
def test_链接_解析到本机内网元数据_拒(resolver, addr):
    resolver.answers["feed.example.com"] = [addr]
    with pytest.raises(urlguard.BlockedURL, match="不连|解析"):
        urlguard.check("https://feed.example.com/rss")
    assert resolver.calls == [("feed.example.com", 443)]


def test_链接_解析结果里有一个不合规_整条拒(resolver):
    resolver.answers["feed.example.com"] = [PUBLIC_IP, "10.0.0.8"]
    with pytest.raises(urlguard.BlockedURL):
        urlguard.check("https://feed.example.com/rss")


@pytest.mark.parametrize("ans", [[], socket.gaierror(8, "nodename nor servname provided"), UnicodeError("idna")])
def test_链接_解析不了或结果为空_拒(resolver, ans):
    resolver.answers["feed.example.com"] = ans
    with pytest.raises(urlguard.BlockedURL, match="解析不了"):
        urlguard.check("http://feed.example.com/rss")


@pytest.mark.parametrize("url", [
    "ftp://feed.example.com/rss", "file:///etc/passwd", "gopher://feed.example.com/", "javascript:alert(1)",
    "https://u:p@feed.example.com/rss", "https://feed.example.com/a b", "", "https:///nohost",
    "http://localhost/feed", "http://LOCALHOST./feed", "http://metadata.google.internal/computeMetadata/v1/",
    "http://nas.local/rss", "http://router.lan/", "http://x.home.arpa/", "https://feed.example.com:99999/",
    "https://straße.example.com/rss", "https://例子.example.com/rss",
])
def test_链接_写法或名字不合规_不解析就拒(resolver, url):
    with pytest.raises(urlguard.BlockedURL):
        urlguard.check(url)
    assert resolver.calls == []


@pytest.mark.parametrize("ans", [[PUBLIC_IP], ["2606:4700:4700::1111"], [PUBLIC_IP, "2606:4700:4700::1111"]])
def test_链接_公网地址_放行(resolver, ans):
    resolver.answers["feed.example.com"] = ans
    assert urlguard.check(" https://Feed.Example.com:8443/rss ") == "https://Feed.Example.com:8443/rss"
    assert resolver.calls == [("feed.example.com", 8443)]


@pytest.mark.parametrize("url", ["http://127.1/", "http://0x7f.1/", "http://2130706433/", "http://[::1]/",
                                 "http://169.254.169.254/latest/meta-data/"])
def test_链接_IP写法和简写_经系统解析器换成真地址再判(monkeypatch, url):
    """默认的 resolve 走 socket.getaddrinfo。替身按系统解析器的行为把简写换成 127.0.0.1（不真的解析）。"""
    seen = []

    def fake_getaddrinfo(host, port, *a, **k):
        seen.append(host)
        addr = "169.254.169.254" if host.startswith("169.") else ("::1" if ":" in host else "127.0.0.1")
        fam = socket.AF_INET6 if ":" in addr else socket.AF_INET
        return [(fam, socket.SOCK_STREAM, 6, "", (addr, port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(urlguard.BlockedURL, match="不连"):
        urlguard.check(url)
    assert len(seen) == 1


# ---------------------------------------------------------------- 请求表的存取

def test_提交_写法不对的请求进不了表(root):
    by = _account(root)
    conn = _conn(root)
    try:
        bad = [
            ("sub_delete", {"sub_id": "x"}),
            ("sub_add", {"url": "ftp://x.example.com/", "kind": "track"}),
            ("sub_add", {"url": "https://x.example.com/", "kind": "video"}),
            ("sub_add", {"url": "https://x.example.com/", "kind": "track", "api_key": "k"}),
            ("sub_add", {"url": "https://x.example.com/" + "a" * 3000, "kind": "track"}),
            ("sub_add", {"url": "https://x.example.com/", "kind": "track", "name": "a\x00b"}),
            ("sub_remove", {}),
            ("sub_remove", {"sub_id": 3}),
            ("sub_auto_check", {"sub_id": "x", "auto_check": "false"}),
            ("sub_check", ["x"]),
        ]
        for action, payload in bad:
            with pytest.raises(admin_requests.RequestError):
                admin_requests.submit(conn, action, payload, by)
        assert admin_requests.recent(conn) == []
    finally:
        conn.close()


def test_一条请求只会被拿走一次_收尾只认在执行的(root):
    by = _account(root)
    conn = _conn(root)
    try:
        a = admin_requests.submit(conn, "sub_remove", {"sub_id": "a"}, by, now=100)
        b = admin_requests.submit(conn, "sub_remove", {"sub_id": "b"}, by, now=200)
        assert admin_requests.open_count(conn) == 2
        assert admin_requests.claim_next(conn)["id"] == a
        assert admin_requests.claim_next(conn)["id"] == b
        assert admin_requests.claim_next(conn) is None
        admin_requests.finish(conn, a, ok=True, result="好了")
        with pytest.raises(LookupError):
            admin_requests.finish(conn, a, ok=False, result="再写一次")
        assert admin_requests.get(conn, a)["result"] == "好了"
        assert admin_requests.fail_stale(conn) == 1
        row = admin_requests.get(conn, b)
        assert row["status"] == "failed" and "没有重试" in row["result"]
        assert admin_requests.open_count(conn) == 0
    finally:
        conn.close()


# ---------------------------------------------------------------- 四种请求

def test_加订阅_名字和种类给全_不联网就加上_目录跟上(root, net, resolver):
    by = _account(root)
    rid = _submit(root, "sub_add", {"url": FEED_URL, "kind": "info", "name": "测试资讯", "source_type": "rss"}, by)
    w = make_worker(root)
    assert w.poll_requests() == 1
    row = _req(root, rid)
    assert row["status"] == "done" and "已加" in row["result"] and row["finished_at"]
    assert net.requests == []
    [sub] = _subs(root)
    assert (sub["url"], sub["kind"], sub["name"]) == (FEED_URL, "track", "测试资讯")
    assert _catalog(root, sub["id"])["status"] == "active"
    assert resolver.calls == [("news.example.com", 443)]


def test_加订阅_没给名字_核对过链接再探(root, net, resolver):
    by = _account(root)
    net.feeds[POD_URL] = _rss("探到的播客", _items("单集", "pod.example.com", 2))
    rid = _submit(root, "sub_add", {"url": POD_URL, "kind": "podcast"}, by)
    make_worker(root).poll_requests()
    assert _req(root, rid)["status"] == "done"
    [sub] = _subs(root)
    assert (sub["name"], sub["kind"], sub["source_type"]) == ("探到的播客", "podcast", "rss")
    assert resolver.calls and net.requests


def test_加订阅_链接指向元数据地址_联网之前就拒(root, net, resolver):
    by = _account(root)
    resolver.answers["evil.example.com"] = ["169.254.169.254"]
    rid = _submit(root, "sub_add", {"url": "http://evil.example.com/latest/meta-data/", "kind": "track"}, by)
    make_worker(root).poll_requests()
    row = _req(root, rid)
    assert row["status"] == "failed" and "没有联网" in row["result"]
    assert net.requests == []
    assert _subs(root) == []


def test_加订阅_已有同一个链接_不联网就拒(root, net, resolver):
    by = _account(root)
    _add_direct(root)
    rid = _submit(root, "sub_add", {"url": FEED_URL, "kind": "track"}, by)
    make_worker(root).poll_requests()
    row = _req(root, rid)
    assert row["status"] == "failed" and "已经订阅过了" in row["result"]
    assert net.requests == [] and len(_subs(root)) == 1


def test_拿掉订阅_文件还在_目录标removed_关注行还在(root, net, resolver):
    by = _account(root)
    user = _account(root, "user@example.com", "user")
    sub = _add_direct(root)
    note = pathlib.Path(sub["folder"]) / "一篇旧笔记.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("旧内容", "utf-8")
    w = make_worker(root)
    w.poll_requests()   # 没有请求：只写心跳
    conn = _conn(root)
    try:
        catalog.reconcile(conn, str(root))
        assert follows.follow(conn, user, sub["id"])
    finally:
        conn.close()
    rid = _submit(root, "sub_remove", {"sub_id": sub["id"][:8]}, by)   # 前缀不认
    w.poll_requests()
    assert _req(root, rid)["status"] == "failed" and len(_subs(root)) == 1
    rid = _submit(root, "sub_remove", {"sub_id": sub["id"]}, by)
    w.poll_requests()
    row = _req(root, rid)
    assert row["status"] == "done" and "笔记留着" in row["result"]
    assert _subs(root) == []
    assert note.read_text("utf-8") == "旧内容"
    assert _catalog(root, sub["id"])["status"] == "removed"
    conn = _conn(root)
    try:
        assert follows.following(conn, user) == [sub["id"]]
    finally:
        conn.close()
    assert net.requests == [] and resolver.calls == []


def test_立刻检查_核对链接后检查并处理_记一条admin任务(root, net, resolver, monkeypatch):
    by = _account(root)
    net.feeds[FEED_URL] = _rss("测试资讯", _items("资讯条目", "news.example.com", 2))
    sub = _add_direct(root)
    rid = _submit(root, "sub_check", {"sub_id": sub["id"]}, by)
    g = install_guards(monkeypatch)
    make_worker(root).poll_requests()
    assert g.hits == [] and g.spawned == []
    row = _req(root, rid)
    assert row["status"] == "done" and "成功 2" in row["result"]
    conn = _conn(root)
    try:
        [job] = jobs.recent(conn)
    finally:
        conn.close()
    assert (job["trigger"], job["status"], job["processed"]) == ("admin", "ok", 2)
    assert len(note_files(sub["folder"])) == 2
    assert MODEL_KEY not in row["result"]


def test_立刻检查_订阅的链接现在解析到内网_不检查(root, net, resolver):
    by = _account(root)
    sub = _add_direct(root)
    resolver.answers["news.example.com"] = ["10.0.0.7"]
    rid = _submit(root, "sub_check", {"sub_id": sub["id"]}, by)
    make_worker(root).poll_requests()
    row = _req(root, rid)
    assert row["status"] == "failed" and "没有联网" in row["result"]
    assert net.requests == []


def test_暂停自动检查_下一轮不检查它(root, net, resolver):
    by = _account(root)
    sub = _add_direct(root)
    rid = _submit(root, "sub_auto_check", {"sub_id": sub["id"], "auto_check": False}, by)
    w = make_worker(root)
    assert w.run_once() == []          # 请求在这一轮开头执行，检查订阅时已经暂停
    assert _req(root, rid)["status"] == "done" and "暂停" in _req(root, rid)["result"]
    assert _subs(root)[0]["auto_check"] is False
    assert net.requests == []
    rid = _submit(root, "sub_auto_check", {"sub_id": "0" * 32, "auto_check": True}, by)
    w.poll_requests()
    assert _req(root, rid)["status"] == "failed"


def test_提交的人被降级_请求不执行(root, net, resolver):
    by = _account(root)
    rid = _submit(root, "sub_add", {"url": FEED_URL, "kind": "track", "name": "a", "source_type": "rss"}, by)
    conn = _conn(root)
    try:
        store.set_role(conn, "admin@example.com", "user")
    finally:
        conn.close()
    make_worker(root).poll_requests()
    row = _req(root, rid)
    assert row["status"] == "failed" and "不是在用的管理员" in row["result"]
    assert _subs(root) == [] and resolver.calls == []


def test_失败的请求不重试_一条只执行一次_错误里没有钥匙(root, net, resolver, monkeypatch):
    by = _account(root)
    calls = []

    class FakeSeam:
        @staticmethod
        def discover(url):
            calls.append(url)
            raise RuntimeError(f"对方回了 500，带着 {MODEL_KEY}")

    monkeypatch.setattr(admin_work, "_seam", lambda: FakeSeam)
    rid = _submit(root, "sub_add", {"url": POD_URL, "kind": "podcast"}, by)
    other = _submit(root, "sub_remove", {"sub_id": "nope"}, by)
    w = make_worker(root)
    for _ in range(3):
        w.poll_requests()
    w.run_once()
    assert calls == [POD_URL]
    row = _req(root, rid)
    assert row["status"] == "failed" and "RuntimeError" in row["result"] and MODEL_KEY not in row["result"]
    assert _req(root, other)["status"] == "failed"   # 前一条出错不影响后一条


# ---------------------------------------------------------------- 被杀在中间

def test_执行中崩掉_列表是完整的_再拿锁时记成failed(root, net, resolver, monkeypatch):
    """写 subscriptions.json 换文件的那一刻进程没了（用 SystemExit 模拟）：列表还是原来那份，
    没有临时文件；请求留在 running，下一次拿到处理锁时改成 failed，原因写明。"""
    by = _account(root)
    first = _add_direct(root, url="https://a.example.com/rss", name="已有的")
    before = pathlib.Path(library.locate(str(root)).subscriptions_path).read_bytes()
    rid = _submit(root, "sub_add", {"url": FEED_URL, "kind": "track", "name": "新的", "source_type": "rss"}, by)
    real_replace = os.replace

    def dying_replace(src, dst, *a, **k):
        if str(dst).endswith("subscriptions.json"):
            raise SystemExit("被杀")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", dying_replace)
    with pytest.raises(SystemExit):
        make_worker(root).poll_requests()
    monkeypatch.setattr(os, "replace", real_replace)
    assert _req(root, rid)["status"] == "running"
    path = pathlib.Path(library.locate(str(root)).subscriptions_path)
    assert path.read_bytes() == before
    assert [s["id"] for s in json.loads(before)] == [first["id"]]
    assert [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")] == []
    make_worker(root).poll_requests()
    row = _req(root, rid)
    assert row["status"] == "failed" and "没有重试" in row["result"] and "部分生效" in row["result"]
    assert [s["id"] for s in _subs(root)] == [first["id"]]


def test_worker被SIGKILL在执行中间_重启后请求记成failed(root, tmp_path):
    by = _account(root)
    rid = _submit(root, "sub_add", {"url": POD_URL, "kind": "podcast"}, by)
    marker = tmp_path / "discovering"
    script = textwrap.dedent(f"""
        import pathlib, time
        from cloud.worker import requests as rq, urlguard
        from tests.test_cloud_processing import make_worker
        urlguard.resolve = lambda host, port: [{PUBLIC_IP!r}]
        class S:
            @staticmethod
            def discover(url):
                pathlib.Path({str(marker)!r}).write_text("x")
                time.sleep(600)
        rq._seam = lambda: S
        make_worker({str(root)!r}).poll_requests()
    """)
    env = {k: v for k, v in os.environ.items() if not k.startswith("SPARK_")}
    env["SPARK_NO_BROWSER"] = "1"
    env = offline_child_env(env)
    proc = subprocess.Popen([sys.executable, "-c", script], cwd=str(ROOT), env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.time() + 60
        while time.time() < deadline and not marker.exists() and proc.poll() is None:
            time.sleep(0.05)
        assert marker.exists(), proc.communicate(timeout=10)
        assert _req(root, rid)["status"] == "running"
        proc.kill()
        proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    w = make_worker(root)
    w.run_once()
    row = _req(root, rid)
    assert row["status"] == "failed" and "没有重试" in row["result"]
    assert _subs(root) == []


# ---------------------------------------------------------------- 对账、心跳、等待

def test_每轮开头对账_心跳写进worker_state(root, net, resolver):
    sub = _add_direct(root)
    w = make_worker(root)
    w.run_once()
    assert _catalog(root, sub["id"])["status"] == "active"
    conn = _conn(root)
    try:
        st = admin_requests.worker_state(conn)
        assert {"heartbeat", "round_started", "round_finished"} <= set(st)
        assert st["heartbeat"]["value"] == str(os.getpid())
        assert st["round_started"]["at"] <= st["round_finished"]["at"]
        conn.execute("UPDATE worker_state SET at = 1 WHERE key = 'heartbeat'")
    finally:
        conn.close()
    w.poll_requests()
    conn = _conn(root)
    try:
        assert admin_requests.worker_state(conn)["heartbeat"]["at"] > 1
    finally:
        conn.close()


def test_两轮之间每30秒醒一次_有请求就执行(root, net, resolver):
    by = _account(root)
    w = make_worker(root)   # check_interval 60
    waits = []
    rid = None

    def sleep(secs):
        nonlocal rid
        waits.append(secs)
        if len(waits) == 1:   # 第一轮跑完、开始等的时候，后台交来一条请求
            rid = _submit(root, "sub_add", {"url": FEED_URL, "kind": "track", "name": "a", "source_type": "rss"}, by)
            return False
        return True

    assert w.run_forever(sleep=sleep) == 0
    assert waits and all(s <= scheduler.POLL_SECONDS for s in waits) and len(waits) == 2
    assert _req(root, rid)["status"] == "done"
    assert len(_subs(root)) == 1


def test_一轮开头执行请求时库出错_请求留着_这一轮照常检查订阅(root, net, resolver, monkeypatch):
    import sqlite3
    by = _account(root)
    rid = _submit(root, "sub_remove", {"sub_id": "x"}, by)
    net.feeds[FEED_URL] = _rss("测试资讯", _items("资讯条目", "news.example.com", 1))
    _add_direct(root)

    def locked(conn):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(admin_requests, "claim_next", locked)
    assert len(make_worker(root).run_once()) == 1
    assert _req(root, rid)["status"] == "pending"


def test_两轮之间_处理锁被占_请求留到下次(root, net, resolver):
    by = _account(root)
    rid = _submit(root, "sub_remove", {"sub_id": "x"}, by)
    w = make_worker(root)
    with scheduler.processing_lock(library.locate(str(root))):
        assert w.poll_requests() == 0
    assert _req(root, rid)["status"] == "pending"
    assert w.poll_requests() == 1


def test_等待期间收到SIGTERM_30秒内退出(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("SPARK_")}
    env.update(ENV, SPARK_NO_BROWSER="1", SPARK_CLOUD_DATA=str(root), SPARK_CLOUD_MODEL="m",
               SPARK_CLOUD_CHECK_INTERVAL="3600")
    env = offline_child_env(env)
    proc = subprocess.Popen([sys.executable, str(ROOT / "bin" / "spark-cloud"), "worker"], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.time() + 60
        finished = False
        while time.time() < deadline and not finished and proc.poll() is None:
            time.sleep(0.1)
            if (root / "db" / "spark.sqlite3").exists():
                try:
                    conn = db.connect(db.db_path(str(root)))
                    try:
                        finished = "round_finished" in {r[0] for r in conn.execute("SELECT key FROM worker_state")}
                    finally:
                        conn.close()
                except Exception:  # noqa: BLE001  库还在迁移：下一次再看
                    pass
        assert finished, "第一轮没跑完"
        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=30)
        elapsed = time.monotonic() - t0
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 0, err
    assert elapsed < 30
    assert "已退出" in err and MODEL_KEY not in out + err


# ---------------------------------------------------------------- 主机上的命令

def test_admin_sub_add_remove_跑完对账(root, capsys, net):
    base = ["admin", "--data-root", str(root)]
    assert main(base + ["sub", "add", FEED_URL, "--kind", "track", "--name", "测试资讯", "--source-type", "rss"],
                env={}) == 0
    [sub] = _subs(root)
    assert _catalog(root, sub["id"])["status"] == "active"
    assert main(base + ["sub", "remove", sub["id"]], env={}) == 0
    assert _catalog(root, sub["id"])["status"] == "removed"
    assert "没对上账" not in capsys.readouterr().err
