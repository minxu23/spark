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
from apps.summit import pending_tasks
from apps.insight import activity, pipeline as n2i_pipeline, vault as n2i_vault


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

def test_spark_home_的先后(tmp_path):
    """用环境字典推导，不动进程级的 SPARK_HOME / SPARK_SETTINGS_FILE（删掉它们会让后台线程的锁落到真的 ~/.spark）。"""
    real_home = os.path.expanduser("~/.spark")
    env = {}
    assert paths.spark_home(env) == real_home
    assert core_settings.settings_path(env) == os.path.join(real_home, "settings.json")
    env["SPARK_SETTINGS_FILE"] = str(tmp_path / "s" / "settings.json")
    assert paths.spark_home(env) == str(tmp_path / "s"), "只设了设置文件：状态跟着设置文件走"
    env["SPARK_HOME"] = str(tmp_path / "h")
    assert paths.spark_home(env) == str(tmp_path / "h"), "SPARK_HOME 压过设置文件所在目录"
    assert core_settings.settings_path(env) == str(tmp_path / "s" / "settings.json"), "设置文件仍以 SPARK_SETTINGS_FILE 为准"
    del env["SPARK_SETTINGS_FILE"]
    assert core_settings.settings_path(env) == str(tmp_path / "h" / "settings.json"), "只设 SPARK_HOME：设置文件在它下面"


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
    from apps.summit import subscriptions_store as legacy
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
    old, new = paths.legacy_path("insight_cache"), paths.new_path("insight_cache")
    activity.record_search("主题一")
    assert os.path.exists(os.path.join(new, "search_history.json")) and not os.path.exists(old)
    assert n2i_pipeline.digest_cache_dir() == os.path.join(new, "digests")
    os.makedirs(old)
    activity.record_search("主题二")
    assert n2i_vault.index_path() == os.path.join(old, "index.json")
    assert n2i_pipeline.digest_cache_dir() == os.path.join(old, "digests")
    assert [h["topic"] for h in _read(os.path.join(old, "search_history.json"))] == ["主题二"]
    assert [h["topic"] for h in _read(os.path.join(new, "search_history.json"))] == ["主题一"]


# ---------------------------------------------------------------- 测试隔离保险

def test_锁目录落到真的_home_下会报错(tmp_path, monkeypatch):
    """conftest 包了两个 lock_dir：目录在「真实 home」的 .spark 里就抛错。
    把 conftest 预先算好的真实目录改成临时目录来构造，不碰真的 ~/.spark。"""
    import conftest
    fake_spark = tmp_path / "fakehome" / ".spark"
    monkeypatch.setattr(conftest, "_REAL_SPARK_DIR", os.path.realpath(str(fake_spark)))
    monkeypatch.setenv("SPARK_HOME", str(fake_spark))
    monkeypatch.setenv("SPARK_SETTINGS_FILE", str(fake_spark / "settings.json"))
    from core import manifest
    for fn in (manifest.lock_dir, paths.lock_dir):
        with pytest.raises(RuntimeError, match="fakehome"):
            fn()
    with pytest.raises(RuntimeError):
        with paths.state_lock("subscriptions"):
            pass
    with pytest.raises(RuntimeError):
        with manifest.manifest_lock(str(tmp_path)):
            pass
    assert not fake_spark.exists(), "报错前不建目录"


def test_HOME_指到临时目录时保险仍认得真的_spark(tmp_path, monkeypatch):
    """保险不读 HOME：用例改了 HOME，指向真的 ~/.spark 的锁目录照样被拦。"""
    import conftest
    real = conftest._REAL_SPARK_DIR
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SPARK_HOME", real)   # 只是字符串，不建任何文件
    monkeypatch.setenv("SPARK_SETTINGS_FILE", os.path.join(real, "settings.json"))
    from core import manifest
    with pytest.raises(RuntimeError):
        manifest.lock_dir()
    with pytest.raises(RuntimeError):
        paths.lock_dir()


def test_锁目录在临时目录时不报错(tmp_path):
    from core import manifest
    assert manifest.lock_dir().startswith(str(tmp_path))
    assert paths.lock_dir().startswith(str(tmp_path))


# ---------------------------------------------------------------- 旧名的缓存目录自动改名

def test_旧名缓存目录被搬到新位置(env):
    old_dir = os.path.join(paths.spark_home(), *paths.HOME_RENAMES["insight_cache"].split("/"))
    os.makedirs(old_dir)
    with open(os.path.join(old_dir, "index.json"), "w") as f:
        f.write("{}")
    new = paths.resolve("insight_cache")
    assert new == paths.new_path("insight_cache")
    assert os.path.isfile(os.path.join(new, "index.json")) and not os.path.exists(old_dir)


def test_新位置已有时旧名缓存目录原样保留(env):
    old_dir = os.path.join(paths.spark_home(), *paths.HOME_RENAMES["insight_cache"].split("/"))
    os.makedirs(old_dir)
    os.makedirs(paths.new_path("insight_cache"))
    assert paths.resolve("insight_cache") == paths.new_path("insight_cache")
    assert os.path.isdir(old_dir)


def test_旧名目录不存在时什么也不做(env):
    assert paths.resolve("insight_cache") == paths.new_path("insight_cache")
    assert not os.path.exists(paths.new_path("insight_cache"))
