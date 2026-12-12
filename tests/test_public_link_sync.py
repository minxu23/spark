"""M8 个人版连接：下行（docs/云端规格/v0.8-个人版连接.md 第四节第 2 条）。端到端：真的云端 Flask app + 个人版客户端。"""
from __future__ import annotations

import os
import pathlib

import pytest

from core import public_link, vault_media
from tests.public_link_support import URL, fast_hash, link, world  # noqa: F401

DOC = "Spark/信息/订阅一/20261105_文章一.md"


def _tree_files(link, token=None):
    out = link.c.json("GET", "/api/v1/follows/tree", token or link.world["ta"])
    return [f for s in out["subscriptions"] for f in s["files"]]


def _cloud(link, rel) -> pathlib.Path:
    return pathlib.Path(link.world["lib"].vault_root) / rel


def test_首次下载_文件都落进笔记库_sha一致(link):
    link.follow("p1", "t1")
    link.connect()
    res = link.sync()
    assert res["ok"], res
    files = _tree_files(link)
    assert files and res["summary"]["new"] == len(files)
    for f in files:
        local = link.local(f["path"])
        assert local.is_file()
        assert vault_media.blob_sha_file(str(local)) == f["sha"]
    st = link.state()
    assert set(st["files"]) == {f["path"] for f in files}
    assert st["last"]["ok"] is True


def test_第二次没变化_不再下载(link):
    link.follow("p1")
    link.connect()
    link.sync()
    link.log.clear()
    res = link.sync()
    assert res["ok"] and res["summary"]["new"] == 0 and res["summary"]["same"] > 0
    assert link.requests_to("/public/file") == []


def test_云端文件更新_没改过的直接覆盖_不进废纸篓(link):
    link.follow("t1")
    link.connect()
    link.sync()
    doc = _cloud(link, DOC)
    doc.write_text("# 文章一\n\n云端改了的正文。\n", "utf-8")
    res = link.sync()
    assert res["summary"]["updated"] == 1 and res["summary"]["trashed"] == 0
    assert link.local(DOC).read_text("utf-8") == "# 文章一\n\n云端改了的正文。\n"
    assert link.trashed() == []


def test_本地改过的_先进废纸篓再覆盖(link):
    link.follow("t1")
    link.connect()
    link.sync()
    link.local(DOC).write_text("# 文章一\n\n我自己改过的。\n", "utf-8")          # 没有划线：不是笔记
    _cloud(link, DOC).write_text("# 文章一\n\n云端新正文。\n", "utf-8")
    res = link.sync()
    assert res["summary"]["trashed"] == 1 and res["summary"]["updated"] == 1
    assert link.local(DOC).read_text("utf-8") == "# 文章一\n\n云端新正文。\n"
    assert link.trashed() == ["20261105_文章一.md"]
    assert (link.trash / "20261105_文章一.md").read_text("utf-8") == "# 文章一\n\n我自己改过的。\n"


def test_有划线的_不覆盖正文_另存云端新版(link):
    link.follow("t1")
    link.connect()
    link.sync()
    marked = "# 文章一\n\n这是第一段，==里面有一句话==值得划线。\n"
    link.local(DOC).write_text(marked, "utf-8")
    _cloud(link, DOC).write_text("# 文章一\n\n云端新正文。\n", "utf-8")
    res = link.sync()
    assert res["summary"]["newer"] == 1 and res["summary"]["trashed"] == 0
    assert link.local(DOC).read_text("utf-8") == marked
    copy = link.local("Spark/信息/订阅一/20261105_文章一.云端新版.md")
    assert copy.read_text("utf-8") == "# 文章一\n\n云端新正文。\n"
    assert link.state()["files"][DOC]["newer"] is True
    assert link.trashed() == []
    # 再同步一次：副本已是最新，不重复下载
    link.log.clear()
    link.sync()
    assert link.requests_to("/public/file") == []
    # 云端又改了：覆盖那个副本，不新建第二个
    _cloud(link, DOC).write_text("# 文章一\n\n云端第三版。\n", "utf-8")
    link.sync()
    assert copy.read_text("utf-8") == "# 文章一\n\n云端第三版。\n"
    assert sorted(p.name for p in copy.parent.iterdir() if "云端新版" in p.name) == [copy.name]


def test_批注和读后感也算笔记(link):
    link.follow("t1")
    link.connect()
    link.sync()
    link.local(DOC).write_text("# 文章一\n\n正文。\n\n## 读后感\n\n我的想法。\n", "utf-8")
    _cloud(link, DOC).write_text("# 文章一\n\n云端新正文。\n", "utf-8")
    assert link.sync()["summary"]["newer"] == 1


def test_二进制文件只增不覆盖(link):
    link.follow("t1")
    img_dir = _cloud(link, "Spark/信息/订阅一/attachments")
    img_dir.mkdir(parents=True, exist_ok=True)
    (img_dir / "a.png").write_bytes(b"\x89PNG-cloud-v1")
    link.connect()
    link.sync()
    local = link.local("Spark/信息/订阅一/attachments/a.png")
    assert local.read_bytes() == b"\x89PNG-cloud-v1"
    (img_dir / "a.png").write_bytes(b"\x89PNG-cloud-v2-changed")
    res = link.sync()
    assert local.read_bytes() == b"\x89PNG-cloud-v1"            # 已存在：不覆盖
    assert res["summary"]["kept"] == 1 and link.trashed() == []
    # 本地没有的二进制文件照常下载
    local.unlink()
    link.sync()
    assert local.read_bytes() == b"\x89PNG-cloud-v2-changed"


def test_服务器上没有了的文件_本地不删_只去掉记录(link):
    link.follow("t1")
    link.connect()
    link.sync()
    assert DOC in link.state()["files"]
    _cloud(link, DOC).unlink()
    res = link.sync()
    assert res["ok"]
    assert link.local(DOC).is_file()
    assert DOC not in link.state()["files"]


def test_本地有同名文件但没有记录_不碰(link):
    link.follow("t1")
    p = link.local(DOC)
    p.parent.mkdir(parents=True)
    p.write_text("这是我自己的文件，不是云端下载的。\n", "utf-8")
    link.connect()
    res = link.sync()
    assert res["summary"]["conflict"] == 1
    assert p.read_text("utf-8") == "这是我自己的文件，不是云端下载的。\n"
    assert link.trashed() == []


def test_sha不一致_不替换_记错误_下轮重试(link, monkeypatch):
    link.follow("t1")
    link.connect()
    real = link.__class__
    good = public_link.TRANSPORT

    def bad(method, url, headers, body, sink=None, max_bytes=1 << 30):
        r = good(method, url, headers, body, sink, max_bytes)
        if sink and r.status == 200:
            with open(sink, "ab") as f:
                f.write(b"tampered")
        return r
    monkeypatch.setattr(public_link, "TRANSPORT", bad)
    public_link._RT["client"] = None
    res = link.sync()
    assert res["summary"]["new"] == 0 and res["summary"]["errors"] >= 1
    assert not link.local(DOC).exists()
    assert DOC not in link.state()["files"]
    assert not any(p.name.endswith(".tmp") for p in link.spark.rglob("*"))
    assert os.listdir(public_link.staging_dir()) == []                 # 临时文件清掉了
    # 下一轮传输正常：补上
    monkeypatch.setattr(public_link, "TRANSPORT", good)
    public_link._RT["client"] = None
    assert link.sync()["summary"]["new"] >= 1 and link.local(DOC).is_file()


def test_清单项的sha不是40位十六进制_记错误(link, monkeypatch):
    link.follow("t1")
    link.connect()
    client = public_link._client_for(public_link.config())
    real_tree = client.tree

    def bad_tree():
        t = real_tree()
        for s in t["subscriptions"]:
            for f in s["files"]:
                f["sha"] = "xyz"
        return t
    monkeypatch.setattr(client, "tree", bad_tree)
    res = link.sync()
    assert res["summary"]["new"] == 0 and res["summary"]["errors"] >= 1


EVIL = ["../evil.md", "/abs/evil.md", "Spark/../../evil.md", "Spark/信息/.hidden/x.md", "Spark\\x.md",
        "Other/x.md", "Spark", "Spark/a//b.md", "Spark/信息/订阅一/\x00x.md", "~/x.md", "C:/x.md"]


@pytest.mark.parametrize("evil", EVIL)
def test_路径穿越被拒绝(link, monkeypatch, evil, tmp_path):
    link.follow("t1")
    link.connect()
    client = public_link._client_for(public_link.config())
    real_tree = client.tree

    def evil_tree():
        t = real_tree()
        f = dict(t["subscriptions"][0]["files"][0])
        f["path"] = evil
        t["subscriptions"][0]["files"].append(f)
        return t
    monkeypatch.setattr(client, "tree", evil_tree)
    res = link.sync()
    assert res["summary"]["errors"] == 1
    # 笔记库外、库里别的位置都没有被写
    assert not (tmp_path / "evil.md").exists() and not (link.vault / "evil.md").exists()
    assert not any(p.name == "evil.md" for p in tmp_path.rglob("*"))
    assert [r for r in link.requests_to("/public/file") if "evil" in r[1] or "abs" in r[1]] == []


def test_符号链接的目录被拒绝(link, monkeypatch, tmp_path):
    link.follow("t1")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (link.spark / "信息").symlink_to(outside, target_is_directory=True)
    link.connect()
    res = link.sync()
    assert res["summary"]["errors"] >= 1 and res["summary"]["new"] == 0
    assert list(outside.iterdir()) == []


def test_符号链接的目标文件被拒绝(link, tmp_path):
    link.follow("t1")
    secret = tmp_path / "secret.md"
    secret.write_text("原来的内容", "utf-8")
    p = link.local(DOC)
    p.parent.mkdir(parents=True)
    p.symlink_to(secret)
    link.connect()
    res = link.sync()
    assert res["summary"]["errors"] >= 1
    assert secret.read_text("utf-8") == "原来的内容"


def test_单文件超过上限_不下载(link, monkeypatch):
    link.follow("t1")
    monkeypatch.setattr(public_link, "MAX_FILE_BYTES", 10)
    link.connect()
    res = link.sync()
    assert res["summary"]["new"] == 0 and res["summary"]["errors"] >= 1
    assert link.requests_to("/public/file") == []


def test_一轮总量上限_没下完的下轮接着下(link, monkeypatch):
    link.follow("p1")
    files = _tree_files(link)
    assert len(files) > 2
    monkeypatch.setattr(public_link, "MAX_ROUND_BYTES", 1)
    link.connect()
    res = link.sync()
    assert res["summary"]["partial"] is True and 0 < res["summary"]["new"] < len(files)
    monkeypatch.setattr(public_link, "MAX_ROUND_BYTES", 10 ** 9)
    for _ in range(len(files)):
        link.sync()
    assert all(link.local(f["path"]).is_file() for f in files)


def test_清单被截断_提示一条_已有的照常处理(link, monkeypatch):
    link.follow("t1")
    link.connect()
    client = public_link._client_for(public_link.config())
    real_tree = client.tree

    def truncated():
        t = real_tree()
        t["subscriptions"][0]["truncated"] = True
        return t
    monkeypatch.setattr(client, "tree", truncated)
    res = link.sync()
    assert res["ok"] and res["summary"]["new"] >= 1
    assert any("截断" in n for n in link.state()["notes"])


def test_总量累计上限(link, monkeypatch):
    link.follow("t1")
    monkeypatch.setattr(public_link, "MAX_TOTAL_BYTES", 1)
    link.connect()
    res = link.sync()
    assert res["summary"]["new"] == 0 and res["summary"]["errors"] >= 1


def test_换了服务器账号_旧记录丢掉(link):
    link.follow("t1")
    link.connect()
    link.sync()
    st = public_link.load_state(public_link.Config("https://other.example.com", EMAIL_A_, True))
    assert st["files"] == {}


EMAIL_A_ = "a@example.com"


def test_下载只在同步锁里放文件_网络在锁外(link, monkeypatch):
    from core import sync_lock
    link.follow("t1")
    link.connect()
    held_during_download = []
    real = public_link._Round._fetch

    def spy(self, *a, **k):
        held_during_download.append(sync_lock.is_locked(str(link.vault)))
        return real(self, *a, **k)
    monkeypatch.setattr(public_link._Round, "_fetch", spy)
    with sync_lock.hold(str(link.vault), "other"):
        pass                                                           # 先确认锁本身可用
    link.sync()
    assert held_during_download and not any(held_during_download)


def test_别的同步占着锁时_等它放开再写(link):
    import threading
    import time
    from core import sync_lock
    link.follow("t1")
    link.connect()
    done = threading.Event()
    result = {}

    def run():
        result["r"] = link.sync()
        done.set()
    with sync_lock.hold(str(link.vault), "github_sync"):
        t = threading.Thread(target=run)
        t.start()
        time.sleep(0.4)
        assert not done.is_set()                                       # 锁被占着：下载完了也不放文件
        assert not link.local(DOC).exists()
    t.join(10)
    assert done.is_set() and link.local(DOC).is_file()
