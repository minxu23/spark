"""B9：tools/migrate_state.py——默认只预览；--apply 先查任务、打快照，拷贝、核对、改名；可重复跑；中途停下能接着做完。

全部在 tmp_path 里：SPARK_HOME 和旧位置的根目录（paths.REPO_DIR）都指到临时目录，不碰真的 ~/.spark 和仓库里的状态文件。
/api/activity 用替身，不连真的服务。
"""

import json
import os

import pytest

from core import paths
from core import subscriptions_store as store
from apps.summit2md import pending_tasks
from apps.notes2insight import vault as n2i_vault
from tools import migrate_state as ms

IDLE = {"jobs": 0, "syncing": False, "phone_tasks": False}


@pytest.fixture
def env(tmp_path, monkeypatch):
    home, repo = tmp_path / "home", tmp_path / "repo"
    monkeypatch.setenv("SPARK_HOME", str(home))
    monkeypatch.setattr(paths, "REPO_DIR", str(repo))
    monkeypatch.setattr(store, "STORE_PATH", None)
    monkeypatch.setattr(pending_tasks, "STATE_PATH", None)
    monkeypatch.setattr(n2i_vault, "CACHE_DIR", None)
    monkeypatch.setattr(n2i_vault, "INDEX_PATH", None)
    subs = [{"id": "a", "url": "u", "name": "A", "kind": "track", "folder": "/f", "ignored_ids": [], "auto_check": True}]
    _write(paths.legacy_path("subscriptions"), json.dumps(subs))
    _write(paths.legacy_path("pending_meetings"), json.dumps({"k": {"path": "/x"}}))
    cache = paths.legacy_path("notes2insight_cache")
    _write(os.path.join(cache, "index.json"), "{}")
    _write(os.path.join(cache, "search_history.json"), '[{"topic": "t"}]')
    _write(os.path.join(cache, "digests", "abc.md"), "卡片")
    return home, repo


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _tree(root):
    """root 下所有文件 -> 字节。"""
    out = {}
    for base, _dirs, files in os.walk(root):
        for f in files:
            p = os.path.join(base, f)
            with open(p, "rb") as fh:
                out[os.path.relpath(p, root)] = fh.read()
    return out


def _quiet(*_a):
    pass


# ---------------------------------------------------------------- 预览

def test_预览什么都不写(env, capsys):
    home, repo = env
    before = _tree(repo)
    assert ms.main([]) == 0
    text = capsys.readouterr().out
    assert "要搬 3 项" in text and "subscriptions.json" in text and "->" in text
    assert _tree(repo) == before
    assert not os.path.exists(home), "预览连 SPARK_HOME 目录（锁、快照）都不建"


# ---------------------------------------------------------------- apply

def test_apply_搬过去_旧的改名_打快照(env):
    home, repo = env
    old_tree = _tree(repo)
    result = ms.apply(fetch=lambda: dict(IDLE, spark_home=str(home)), now=0, out=_quiet)
    snap = result["snapshot"]
    assert snap.startswith(str(home / "migrate-snapshots"))
    assert _tree(snap) == old_tree, "快照是旧文件的整份拷贝"
    for name in paths.STATES:
        old, new = paths.legacy_path(name), paths.new_path(name)
        assert not os.path.exists(old)
        assert os.path.exists(old + ".migrated"), "旧的改名保留，不删"
        assert ms.same_content(old + ".migrated", new)
        assert paths.resolve(name) == new
    assert [s["id"] for s in store.list_all()] == ["a"], "迁移后程序读新位置"


def test_再跑一遍什么都不改(env):
    home, _ = env
    ms.apply(skip_activity_check=True, now=0, out=_quiet)
    before = _tree(home.parent)
    result = ms.apply(skip_activity_check=True, now=1, out=_quiet)
    assert result == {"snapshot": None, "results": []}
    assert _tree(home.parent) == before


def _stop_before_rename(monkeypatch):
    """跑一遍 --apply，停在第一项（订阅列表）拷完、旧文件改名之前。"""
    def stop(*_a, **_k):
        raise KeyboardInterrupt

    real_retire = ms._retire_old
    monkeypatch.setattr(ms, "_retire_old", stop)
    with pytest.raises(KeyboardInterrupt):
        ms.apply(skip_activity_check=True, now=0, out=_quiet)
    monkeypatch.setattr(ms, "_retire_old", real_retire)


def test_拷完还没改名就停了_旧文件没改过_再跑只改名(env, monkeypatch):
    home, _ = env
    old, new = paths.legacy_path("subscriptions"), paths.new_path("subscriptions")
    _stop_before_rename(monkeypatch)
    assert os.path.exists(old) and os.path.exists(new)
    assert paths.resolve("subscriptions") == old, "再启动：程序照旧用旧位置"
    assert "一样的内容" in ms.preview_text(ms.plan())
    ms.apply(skip_activity_check=True, now=1, out=_quiet)
    for name in paths.STATES:
        assert not os.path.exists(paths.legacy_path(name))
        assert os.path.exists(paths.legacy_path(name) + ".migrated")
    assert [s["id"] for s in store.list_all()] == ["a"]
    assert len(os.listdir(home / "migrate-snapshots")) == 2


def test_拷完还没改名就停了_旧文件又改过_再跑拒绝_挪开新位置后做完(env, monkeypatch):
    old, new = paths.legacy_path("subscriptions"), paths.new_path("subscriptions")
    _stop_before_rename(monkeypatch)
    before_new = open(new, "rb").read()
    store.add(url="u2", name="B", category="c", output_dir="/tmp", source_type="rss")
    assert len(json.load(open(old))) == 2, "再启动：写的是旧位置"
    assert open(new, "rb").read() == before_new, "新位置那份不被写"
    assert "内容跟旧的不同" in ms.preview_text(ms.plan())
    with pytest.raises(ms.Refused):
        ms.apply(skip_activity_check=True, now=1, out=_quiet)
    assert os.path.exists(old) and open(new, "rb").read() == before_new, "拒绝时旧的不改名，新的不盖"
    os.rename(new, new + ".stale")          # 用户照提示把过时的拷贝挪开
    ms.apply(skip_activity_check=True, now=2, out=_quiet)
    assert [s["name"] for s in json.load(open(new))] == ["A", "B"]
    assert not os.path.exists(old)


def test_拷到一半停下_旧位置照旧用_再跑接着做完(env, monkeypatch):
    home, _ = env
    new = paths.new_path("subscriptions")
    real_copy = ms.shutil.copy2

    def half(src, dst, *a, **k):
        if dst.endswith(ms.TMP_SUFFIX):
            with open(dst, "w") as f:
                f.write("[")        # 只写了半份
            raise KeyboardInterrupt
        return real_copy(src, dst, *a, **k)

    monkeypatch.setattr(ms.shutil, "copy2", half)
    with pytest.raises(KeyboardInterrupt):
        ms.apply(skip_activity_check=True, now=0, out=_quiet)
    monkeypatch.setattr(ms.shutil, "copy2", real_copy)
    assert not os.path.exists(new), "半份只在临时名里，新位置没有"
    assert paths.resolve("subscriptions") == paths.legacy_path("subscriptions")
    ms.apply(skip_activity_check=True, now=1, out=_quiet)
    assert not os.path.exists(new + ms.TMP_SUFFIX)
    assert [s["id"] for s in json.load(open(new))] == ["a"]


def test_拷完核对不一致_新拷贝改名留着_旧位置照旧用(env, monkeypatch):
    new = paths.new_path("subscriptions")
    real = ms.same_content

    def differ(a, b):
        if b == new:
            return False
        return real(a, b)

    monkeypatch.setattr(ms, "same_content", differ)
    with pytest.raises(ms.MigrateError):
        ms.apply(skip_activity_check=True, now=0, out=_quiet)
    assert not os.path.exists(new)
    kept = [p for p in os.listdir(os.path.dirname(new)) if p.startswith("subscriptions.json.migrate-failed-")]
    assert len(kept) == 1, "核对没过的新拷贝不删，改名留着"
    assert os.path.exists(paths.legacy_path("subscriptions")), "旧的没改名"
    assert paths.resolve("subscriptions") == paths.legacy_path("subscriptions")


def test_新旧都在且不同_预览提醒_apply_拒绝_什么都不动(env):
    home, repo = env
    new = paths.new_path("subscriptions")
    _write(new, "[]")
    assert "内容跟旧的不同" in ms.preview_text(ms.plan())
    before = _tree(repo)
    with pytest.raises(ms.Refused):
        ms.apply(skip_activity_check=True, now=0, out=_quiet)
    assert open(new).read() == "[]"
    assert _tree(repo) == before, "旧文件一个都没改名（别的两项也没搬）"
    assert not os.path.exists(home / "migrate-snapshots")


def test_新旧都在且相同_只改名(env):
    import shutil
    old, new = paths.legacy_path("subscriptions"), paths.new_path("subscriptions")
    os.makedirs(os.path.dirname(new))
    shutil.copy2(old, new)
    ms.apply(skip_activity_check=True, now=0, out=_quiet)
    assert not os.path.exists(old) and os.path.exists(old + ".migrated")
    assert ms.same_content(old + ".migrated", new)


def test_旧的改名目标已存在_加时间不覆盖(env):
    old = paths.legacy_path("subscriptions")
    _write(old + ".migrated", "更早的")
    ms.apply(skip_activity_check=True, now=0, out=_quiet)
    assert open(old + ".migrated").read() == "更早的"
    assert [p for p in os.listdir(os.path.dirname(old)) if p.startswith("subscriptions.json.migrated-")]


# ---------------------------------------------------------------- 先查有没有任务在跑

@pytest.mark.parametrize("data, why", [
    ({"jobs": 1, "syncing": False}, "任务在跑"),
    ({"jobs": True, "syncing": False, "spark_home": "x"}, "jobs 是 True"),
    ({"jobs": False, "syncing": False, "spark_home": "x"}, "jobs 是 False"),
    ({"jobs": 0, "syncing": True}, "正在同步"),
    ({"jobs": 0, "syncing": False, "phone_tasks": True}, "手机任务"),
    ({"jobs": 0, "syncing": False}, "老代码：没有 spark_home"),
    ({"jobs": 0, "syncing": False, "spark_home": "/somewhere/else"}, "SPARK_HOME 不一样"),
    ("oops", "格式不对"),
])
def test_有任务或服务不对时不动手(env, data, why):
    home, repo = env
    before = _tree(repo)
    with pytest.raises(ms.Refused):
        ms.apply(fetch=lambda: data, now=0, out=_quiet)
    assert _tree(repo) == before, why
    assert not os.path.exists(home), why


def test_问不到服务时不动手_提示带端口(env):
    def boom():
        raise TimeoutError("慢")
    with pytest.raises(ms.Refused, match="--port"):
        ms.apply(fetch=boom, now=0, out=_quiet, port=9999)


def test_jobs_是布尔值时不动手_spark_home_一致(env):
    home, _ = env
    for jobs in (True, False):
        with pytest.raises(ms.Refused):
            ms.check_activity(lambda: {"jobs": jobs, "syncing": False, "spark_home": str(home)})
    assert "没有任务" in ms.check_activity(lambda: {"jobs": 0, "syncing": False, "spark_home": str(home)})


def test_服务没开可以搬_提示查的端口(env):
    said = []
    result = ms.apply(fetch=lambda: None, now=0, out=said.append, port=9999)
    assert result["snapshot"]
    assert "127.0.0.1:9999" in said[0] and "--port" in said[0]


def test_命令行_有任务时返回2(env, monkeypatch, capsys):
    monkeypatch.setattr(ms, "fetch_activity", lambda port: {"jobs": 3, "syncing": False})
    assert ms.main(["--apply"]) == 2
    assert "3 个任务" in capsys.readouterr().err


def test_另一个迁移在跑时不动手(env):
    with paths.state_lock("migrate"):
        with pytest.raises(ms.Refused):
            ms.apply(skip_activity_check=True, now=0, out=_quiet)
    assert os.path.exists(paths.legacy_path("subscriptions"))


def test_单项搬家_锁里再查_新位置内容不同就拒绝(env):
    """apply 打快照前查过一遍；migrate_one 在锁里再查一次（这之间新位置可能被别人建出来）。"""
    old, new = paths.legacy_path("subscriptions"), paths.new_path("subscriptions")
    _write(new, "[]")
    with pytest.raises(ms.Refused):
        ms.migrate_one("subscriptions", now=0)
    assert os.path.exists(old) and not os.path.exists(old + ".migrated")
    assert open(new).read() == "[]"
