"""C2：落盘前的判断搬到 core/sync_apply.py。原处转出的是同一个对象；新模块不导入 apps/；
冲突副本的文件夹照旧按 remote_tasks.note_conflicts_dir 取（测试换的是那个名字）。"""
import ast
import os
import subprocess
import sys
import time

import pytest

from core import remote_tasks, sync_apply

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_reexports_are_same_objects():
    pairs = {"_bases": "bases", "_sha": "sha", "_same_version": "same_version", "_contained": "contained",
             "_known": "known", "_deleted_before": "deleted_before", "_delete_path_ok": "delete_path_ok",
             "_save_path_ok": "save_path_ok", "note_conflicts_dir": "note_conflicts_dir",
             "MAX_SAVE_PATH": "MAX_SAVE_PATH", "REVIEW_DIR": "REVIEW_DIR"}
    for old, new in pairs.items():
        assert getattr(remote_tasks, old) is getattr(sync_apply, new), old


def test_sync_apply_does_not_import_apps():
    with open(os.path.join(ROOT, "core", "sync_apply.py"), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    names += [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    assert not [m for m in names if m == "apps" or m.startswith("apps.")]
    # 真导入一次：只导 sync_apply，apps 一个都不进 sys.modules
    out = subprocess.run([sys.executable, "-c", "import sys, core.sync_apply; "
                          "print(sorted(m for m in sys.modules if m == 'apps' or m.startswith('apps.')))"],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    assert out == "[]"


def test_keep_phone_version_uses_patched_remote_tasks_folder(tmp_path, monkeypatch):
    real = sync_apply.time.strftime
    fixed = time.struct_time((2026, 11, 30, 22, 52, 0, 0, 334, 0))
    monkeypatch.setattr(sync_apply.time, "strftime", lambda fmt, t=None: real(fmt, fixed))
    folder = tmp_path / "conflicts"
    monkeypatch.setattr(remote_tasks, "note_conflicts_dir", lambda: str(folder))
    with pytest.raises(remote_tasks.TaskError) as e:
        remote_tasks._keep_phone_version("Spark/笔记/一条.md", "手机版\n", "taken")
    assert e.value.kind == "taken"
    first = folder / "一条-20261130-225200.md"
    assert sorted(os.listdir(folder)) == [first.name]
    assert str(first) in str(e.value)
    # 同一秒第二份另起名字（-2），不盖掉上一份
    with pytest.raises(remote_tasks.TaskError) as e:
        remote_tasks._keep_phone_version("Spark/笔记/一条.md", "又一版\n")
    assert e.value.kind == "conflict"
    second = folder / "一条-20261130-225200-2.md"
    assert sorted(os.listdir(folder)) == sorted([first.name, second.name])
    assert str(second) in str(e.value)
    assert first.read_text(encoding="utf-8") == "手机版\n" and second.read_text(encoding="utf-8") == "又一版\n"


def test_same_version_and_contained_are_content_only(tmp_path):
    root, rel = str(tmp_path), "Spark/剪藏/20261110_一篇.md"
    cur = "电脑上这版\n".encode()
    task = {"content": "手机版\n", "base": sync_apply.sha(cur)}
    assert sync_apply.same_version(root, rel, task, cur)
    assert not sync_apply.same_version(root, rel, {"content": "手机版\n", "base": sync_apply.sha(b"x")}, cur)
    assert sync_apply.contained(root, rel, {"content": "电脑上这版\n"}, cur)
    assert not sync_apply.contained(root, rel, task, cur)
