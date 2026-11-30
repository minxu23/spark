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

    def slow_stage(r, staging, sha_cache):
        cable_in_vault.set()
        assert release_cable.wait(timeout=5)
        return real_stage(r, staging, sha_cache)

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


def test_check_device_holds_vault_sync_lock_during_pull(tmp_path: Path, monkeypatch):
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
    assert seen_owner == ["cable"]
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
