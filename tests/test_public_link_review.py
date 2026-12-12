"""M8 审查后的补强：云端新版副本进废纸篓、实际字节数核对、临时文件清理、总时限和断开后停读。"""
from __future__ import annotations

import json
import os
import pathlib

import pytest

from core import public_client, public_link
from core.public_client import AccountClosing, LoginFailed, NetworkError, PublicClient, Response
from tests.public_link_support import URL, fast_hash, link, world  # noqa: F401
from tests.test_public_link_errors import servers  # noqa: F401

DOC = "Spark/信息/订阅一/20261105_文章一.md"
COPY = "Spark/信息/订阅一/20261105_文章一.云端新版.md"
MARKED = "# 文章一\n\n这是第一段，==里面有一句话==值得划线。\n"


def _cloud(link, rel) -> pathlib.Path:
    return pathlib.Path(link.world["lib"].vault_root) / rel


def _to_newer(link):
    link.follow("t1")
    link.connect()
    link.sync()
    link.local(DOC).write_text(MARKED, "utf-8")
    _cloud(link, DOC).write_text("# 文章一\n\n云端新正文。\n", "utf-8")
    link.sync()
    assert link.local(COPY).exists()


def _lying_tree(monkeypatch, edit):
    good = public_link.TRANSPORT

    def lie(method, url, headers, body, sink=None, max_bytes=1 << 30):
        r = good(method, url, headers, body, sink, max_bytes)
        if "/follows/tree" in url and r.status == 200:
            d = json.loads(r.body)
            for s in d["subscriptions"]:
                for f in s["files"]:
                    edit(f)
            r = Response(200, r.headers, json.dumps(d).encode())
        return r
    monkeypatch.setattr(public_link, "TRANSPORT", lie)
    monkeypatch.setitem(public_link._RT, "client", None)


# ---- 1 云端新版副本

def test_云端新版副本被用户改过_再覆盖前先进废纸篓(link):
    _to_newer(link)
    edited = "# 文章一\n\n==我在新版里划的==云端新正文。\n"
    link.local(COPY).write_text(edited, "utf-8")
    _cloud(link, DOC).write_text("# 文章一\n\n云端第三版。\n", "utf-8")
    link.sync()
    assert link.local(COPY).read_text("utf-8") == "# 文章一\n\n云端第三版。\n"
    assert any("云端新版" in n for n in link.trashed())
    kept = [p for p in link.trash.iterdir() if "云端新版" in p.name]
    assert kept[0].read_text("utf-8") == edited


def test_没有记录时_已有的云端新版副本不被覆盖(link):
    _to_newer(link)
    link.local(COPY).write_text("我的版本==划线==\n", "utf-8")
    st = link.state()
    st["files"].pop(DOC)
    (link.home / "public-link.json").write_text(json.dumps(st), "utf-8")
    _cloud(link, DOC).write_text("# 文章一\n\n云端第三版。\n", "utf-8")
    res = link.sync()
    assert link.local(COPY).read_text("utf-8") == "我的版本==划线==\n"
    assert res["summary"]["conflict"] == 1


# ---- 5 没有记录先判冲突

def test_没有记录的文件_即使有划线也不碰_不生成云端新版(link):
    link.follow("t1")
    link.connect()
    link.local(DOC).parent.mkdir(parents=True, exist_ok=True)
    link.local(DOC).write_text(MARKED, "utf-8")
    res = link.sync()
    assert res["summary"]["conflict"] == 1 and res["summary"]["newer"] == 0
    assert link.local(DOC).read_text("utf-8") == MARKED
    assert not link.local(COPY).exists()


# ---- 6 锁内重算目标

def test_锁内判断变成云端新版_写到副本_不碰原文(link, monkeypatch):
    link.follow("t1")
    link.connect()
    link.sync()
    original = link.local(DOC).read_text("utf-8")
    _cloud(link, DOC).write_text("# 文章一\n\n云端新正文。\n", "utf-8")
    calls = []
    real = public_link._Round._decide

    def decide(self, full, rec, sha, is_md):
        calls.append(1)
        return "overwrite" if len(calls) == 1 else "newer"
    monkeypatch.setattr(public_link._Round, "_decide", decide)
    link.sync()
    assert link.local(DOC).read_text("utf-8") == original
    assert link.local(COPY).read_text("utf-8") == "# 文章一\n\n云端新正文。\n"
    assert real  # noqa


# ---- 2 实际字节数

def test_清单size比实际小_不换_记错误(link, monkeypatch):
    link.follow("t1")
    link.connect()
    _lying_tree(monkeypatch, lambda f: f.update(size=1))
    res = link.sync()
    assert res["summary"]["errors"] >= 1 and res["summary"]["new"] == 0
    assert not link.local(DOC).exists()
    assert os.listdir(public_link.staging_dir()) == []
    assert link.state()["files"] == {}


def test_清单size比实际大_不换_记错误(link, monkeypatch):
    link.follow("t1")
    link.connect()
    _lying_tree(monkeypatch, lambda f: f.update(size=f["size"] + 5))
    res = link.sync()
    assert res["summary"]["errors"] >= 1 and res["summary"]["new"] == 0
    assert not link.local(DOC).exists()


def test_清单size谎报为0_也不能绕过一轮上限(link, monkeypatch):
    link.follow("p1", "t1")
    link.connect()
    _lying_tree(monkeypatch, lambda f: f.update(size=0))
    monkeypatch.setattr(public_link, "MAX_ROUND_BYTES", 1)
    res = link.sync()
    assert res["summary"]["new"] == 0 and res["summary"]["errors"] >= 1


# ---- 3 临时文件

@pytest.mark.parametrize("exc", [NetworkError("断了"), LoginFailed("x"), AccountClosing("x")])
def test_下载中途异常_临时文件先删再抛(link, monkeypatch, exc):
    link.follow("t1")
    link.connect()
    good = public_link.TRANSPORT

    def drop(method, url, headers, body, sink=None, max_bytes=1 << 30):
        if sink:
            open(sink, "wb").write(b"x" * 1000)
            raise exc
        return good(method, url, headers, body, sink, max_bytes)
    monkeypatch.setattr(public_link, "TRANSPORT", drop)
    monkeypatch.setitem(public_link._RT, "client", None)
    link.sync()
    assert os.listdir(public_link.staging_dir()) == []


def test_连接时清空临时目录(link):
    os.makedirs(public_link.staging_dir(), exist_ok=True)
    stale = os.path.join(public_link.staging_dir(), "旧的")
    open(stale, "wb").write(b"x")
    link.connect()
    assert not os.path.exists(stale)


def test_服务启动时清空临时目录(link, monkeypatch):
    link.follow("t1")
    link.connect()
    os.makedirs(public_link.staging_dir(), exist_ok=True)
    stale = os.path.join(public_link.staging_dir(), "旧的")
    open(stale, "wb").write(b"x")

    class T:
        def __init__(self, *a, **k): pass
        def start(self): pass
        def is_alive(self): return False
    monkeypatch.setattr(public_link.threading, "Thread", T)
    monkeypatch.setitem(public_link._RT, "thread", None)
    real_start = _REAL_START
    assert real_start() is True
    assert not os.path.exists(stale)
    monkeypatch.setitem(public_link._RT, "thread", None)


_REAL_START = public_link.start


# ---- 4 总时限与断开后停读

def test_真实HTTP_下载总时限_慢慢滴的响应被放弃(servers, monkeypatch, tmp_path):
    Main, _, port, _ = servers
    Main.mode = "trickle"
    monkeypatch.setattr(public_client, "DOWNLOAD_TIMEOUT", 0.5)
    c = PublicClient(f"http://127.0.0.1:{port}", "a@example.com", lambda: "pw")
    c._token = "t"
    with pytest.raises(NetworkError):
        c.download("Spark/x.md", str(tmp_path / "out"), 1000)


def test_真实HTTP_普通请求总时限(servers, monkeypatch):
    Main, _, port, _ = servers
    Main.mode = "trickle"
    monkeypatch.setattr(public_client, "TOTAL_TIMEOUT", 0.5)
    c = PublicClient(f"http://127.0.0.1:{port}", "a@example.com", lambda: "pw")
    c._token = "t"
    with pytest.raises(NetworkError):
        c.tree()


def test_真实HTTP_断开后下载循环马上停(servers, monkeypatch, tmp_path):
    Main, _, port, _ = servers
    Main.mode = "trickle"
    monkeypatch.setattr(public_client, "STOP_CHECK", lambda: True)
    c = PublicClient(f"http://127.0.0.1:{port}", "a@example.com", lambda: "pw")
    c._token = "t"
    import time
    t0 = time.monotonic()
    with pytest.raises(NetworkError):
        c.download("Spark/x.md", str(tmp_path / "out"), 1000)
    assert time.monotonic() - t0 < 2


def test_轮次里断开_停读钩子返回真(link):
    link.follow("t1")
    link.connect()
    assert public_link._stop_requested() is False
    public_link._RT["active"] = public_link._RT["gen"]
    try:
        assert public_link._stop_requested() is False
        public_link._RT["gen"] += 1
        assert public_link._stop_requested() is True
    finally:
        public_link._RT["active"] = None
