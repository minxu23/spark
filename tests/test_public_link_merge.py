"""M8：同一节目的识别、待确认、接受后下载进个人版文件夹并去重、暂停个人版订阅。"""
from __future__ import annotations

import pathlib

import pytest

from core import public_link, subscriptions_store as store, vault_media
from tests.public_link_support import fast_hash, link, world  # noqa: F401


def _personal(link, url="http://Example.com:80/p1?utm_source=x", name="我的节目一"):
    parent = link.spark / "播客"
    return store.add(url=url, name=name, category="播客", output_dir=str(parent), source_type="rss",
                     kind="podcast", folder_parent=str(parent))


def _tree_files(link):
    out = link.c.json("GET", "/api/v1/follows/tree", link.world["ta"])
    return out["subscriptions"][0]["files"]


def test_对上同一节目_先问_没确认前不下载也不暂停(link):
    p = _personal(link)
    link.follow("p1")
    link.connect()
    res = link.sync()
    assert res["ok"] and res["summary"]["waiting"] > 0 and res["summary"]["new"] == 0
    assert not (link.spark / "播客" / "节目一").exists()
    assert store.get(p["id"])["auto_check"] is True
    pend = public_link.status()["pending_merges"]
    assert pend == [{"sub_id": "p1", "name": "节目一", "personal_name": "我的节目一"}]
    assert link.requests_to("/public/file") == []
    # 再同步一轮，仍在等，不重复问
    assert link.sync()["summary"]["waiting"] > 0 and len(public_link.status()["pending_merges"]) == 1


def test_接受_下载进个人版文件夹_暂停订阅_已有单集不重复(link):
    p = _personal(link)
    folder = pathlib.Path(p["folder"])
    files = _tree_files_after_follow(link)
    first = files[0]
    # 个人版里已经有一个内容一样、文件名不同的单集
    rel_in = first["path"].split("节目一/", 1)[1]
    cloud = pathlib.Path(link.world["lib"].vault_root) / first["path"]
    (folder / "notes").mkdir(parents=True, exist_ok=True)
    (folder / "notes" / "我自己抓的那期.md").write_bytes(cloud.read_bytes())
    link.connect()
    link.sync()
    out, code = public_link.answer_merge("p1", True)
    assert code == 200
    assert store.get(p["id"])["auto_check"] is False                       # 暂停，不删
    assert store.get(p["id"]) is not None
    link.sync()
    assert not (link.spark / "播客" / "节目一").exists()                    # 没有另建一个文件夹
    for f in files[1:]:
        local = folder / f["path"].split("节目一/", 1)[1]
        assert local.is_file() and vault_media.blob_sha_file(str(local)) == f["sha"]
    assert not (folder / rel_in).exists()                                    # sha 一样的已有单集：不重复存
    assert link.state()["files"][first["path"]]["adopted"] is True
    assert link.state()["paused"] == [p["id"]]


def test_不接受_各管各的_个人版订阅不动(link):
    p = _personal(link)
    files = _tree_files_after_follow(link)
    link.connect()
    link.sync()
    out, code = public_link.answer_merge("p1", False)
    assert code == 200
    link.sync()
    assert store.get(p["id"])["auto_check"] is True
    assert (link.spark / "播客" / "节目一").is_dir()
    assert public_link.status()["pending_merges"] == []


def test_同名文件内容不同_不覆盖_算冲突(link):
    p = _personal(link)
    files = _tree_files_after_follow(link)
    folder = pathlib.Path(p["folder"])
    folder.mkdir(parents=True, exist_ok=True)
    name = files[0]["path"].split("节目一/", 1)[1]
    (folder / name).parent.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text("个人版自己的版本", "utf-8")
    link.connect()
    link.sync()
    public_link.answer_merge("p1", True)
    res = link.sync()
    assert res["summary"]["conflict"] >= 1
    assert (folder / name).read_text("utf-8") == "个人版自己的版本"


def test_断开_恢复被暂停的个人版订阅(link):
    p = _personal(link)
    _tree_files_after_follow(link)
    link.connect()
    link.sync()
    public_link.answer_merge("p1", True)
    assert store.get(p["id"])["auto_check"] is False
    public_link.disconnect()
    assert store.get(p["id"])["auto_check"] is True


def test_不是同一个链接_不问(link):
    _personal(link, url="https://other.example.org/feed")
    link.follow("p1")
    link.connect()
    res = link.sync()
    assert res["summary"]["new"] > 0 and public_link.status()["pending_merges"] == []


def _tree_files_after_follow(link):
    link.follow("p1")
    return _tree_files(link)
