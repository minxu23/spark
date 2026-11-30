"""B9：运行状态放在哪（core/paths）、各写入方按规则选位置，不会两边都写。

全部在 tmp_path 里：SPARK_HOME 和旧位置的根目录（paths.REPO_DIR）都指到临时目录（conftest 已经这样设，
这里每条用例再显式设一遍），不碰真的 ~/.spark，也不碰仓库里真实的状态文件。
"""

import json
import os
import threading

import pytest

from core import paths, settings as core_settings
from core import subscriptions_store as store
from apps.summit2md import pending_tasks
from apps.notes2insight import activity, pipeline as n2i_pipeline, vault as n2i_vault


@pytest.fixture
def env(tmp_path, monkeypatch):
    home, repo = tmp_path / "home", tmp_path / "repo"
    monkeypatch.setenv("SPARK_HOME", str(home))
    monkeypatch.setattr(paths, "REPO_DIR", str(repo))
    # 测试用的覆盖值（conftest 设的）去掉，走真正的选位置规则
    monkeypatch.setattr(store, "STORE_PATH", None)
    monkeypatch.setattr(pending_tasks, "STATE_PATH", None)
    monkeypatch.setattr(n2i_vault, "CACHE_DIR", None)
    monkeypatch.setattr(n2i_vault, "INDEX_PATH", None)
    monkeypatch.setattr(n2i_pipeline, "DIGEST_CACHE_DIR", None)
    return home, repo


def _put(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


def _read(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------- SPARK_HOME 的先后

def test_spark_home_的先后(tmp_path, monkeypatch):
    monkeypatch.delenv("SPARK_HOME", raising=False)
    monkeypatch.delenv("SPARK_SETTINGS_FILE", raising=False)
    assert paths.spark_home() == os.path.expanduser("~/.spark")
    assert core_settings.settings_path() == os.path.expanduser("~/.spark/settings.json")
    monkeypatch.setenv("SPARK_SETTINGS_FILE", str(tmp_path / "s" / "settings.json"))
    assert paths.spark_home() == str(tmp_path / "s"), "只设了设置文件：状态跟着设置文件走"
    monkeypatch.setenv("SPARK_HOME", str(tmp_path / "h"))
    assert paths.spark_home() == str(tmp_path / "h"), "SPARK_HOME 压过设置文件所在目录"
    assert core_settings.settings_path() == str(tmp_path / "s" / "settings.json"), "设置文件仍以 SPARK_SETTINGS_FILE 为准"
    monkeypatch.delenv("SPARK_SETTINGS_FILE")
    assert core_settings.settings_path() == str(tmp_path / "h" / "settings.json"), "只设 SPARK_HOME：设置文件在它下面"


def test_测试里不指向真的_spark(tmp_path):
    """conftest 的用例级隔离：新位置、旧位置都在这条用例的临时目录里，不在真实目录。"""
    real_home = os.path.realpath(os.path.expanduser("~/.spark"))
    real_repo = os.path.dirname(os.path.dirname(os.path.abspath(paths.__file__)))
    for name in paths.STATES:
        assert not os.path.realpath(paths.new_path(name)).startswith(real_home)
        assert not os.path.realpath(paths.legacy_path(name)).startswith(real_repo)
        assert paths.new_path(name).startswith(str(tmp_path))
        assert paths.legacy_path(name).startswith(str(tmp_path))


# ---------------------------------------------------------------- 选位置：四种情况

@pytest.mark.parametrize("name", list(paths.STATES))
def test_选位置_四种情况_旧位置优先(env, name):
    old, new = paths.legacy_path(name), paths.new_path(name)

    def make(p):
        os.makedirs(os.path.dirname(p), exist_ok=True)
        os.makedirs(p) if paths.is_dir_state(name) else open(p, "w").close()

    assert paths.resolve(name) == new, "都没有：新装机器用新位置"
    make(new)
    assert paths.resolve(name) == new, "只有新的：迁移做完"
    make(old)
    assert paths.resolve(name) == old, "两边都有：旧位置为准（别的副本建出的新位置不能把旧的藏掉）"
    os.rename(new, new + ".x")
    assert paths.resolve(name) == old, "只有旧的：还没迁移"
    os.rename(old, old + ".migrated")
    assert paths.resolve(name) == new, "旧的改名以后才转去新位置"


# ---------------------------------------------------------------- 订阅列表：写哪边

def test_订阅_只有旧位置时读写旧位置_不碰新位置(env):
    old, new = paths.legacy_path("subscriptions"), paths.new_path("subscriptions")
    _put(old, [{"id": "a", "url": "u", "name": "A", "kind": "track", "folder": "/f",
                "ignored_ids": [], "auto_check": True}])
    assert [s["id"] for s in store.list_all()] == ["a"]
    store.add(url="u2", name="B", category="c", output_dir="/tmp", source_type="rss")
    assert [s["name"] for s in _read(old)] == ["A", "B"]
    assert not os.path.exists(new)


def test_订阅_新旧都在时只写旧位置_新的一字不动(env):
    """复现审查的场景：别的副本先建出了新位置（只有一条），主服务照旧读写旧位置。"""
    old, new = paths.legacy_path("subscriptions"), paths.new_path("subscriptions")
    _put(old, [{"id": "a", "url": "u", "name": "A", "kind": "track", "folder": "/f",
                "ignored_ids": [], "auto_check": True}])
    _put(new, [])
    before = open(new, "rb").read()
    assert [s["id"] for s in store.list_all()] == ["a"]
    store.add(url="u2", name="B", category="c", output_dir="/tmp", source_type="rss")
    assert [s["name"] for s in _read(old)] == ["A", "B"]
    assert open(new, "rb").read() == before


def test_订阅_都没有时写到新位置(env):
    store.add(url="u", name="A", category="c", output_dir="/tmp", source_type="rss")
    assert os.path.exists(paths.new_path("subscriptions"))
    assert not os.path.exists(paths.legacy_path("subscriptions"))


def test_订阅_一次读改写中途不换位置(env, monkeypatch):
    """读的时候是新位置，就算这时旧位置冒出来，这一次也存回新位置（同一次操作只定一次位置）。"""
    old, new = paths.legacy_path("subscriptions"), paths.new_path("subscriptions")
    _put(new, [{"id": "a", "url": "u", "name": "A", "kind": "track", "folder": "/f",
                "ignored_ids": [], "auto_check": True}])
    real_load = store._load_locked

    def load_then_old_appears():
        items = real_load()
        _put(old, [])
        return items

    monkeypatch.setattr(store, "_load_locked", load_then_old_appears)
    store.touch_checked("a")
    assert _read(new)[0]["last_checked_at"]
    assert _read(old) == []


def test_订阅_读写时拿着跨进程锁(env):
    """迁移工具拿着这把锁时，写入方等着，不会在「拷完、改名前」往旧位置写。"""
    _put(paths.legacy_path("subscriptions"), [])
    done = threading.Event()
    with paths.state_lock("subscriptions"):
        t = threading.Thread(target=lambda: (store.list_all(), done.set()))
        t.start()
        assert not done.wait(0.3), "锁被拿着时订阅列表的读写应该等着"
    assert done.wait(5)
    t.join()


def test_老模块路径是同一个对象():
    from apps.summit2md import subscriptions_store as legacy
    assert legacy is store


# ---------------------------------------------------------------- 会议计划：写哪边

def _remember(folder):
    pending_tasks.remember(str(folder), {"content_type": "summit", "summit_title": "t"},
                           [{"id": "v1", "title": "x"}])


def test_会议计划_按规则选位置(env, tmp_path):
    old, new = paths.legacy_path("pending_meetings"), paths.new_path("pending_meetings")
    folder = tmp_path / "meeting"
    folder.mkdir()
    _remember(folder)
    assert os.path.exists(new) and not os.path.exists(old), "都没有：写新位置"
    before = open(new, "rb").read()
    _put(old, {})
    _remember(folder)
    assert _read(old) and open(new, "rb").read() == before, "两边都有：只写旧位置"
    os.remove(new)
    _put(old, {})
    _remember(folder)
    assert _read(old) and not os.path.exists(new), "只有旧的：写旧位置"


def test_会议计划_同一线程嵌套拿锁不卡死(env):
    done = threading.Event()

    def nested():
        with pending_tasks._locked() as outer:
            with pending_tasks._locked() as inner:
                assert inner == outer
        done.set()

    t = threading.Thread(target=nested, daemon=True)
    t.start()
    assert done.wait(5), "同一线程嵌套 _locked 卡死了"


def test_会议计划_读写时拿着跨进程锁(env, tmp_path):
    _put(paths.legacy_path("pending_meetings"), {})
    done = threading.Event()
    with paths.state_lock("pending_meetings"):
        t = threading.Thread(target=lambda: (pending_tasks.list_pending(tmp_path / "none"), done.set()))
        t.start()
        assert not done.wait(0.3), "锁被拿着时会议计划的读写应该等着"
    assert done.wait(5)
    t.join()


def test_会议计划_收尾不记下路径时按规则选位置(env, tmp_path):
    """任务没记下路径（平时 pending_state_path 是 None）：收尾时按规则现定位置，迁移后写新位置。"""
    import shutil
    old, new = paths.legacy_path("pending_meetings"), paths.new_path("pending_meetings")
    folder = tmp_path / "meeting"
    folder.mkdir()
    _put(old, {})
    _remember(folder)
    os.makedirs(os.path.dirname(new))
    shutil.copy2(old, new)                 # 相当于迁移：拷过去、旧的改名
    os.rename(old, old + ".migrated")
    pending_tasks.finish(str(folder), {"result": {}, "log": []}, None)
    assert next(iter(_read(new).values()))["interrupted"] is False
    assert next(iter(_read(old + ".migrated").values()))["interrupted"] is True
    assert not os.path.exists(old)


# ---------------------------------------------------------------- 笔记洞察的缓存：写哪边

def test_笔记洞察缓存_按规则选位置(env):
    old, new = paths.legacy_path("notes2insight_cache"), paths.new_path("notes2insight_cache")
    activity.record_search("主题一")
    assert os.path.exists(os.path.join(new, "search_history.json")) and not os.path.exists(old)
    assert n2i_pipeline.digest_cache_dir() == os.path.join(new, "digests")
    os.makedirs(old)
    activity.record_search("主题二")
    assert n2i_vault.index_path() == os.path.join(old, "index.json")
    assert n2i_pipeline.digest_cache_dir() == os.path.join(old, "digests")
    assert [h["topic"] for h in _read(os.path.join(old, "search_history.json"))] == ["主题二"]
    assert [h["topic"] for h in _read(os.path.join(new, "search_history.json"))] == ["主题一"]
