"""A5 笔记库级同步锁专项测试：
- core/sync_lock.py 路径规范化、hold / try_hold、异常释放、跨库不互斥
- cable_sync（sync_device / check_device）与 github_sync（sync_now）在读写笔记库阶段互斥
- git push 和 cable tr.push 传输阶段不持有笔记库锁，避免长耗时传输阻塞其他同步
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

from core import cable_sync
from core import github_sync
from core import sync_lock
from core import vault


class _FakeCableTransport:
    """最小假传输层，用于测试 cable_sync 的锁边界。"""

    def __init__(self, *, on_pull=None, on_push=None):
        self._on_pull = on_pull
        self._on_push = on_push
        self.pushes = []

    def pull_outbox(self, local_dir: str) -> None:
        if self._on_pull:
            self._on_pull()

    def pull_group_dir(self, name: str, local_dir: str) -> None:
        return

    def list_group_files(self, name: str) -> list[str]:
        return []

    def push(self, local_dir: str, dest: str) -> None:
        self.pushes.append((local_dir, dest))
        if self._on_push:
            self._on_push()


def _init_vault_and_bare_remote(tmp_path: Path):
    """准备一个真实笔记库 + 本地 bare git 远端，用于真实跑通 github_sync.sync_now。"""
    root = tmp_path / "vault"
    (root / "Spark" / "随手记").mkdir(parents=True)
    (root / "Spark" / "随手记" / "hello.md").write_text("# hello\n", encoding="utf-8")

    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)

    home = tmp_path / "spark_home"
    home.mkdir()
    return root, remote, home


def _device() -> dict:
    return {"id": "ios-test-1", "udid": "UDID-1", "name": "Test iPhone", "platform": "iOS", "transport": "wired"}


# ---------------------------------------------------------------- 原语单元测试


def test_vault_key_normalizes_symlink_and_relative(tmp_path: Path):
    real = tmp_path / "real_vault"
    real.mkdir()
    link = tmp_path / "link_vault"
    link.symlink_to(real)

    assert sync_lock.vault_key(str(real)) == sync_lock.vault_key(str(link))
    assert sync_lock.vault_key(str(real)) == sync_lock.vault_key(str(real / "." / ""))


def test_hold_and_try_hold_and_exception_release(tmp_path: Path):
    root = str(tmp_path / "v1")
    other = str(tmp_path / "v2")
    assert not sync_lock.is_locked(root)
    assert sync_lock.current_owner(root) == ""

    with sync_lock.hold(root, "cable"):
        assert sync_lock.is_locked(root)
        assert sync_lock.current_owner(root) == "cable"
        with sync_lock.try_hold(root, "github") as got:
            assert got is False
        # 不同笔记库互不阻塞
        with sync_lock.try_hold(other, "github") as got_other:
            assert got_other is True
            assert sync_lock.current_owner(other) == "github"

    assert not sync_lock.is_locked(root)
    assert sync_lock.current_owner(root) == ""

    # 异常退出也必须释放锁
    with pytest.raises(RuntimeError):
        with sync_lock.hold(root, "api"):
            raise RuntimeError("boom")
    assert not sync_lock.is_locked(root)
    with sync_lock.try_hold(root, "api") as got_after:
        assert got_after is True


# ---------------------------------------------------------------- 并发互斥测试


def test_cable_sync_and_github_sync_are_mutually_exclusive_on_vault(tmp_path: Path, monkeypatch):
    root, remote, home = _init_vault_and_bare_remote(tmp_path)
    monkeypatch.setenv("SPARK_HOME", str(home))
    monkeypatch.setattr(vault, "vault_root", lambda: str(root))
    monkeypatch.setattr(github_sync, "repo_url", lambda: str(remote))
    monkeypatch.setattr(cable_sync, "_start_worker", lambda dev: None)

    cable_in_vault = threading.Event()
    release_cable = threading.Event()
    github_entered_commit = threading.Event()
    overlap = {"detected": False}

    real_stage = cable_sync.stage

    def slow_stage(r, staging, sha_cache, *rest):
        cable_in_vault.set()
        assert release_cable.wait(timeout=5)
        return real_stage(r, staging, sha_cache, *rest)

    real_git = github_sync._git

    def wrapped_git(args, **kwargs):
        if args and args[0] == "add":
            if sync_lock.current_owner(str(root)) != "github":
                overlap["detected"] = True
            github_entered_commit.set()
        return real_git(args, **kwargs)

    monkeypatch.setattr(cable_sync, "stage", slow_stage)
    monkeypatch.setattr(github_sync, "_git", wrapped_git)

    tr = _FakeCableTransport()
    cable_res = {}
    gh_res = {}

    t_cable = threading.Thread(target=lambda: cable_res.update(cable_sync.sync_device(_device(), transport=tr)))
    t_cable.start()
    assert cable_in_vault.wait(timeout=5)
    assert sync_lock.current_owner(str(root)) == "cable"

    t_gh = threading.Thread(target=lambda: gh_res.update(github_sync.sync_now()))
    t_gh.start()
    # cable 持锁期间，github 不得进入 git add
    assert not github_entered_commit.wait(timeout=0.3)

    release_cable.set()
    t_cable.join(timeout=10)
    t_gh.join(timeout=10)

    assert not t_cable.is_alive()
    assert not t_gh.is_alive()
    assert cable_res.get("ok") is True
    assert gh_res.get("ok") is True
    assert github_entered_commit.is_set()
    assert overlap["detected"] is False


def test_check_device_pulls_outbox_outside_vault_sync_lock(tmp_path: Path, monkeypatch):
    """A3 修复（A5 补充）：从手机拉发件箱是 USB / Wi-Fi 传输，不拿笔记库锁（原来这条测的是拉的时候拿着锁）。"""
    root, _remote, home = _init_vault_and_bare_remote(tmp_path)
    monkeypatch.setenv("SPARK_HOME", str(home))
    monkeypatch.setattr(vault, "vault_root", lambda: str(root))
    monkeypatch.setattr(cable_sync, "_start_worker", lambda dev: None)

    seen_owner = []

    def on_pull():
        seen_owner.append(sync_lock.current_owner(str(root)))

    tr = _FakeCableTransport(on_pull=on_pull)
    res = cable_sync.check_device(_device(), transport=tr)
    assert res["ok"] is True
    assert seen_owner == [""]
    assert not sync_lock.is_locked(str(root))


# ---------------------------------------------------------------- 传输阶段释放锁测试


def test_github_push_does_not_hold_vault_sync_lock(tmp_path: Path, monkeypatch):
    root, remote, home = _init_vault_and_bare_remote(tmp_path)
    monkeypatch.setenv("SPARK_HOME", str(home))
    monkeypatch.setattr(vault, "vault_root", lambda: str(root))
    monkeypatch.setattr(github_sync, "repo_url", lambda: str(remote))
    monkeypatch.setattr(cable_sync, "_start_worker", lambda dev: None)

    in_push = threading.Event()
    release_push = threading.Event()
    locked_during_push = {}

    real_push = github_sync._push

    def slow_push(r, phase):
        locked_during_push["value"] = sync_lock.is_locked(str(root))
        in_push.set()
        assert release_push.wait(timeout=5)
        return real_push(r, phase)

    monkeypatch.setattr(github_sync, "_push", slow_push)

    gh_res = {}
    t_gh = threading.Thread(target=lambda: gh_res.update(github_sync.sync_now()))
    t_gh.start()
    assert in_push.wait(timeout=5)
    assert locked_during_push["value"] is False

    # git push 阻塞期间，cable_sync 可以立刻跑完
    tr = _FakeCableTransport()
    cable_res = cable_sync.sync_device(_device(), transport=tr)
    assert cable_res["ok"] is True

    release_push.set()
    t_gh.join(timeout=10)
    assert not t_gh.is_alive()
    assert gh_res.get("ok") is True
    assert gh_res.get("pushed") is True


def test_cable_transport_push_does_not_hold_vault_sync_lock(tmp_path: Path, monkeypatch):
    root, _remote, home = _init_vault_and_bare_remote(tmp_path)
    monkeypatch.setenv("SPARK_HOME", str(home))
    monkeypatch.setattr(vault, "vault_root", lambda: str(root))
    monkeypatch.setattr(cable_sync, "_start_worker", lambda dev: None)

    in_push = threading.Event()
    release_push = threading.Event()
    locked_during_push = {}

    def on_push():
        if not in_push.is_set():
            locked_during_push["value"] = sync_lock.is_locked(str(root))
            in_push.set()
            assert release_push.wait(timeout=5)

    tr = _FakeCableTransport(on_push=on_push)
    res = {}
    t = threading.Thread(target=lambda: res.update(cable_sync.sync_device(_device(), transport=tr)))
    t.start()
    assert in_push.wait(timeout=5)
    assert locked_during_push["value"] is False

    with sync_lock.try_hold(str(root), "github") as got:
        assert got is True

    release_push.set()
    t.join(timeout=10)
    assert not t.is_alive()
    assert res.get("ok") is True


def test_github_multibatch_releases_lock_between_batches(tmp_path: Path, monkeypatch):
    root, remote, home = _init_vault_and_bare_remote(tmp_path)
    (root / "Spark" / "随手记" / "a.md").write_text("A" * 200, encoding="utf-8")
    (root / "Spark" / "随手记" / "b.md").write_text("B" * 200, encoding="utf-8")

    monkeypatch.setenv("SPARK_HOME", str(home))
    monkeypatch.setattr(vault, "vault_root", lambda: str(root))
    monkeypatch.setattr(github_sync, "repo_url", lambda: str(remote))
    # 强制每个文件单独成批
    monkeypatch.setattr(github_sync, "BATCH_BYTES", 100)

    push_lock_states = []
    real_push = github_sync._push

    def spy_push(r, phase):
        push_lock_states.append(sync_lock.is_locked(str(root)))
        return real_push(r, phase)

    monkeypatch.setattr(github_sync, "_push", spy_push)

    res = github_sync.sync_now()
    assert res["ok"] is True
    assert res["batches"] >= 2
    assert len(push_lock_states) == res["batches"]
    assert all(state is False for state in push_lock_states)
    assert not sync_lock.is_locked(str(root))


def test_github_multibatch_commits_dangling_symlink(tmp_path: Path, monkeypatch):
    """分批提交时，已暂存为新增的符号链接（指向的东西不在）也要提交上去，不能被 isfile 筛掉、永远留在暂存里。"""
    root, remote, home = _init_vault_and_bare_remote(tmp_path)
    (root / "Spark" / "随手记" / "a.md").write_text("A" * 200, encoding="utf-8")
    (root / "Spark" / "随手记" / "断链.md").symlink_to(root / "Spark" / "不在的.md")
    monkeypatch.setenv("SPARK_HOME", str(home))
    monkeypatch.setattr(vault, "vault_root", lambda: str(root))
    monkeypatch.setattr(github_sync, "repo_url", lambda: str(remote))
    monkeypatch.setattr(github_sync, "BATCH_BYTES", 100)   # 每个文件单独成批，走分批的筛选

    res = github_sync.sync_now()
    assert res["ok"] is True and res["batches"] >= 2
    tree = subprocess.run(["git", "-c", "core.quotepath=off", "--git-dir", str(remote), "ls-tree", "-r", github_sync.BRANCH],
                          check=True, capture_output=True, text=True).stdout
    line = next(ln for ln in tree.splitlines() if ln.endswith("Spark/随手记/断链.md"))
    assert line.startswith("120000 ")   # 存成符号链接
    assert "Spark/随手记/a.md" in tree


def test_taihe_sync_runs_under_vault_lock(tmp_path, monkeypatch):
    """鸿蒙设备的 sync_device 调太和同步时持有笔记库锁，别的同步在这期间拿不到锁。"""
    root = tmp_path / "vault"
    root.mkdir()
    monkeypatch.setenv("SPARK_VAULT", str(root))
    from core import taihe_sync

    seen = {}

    def fake_taihe(device, *, transport=None):
        seen["owner"] = sync_lock.current_owner(str(root))
        with sync_lock.try_hold(str(root), "github") as got:
            seen["other_got_lock"] = got
        return {"ok": True}

    monkeypatch.setattr(taihe_sync, "sync_device", fake_taihe)
    device = {"id": "h1", "name": "鸿蒙", "platform": "HarmonyOS", "transport": "wired"}
    assert cable_sync.sync_device(device) == {"ok": True}
    assert seen["owner"] == "taihe"
    assert seen["other_got_lock"] is False
    assert not sync_lock.is_locked(str(root))


# ---------------------------------------------------------------- A3 修复：从手机拉、下图在锁外，写笔记库在锁里

import hashlib as _hashlib
import json as _json
import shutil as _shutil


class _OutboxTransport:
    """假传输层：发件箱、论文 PDF 都从本地文件夹拷；可以在拉发件箱、拉 PDF 时停住。"""

    def __init__(self, outbox: Path, group: Path, *, block_outbox=None, block_pdf=None):
        self.outbox, self.group = outbox, group
        self.block_outbox, self.block_pdf = block_outbox, block_pdf
        self.lock_seen: dict[str, list[bool]] = {"outbox": [], "pdf": []}
        self.root = ""

    def pull_outbox(self, local_dir: str) -> None:
        self.lock_seen["outbox"].append(sync_lock.is_locked(self.root))
        if self.block_outbox:
            self.block_outbox()
        if self.outbox.is_dir():
            _shutil.copytree(self.outbox, local_dir, dirs_exist_ok=True)

    def pull_group_dir(self, name: str, local_dir: str) -> None:
        return

    def list_group_files(self, name: str) -> list[str]:
        folder = self.group / name
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []

    def pull_group_file(self, name: str, local_path: str) -> None:
        self.lock_seen["pdf"].append(sync_lock.is_locked(self.root))
        if self.block_pdf:
            self.block_pdf()
        _shutil.copyfile(self.group / name, local_path)

    def push(self, local_dir: str, dest: str) -> None:
        return


def _cable_env(tmp_path: Path, monkeypatch):
    root, _remote, home = _init_vault_and_bare_remote(tmp_path)
    monkeypatch.setenv("SPARK_HOME", str(home))
    monkeypatch.setenv("SPARK_VAULT", str(root))
    monkeypatch.setattr(vault, "vault_root", lambda: str(root))
    monkeypatch.setattr(cable_sync, "_start_worker", lambda dev: None)
    monkeypatch.setitem(cable_sync._CALL, "fn", None)
    monkeypatch.setitem(cable_sync._BOOK, "book", None)
    outbox, group = tmp_path / "outbox", tmp_path / "group"
    outbox.mkdir()
    return root, outbox, group


def _put_task(outbox: Path, tid: str, task: dict) -> None:
    (outbox / f"{tid}.json").write_text(_json.dumps({"id": tid, "title": tid, "task": task}, ensure_ascii=False),
                                        encoding="utf-8")


def _blocker():
    entered, go = threading.Event(), threading.Event()

    def block():
        entered.set()
        assert go.wait(5)
    return entered, go, block


def test_cable_pull_blocks_without_vault_lock_and_save_holds_it(tmp_path: Path, monkeypatch):
    """拉发件箱停住时别的同步拿得到笔记库锁；发件箱里的「存」写笔记库时拿着锁。"""
    root, outbox, group = _cable_env(tmp_path, monkeypatch)
    _put_task(outbox, "s1", {"type": "save", "path": "output/手机.md", "content": "# 手机\n"})
    in_pull, go, block = _blocker()
    tr = _OutboxTransport(outbox, group, block_outbox=block)
    tr.root = str(root)
    write_locked = []
    real_save = cable_sync.remote_tasks._save_file
    monkeypatch.setattr(cable_sync.remote_tasks, "_save_file",
                        lambda task: write_locked.append(sync_lock.current_owner(str(root))) or real_save(task))
    res = {}
    t = threading.Thread(target=lambda: res.update(cable_sync.sync_device(_device(), transport=tr)))
    t.start()
    try:
        assert in_pull.wait(5)
        with sync_lock.try_hold(str(root), "github") as got:
            assert got is True, "拉发件箱的时候不该拿着笔记库锁"
    finally:
        go.set()
        t.join(10)
    assert res.get("ok") is True and res["saved"] == 1
    assert tr.lock_seen["outbox"] == [False]
    assert write_locked == ["cable"]
    assert (root / "output" / "手机.md").read_text(encoding="utf-8") == "# 手机\n"
    assert not sync_lock.is_locked(str(root))


def test_cable_pdf_pull_outside_lock_and_receive_inside(tmp_path: Path, monkeypatch):
    """从手机拉论文 PDF 不拿锁；写进笔记库（receive_pdf）拿着锁。"""
    root, outbox, group = _cable_env(tmp_path, monkeypatch)
    data = b"%PDF-1.7\npaper"
    name = f"{_hashlib.sha256(data).hexdigest()[:16]}.pdf"
    (group / cable_sync.PDF_OUTBOX).mkdir(parents=True)
    (group / cable_sync.PDF_OUTBOX / name).write_bytes(data)
    in_pull, go, block = _blocker()
    tr = _OutboxTransport(outbox, group, block_pdf=block)
    tr.root = str(root)
    receive_locked = []
    real_receive = cable_sync.receive_pdf
    monkeypatch.setattr(cable_sync, "receive_pdf",
                        lambda r, k, s: receive_locked.append(sync_lock.current_owner(str(root))) or real_receive(r, k, s))
    res = {}
    t = threading.Thread(target=lambda: res.update(cable_sync.sync_device(_device(), transport=tr)))
    t.start()
    try:
        assert in_pull.wait(5)
        with sync_lock.try_hold(str(root), "github") as got:
            assert got is True, "拉 PDF 的时候不该拿着笔记库锁"
    finally:
        go.set()
        t.join(10)
    assert res.get("ok") is True and res["pdfs_received"] == 1 and res["pdfs_failed"] == 0
    assert tr.lock_seen["pdf"] == [False]
    assert receive_locked == ["cable"]
    assert (root / "Spark" / "论文" / "attachments" / name).read_bytes() == data


def _spy_image_io(monkeypatch, root: Path, key: str):
    """记下载图联网时、图写进笔记库（os.replace 到这张图）时锁在不在。"""
    from core import sources
    seen = {"fetch": [], "write": []}
    monkeypatch.setattr(sources, "http_get",
                        lambda url, **kw: seen["fetch"].append(sync_lock.is_locked(str(root))) or b"PNG")
    real_replace = os.replace
    target = os.path.join(str(root), *key.split("/"))

    def spy_replace(src, dst, *a, **kw):
        if os.fspath(dst) == target:
            seen["write"].append(sync_lock.current_owner(str(root)))
        return real_replace(src, dst, *a, **kw)
    monkeypatch.setattr(os, "replace", spy_replace)
    return seen


def test_cable_save_images_download_outside_lock_write_inside(tmp_path: Path, monkeypatch):
    """「存」带的图：文档在锁里写，联网下图不拿锁，图写进笔记库时再短暂拿锁；结果里照旧有「图片下了 1 张」。"""
    root, outbox, group = _cable_env(tmp_path, monkeypatch)
    key = "Spark/剪藏/attachments/0123456789abcdef.png"
    _put_task(outbox, "c1", {"type": "save", "path": "Spark/剪藏/20261120_一篇.md", "replace": True,
                             "content": "# 一篇\n\n![](attachments/0123456789abcdef.png)\n",
                             "images": {key: "https://img.example.com/1.png"}})
    seen = _spy_image_io(monkeypatch, root, key)
    tr = _OutboxTransport(outbox, group)
    tr.root = str(root)
    res = cable_sync.sync_device(_device(), transport=tr)
    assert res["ok"] is True and res["saved"] == 1
    entry = cable_sync._book().tasks["c1"]
    assert entry["state"] == "done" and "图片下了 1 张" in entry["text"], entry
    assert seen["fetch"] == [False]
    assert seen["write"] == ["cable"]
    assert (root / "Spark" / "剪藏" / "attachments" / "0123456789abcdef.png").read_bytes() == b"PNG"
    assert not sync_lock.is_locked(str(root))


def test_cable_images_task_download_outside_lock_write_inside(tmp_path: Path, monkeypatch):
    """images 任务：联网下图不拿锁，写图、记来源表拿锁。"""
    from core import clips
    root, outbox, group = _cable_env(tmp_path, monkeypatch)
    folder = root / "Spark" / "信息跟进" / "AI Insider"
    folder.mkdir(parents=True)
    (folder / "20261101_A.md").write_text("# A\n\n![](attachments/0123456789abcdef.png)\n", encoding="utf-8")
    key = "Spark/信息跟进/AI Insider/attachments/0123456789abcdef.png"
    _put_task(outbox, "i1", {"type": "images", "path": "Spark/信息跟进/AI Insider/20261101_A.md",
                             "images": {key: "https://img.example.com/1.png"}})
    seen = _spy_image_io(monkeypatch, root, key)
    record_locked = []
    real_record = clips.record_image_sources
    monkeypatch.setattr(clips, "record_image_sources",
                        lambda r, i: record_locked.append(sync_lock.current_owner(str(root))) or real_record(r, i))
    tr = _OutboxTransport(outbox, group)
    tr.root = str(root)
    res = cable_sync.sync_device(_device(), transport=tr)
    assert res["ok"] is True and res["saved"] == 1
    assert seen["fetch"] == [False]
    assert seen["write"] == ["cable"]
    assert record_locked == ["cable"]
    assert clips.load_image_sources(str(folder)) == {"0123456789abcdef.png": "https://img.example.com/1.png"}
