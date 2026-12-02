"""云端第 1 步第 2 批：订阅列表的位置、几把跨进程锁的锁目录能由调用方传进来。

两类测试：
- 不传新参数：同一组操作做完，订阅列表文件的位置、逐字节内容、锁文件的位置跟改之前一样。
  「改之前」的结果是在改动前的代码上跑同一组操作录下来的（GOLDEN_*），临时目录换成 <ROOT>。
- 传了新参数：读写只落在给的位置；SPARK_HOME、旧位置、设置文件所在目录下都不出现新文件。
另有：同一份数据不会因为参数不同变成两把锁（同一进程里换锁目录直接报错）。

全部在 tmp_path 里。不联网、不碰真的 ~/.spark 和笔记库。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import types
import unicodedata

import pytest

from core import manifest, paths, settings as core_settings
from core import subscriptions_store as store
from core import summit_dates


# ---------------------------------------------------------------- 公共

@pytest.fixture
def env(tmp_path, monkeypatch):
    """SPARK_HOME、旧位置的根目录、设置文件都在 tmp_path 下的固定位置；去掉测试用的 STORE_PATH，走真正的选位置规则。
    uuid 和时间换成固定的，订阅列表的内容才能逐字节比。"""
    home, repo, settings_dir = tmp_path / "home", tmp_path / "repo", tmp_path / "settings"
    monkeypatch.setenv("SPARK_HOME", str(home))
    monkeypatch.setenv("SPARK_SETTINGS_FILE", str(settings_dir / "settings.json"))
    monkeypatch.setattr(paths, "REPO_DIR", str(repo))
    monkeypatch.setattr(store, "STORE_PATH", None)
    counter = iter(range(1, 1000))
    monkeypatch.setattr(store, "uuid", types.SimpleNamespace(
        uuid4=lambda: types.SimpleNamespace(hex=f"id{next(counter):04d}")))
    monkeypatch.setattr(store, "_now", lambda: "2026-12-02T10:00:00")
    vault = tmp_path / "vault" / "Spark"
    vault.mkdir(parents=True)
    return types.SimpleNamespace(root=tmp_path, home=home, repo=repo, settings_dir=settings_dir, out=str(vault))


def _tree(top) -> list[str]:
    """top 下所有文件（相对路径，排好序）。目录不在返回空表。"""
    out = []
    for dirpath, _dirs, files in os.walk(str(top)):
        for name in files:
            out.append(os.path.relpath(os.path.join(dirpath, name), str(top)).replace(os.sep, "/"))
    return sorted(out)


def _norm(raw: bytes, root) -> bytes:
    return raw.replace(str(root).encode("utf-8"), b"<ROOT>")


def _seed(path: str, out: str) -> None:
    """一条老格式的订阅（没有 kind、folder、ignored_ids、auto_check）：第一次读时 _migrate 补齐并写回。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump([{"id": "old1", "name": "旧订阅", "url": "https://a.example/feed", "category": "杂项",
                    "output_dir": out, "source_type": "rss"}], f, ensure_ascii=False)


def _run_ops(out: str, **where) -> dict:
    """同一组操作。where 为空就是个人版的调用方式（不传新参数）。返回各步的返回值（换掉临时目录前的原样）。"""
    got = {}
    got["list0"] = store.list_all(**where)
    a = store.add(url="https://b.example/rss", name="科技新闻", category="新闻", output_dir=out,
                  source_type="rss", **where)
    b = store.add(url="https://c.example/pod", name="访谈节目", category="播客", output_dir=out,
                  source_type="podcast", kind="podcast", skip_shorts=True, **where)
    got["planned"] = store.planned(out, "科技新闻", "track", **where)
    got["update"] = store.update(a["id"], {"category": "科技", "name": "科技新闻2", "bogus": 1}, **where)
    got["ignore"] = store.ignore(a["id"], ["e1", "e2", "e1", ""], **where)
    got["plan"] = store.set_plan(b["id"], {"mode": "x"}, ["e3"],
                                 [{"role": "user", "content": "hi"}, {"role": "x", "content": "yo"}], **where)
    got["auto"] = store.set_auto_check([a["id"], "old1"], False, **where)
    got["rename"] = store.rename_category("科技", "技术", "track", **where)
    store.touch_checked(b["id"], **where)
    got["delete"] = store.delete("old1", **where)
    got["delete_missing"] = store.delete("nope", **where)
    got["get"] = store.get(a["id"], **where)
    got["podcasts"] = store.list_all("podcast", **where)
    with pytest.raises(store.DuplicateSubscription):
        store.add(url="https://b.example/rss", name="别的名字", category="新闻", output_dir=out,
                  source_type="rss", **where)
    return got


# 在改动前的代码（2a3265d）上跑 _run_ops 录下的订阅列表文件，临时目录换成 <ROOT>。
GOLDEN_FILE = (
    '[\n'
    '  {\n'
    '    "id": "id0001",\n'
    '    "kind": "track",\n'
    '    "url": "https://b.example/rss",\n'
    '    "name": "科技新闻2",\n'
    '    "category": "技术",\n'
    '    "output_dir": "<ROOT>/vault/Spark",\n'
    '    "folder": "<ROOT>/vault/Spark/信息跟进/科技新闻",\n'
    '    "source_type": "rss",\n'
    '    "ignored_ids": [\n'
    '      "e1",\n'
    '      "e2"\n'
    '    ],\n'
    '    "auto_check": false,\n'
    '    "created_at": "2026-12-02T10:00:00",\n'
    '    "skip_shorts": false,\n'
    '    "last_checked_at": null\n'
    '  },\n'
    '  {\n'
    '    "id": "id0002",\n'
    '    "kind": "podcast",\n'
    '    "url": "https://c.example/pod",\n'
    '    "name": "访谈节目",\n'
    '    "category": "播客",\n'
    '    "output_dir": "<ROOT>/vault/Spark",\n'
    '    "folder": "<ROOT>/vault/Spark/访谈节目",\n'
    '    "source_type": "podcast",\n'
    '    "ignored_ids": [\n'
    '      "e3"\n'
    '    ],\n'
    '    "auto_check": true,\n'
    '    "created_at": "2026-12-02T10:00:00",\n'
    '    "skip_shorts": true,\n'
    '    "last_checked_at": "2026-12-02T10:00:00",\n'
    '    "plan": {\n'
    '      "mode": "x",\n'
    '      "updated_at": "2026-12-02T10:00:00"\n'
    '    },\n'
    '    "plan_messages": [\n'
    '      {\n'
    '        "role": "user",\n'
    '        "content": "hi"\n'
    '      },\n'
    '      {\n'
    '        "role": "assistant",\n'
    '        "content": "yo"\n'
    '      }\n'
    '    ]\n'
    '  }\n'
    ']'
).encode("utf-8")

# 同上，各步的返回值（json.dumps(sort_keys=True)，临时目录换成 <ROOT>）的 sha1。
GOLDEN_RESULTS_SHA1 = "ed6154ecec17fc54857a4e4c6ce0fa6d10554503"


def _results_sha1(got: dict, root) -> str:
    raw = json.dumps(got, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha1(_norm(raw, root)).hexdigest()


# ---------------------------------------------------------------- 订阅列表：不传新参数

def test_不传参_新位置_文件和锁跟改之前逐字节相同(env):
    path = os.path.join(str(env.home), "subscriptions.json")
    _seed(path, env.out)
    got = _run_ops(env.out)
    with open(path, "rb") as f:
        assert _norm(f.read(), env.root) == GOLDEN_FILE
    assert _results_sha1(got, env.root) == GOLDEN_RESULTS_SHA1
    assert _tree(env.home) == ["locks/state-subscriptions.lock", "subscriptions.json"]
    assert _tree(env.repo) == []
    assert _tree(env.settings_dir) == []
    assert store.store_path() == path


def test_不传参_旧位置优先_原样保留(env):
    """旧位置（仓库里）有文件：读写都在旧位置，新位置不建；锁照旧在 SPARK_HOME/locks/。"""
    legacy = os.path.join(str(env.repo), "apps", "summit2md", "subscriptions.json")
    _seed(legacy, env.out)
    got = _run_ops(env.out)
    with open(legacy, "rb") as f:
        assert _norm(f.read(), env.root) == GOLDEN_FILE
    assert _results_sha1(got, env.root) == GOLDEN_RESULTS_SHA1
    assert _tree(env.home) == ["locks/state-subscriptions.lock"]
    assert _tree(env.repo) == ["apps/summit2md/subscriptions.json"]
    assert store.store_path() == legacy == paths.resolve("subscriptions")


def test_不传参_STORE_PATH_照旧只用它_不拿跨进程锁(env, monkeypatch):
    p = os.path.join(str(env.root), "fixed", "subs.json")
    monkeypatch.setattr(store, "STORE_PATH", p)
    _seed(p, env.out)
    _run_ops(env.out)
    with open(p, "rb") as f:
        assert _norm(f.read(), env.root) == GOLDEN_FILE
    assert _tree(env.home) == [] and _tree(env.repo) == []


# ---------------------------------------------------------------- 订阅列表：传了位置

def _loc(env, sub="data"):
    base = os.path.join(str(env.root), sub)
    return store.Location(path=os.path.join(base, "subscriptions.json"), lock_dir=os.path.join(base, "state", "locks"))


def test_传了位置_内容相同_只落在给的位置(env, monkeypatch):
    # STORE_PATH 设上也不该用它：显式传的位置优先
    decoy = os.path.join(str(env.root), "decoy", "subs.json")
    monkeypatch.setattr(store, "STORE_PATH", decoy)
    loc = _loc(env)
    _seed(loc.path, env.out)
    got = _run_ops(env.out, location=loc)
    with open(loc.path, "rb") as f:
        assert _norm(f.read(), env.root) == GOLDEN_FILE
    assert _results_sha1(got, env.root) == GOLDEN_RESULTS_SHA1
    assert _tree(os.path.join(str(env.root), "data")) == ["state/locks/state-subscriptions.lock", "subscriptions.json"]
    for top in (env.home, env.repo, env.settings_dir, os.path.dirname(decoy)):
        assert _tree(top) == [], top
    assert store.store_path(loc) == loc.path


def test_传了位置_不读任何全局位置(env, monkeypatch):
    """4.3 节的保险的雏形：全局位置的入口一调就抛错，显式传了位置的整组操作照样跑通。"""
    def boom(*a, **k):
        raise AssertionError("读了全局位置")
    for name in ("spark_home", "resolve", "new_path", "legacy_path", "lock_dir"):
        monkeypatch.setattr(paths, name, boom)
    monkeypatch.setattr(core_settings, "settings_path", boom)
    monkeypatch.setattr(store, "store_path", boom)
    loc = _loc(env)
    _seed(loc.path, env.out)
    _run_ops(env.out, location=loc)


def test_传了位置_改了名也不写全局的取名对照表(env):
    """原名带「 - Videos」会被改名（layout.show_name）；个人版会记进 $SPARK_HOME/state/show-names.json。
    传了位置时不读不写那张表，SPARK_HOME 下不出现文件。"""
    loc = _loc(env)
    first = store.add(url="https://x.example/1", name="同名 - Videos", category="c", output_dir=env.out,
                      source_type="rss", location=loc)
    second = store.add(url="https://x.example/2", name="同名 - Videos", category="c", output_dir=env.out,
                       source_type="rss", location=loc)
    assert (first["name"], second["name"]) == ("同名", "同名 2")
    assert store.planned(env.out, "同名 - Videos", "track", location=loc)[0] == "同名 3"
    assert store.new_show_name(env.out, "频道 - Videos", "series", location=loc) == "频道"
    assert _tree(env.home) == []


def test_不传参_改了名照旧记进取名对照表(env):
    """上一条的对照：不传位置时，改了名照旧记进 $SPARK_HOME/state/show-names.json。"""
    store.add(url="https://x.example/1", name="同名 - Videos", category="c", output_dir=env.out, source_type="rss")
    assert "state/show-names.json" in _tree(env.home)


def test_两个位置互不相见(env):
    a, b = _loc(env, "a"), _loc(env, "b")
    store.add(url="https://x.example/1", name="甲", category="c", output_dir=env.out, source_type="rss", location=a)
    assert store.list_all(location=b) == []
    assert [s["name"] for s in store.list_all(location=a)] == ["甲"]
    assert _tree(env.home) == []
    assert store.list_all() == []


def test_Location_参数要齐(tmp_path):
    with pytest.raises(ValueError):
        store.Location(path="", lock_dir=str(tmp_path))
    with pytest.raises(ValueError):
        store.Location(path=str(tmp_path / "s.json"), lock_dir="")
    rel = store.Location(path="s.json", lock_dir="locks")
    assert os.path.isabs(rel.path) and os.path.isabs(rel.lock_dir)


# ---------------------------------------------------------------- 订阅列表：一份数据一把锁

def test_同一个文件换锁目录_直接报错(env):
    loc = _loc(env)
    store.list_all(location=loc)
    other = store.Location(path=loc.path, lock_dir=os.path.join(str(env.root), "other-locks"))
    with pytest.raises(paths.LockDirConflict):
        store.list_all(location=other)
    assert not os.path.exists(other.lock_dir)


def test_显式位置指到默认文件但锁目录不同_直接报错(env):
    """个人版的默认文件（SPARK_HOME/subscriptions.json）锁在 SPARK_HOME/locks/。同一进程里有人显式传了这个文件、
    却给了别的锁目录：两边的写入就互相看不见了，所以报错。锁目录一样时可以。"""
    store.list_all()
    default_file = paths.resolve("subscriptions")
    with pytest.raises(paths.LockDirConflict):
        store.list_all(location=store.Location(path=default_file, lock_dir=os.path.join(str(env.root), "x")))
    same = store.Location(path=default_file, lock_dir=os.path.join(str(env.home), "locks"))
    assert store.list_all(location=same) == []


def test_显式位置跟默认位置用同一把跨进程锁(env):
    """显式给的锁目录就是默认锁目录时，拿的是同一个锁文件：一边拿着，另一边拿不到。"""
    loc = store.Location(path=os.path.join(str(env.root), "d", "s.json"), lock_dir=os.path.join(str(env.home), "locks"))
    with paths.state_lock("subscriptions"):
        with paths.state_lock("subscriptions", locks_dir=loc.lock_dir, blocking=False) as got:
            assert got is False


def test_显式位置的读改写拿着跨进程锁(env):
    """读改写期间锁文件被占着：别的进程（这里用另开的 fd 模拟）拿不到。"""
    loc = _loc(env)
    seen = []

    def probe(_items):
        with paths.state_lock("subscriptions", locks_dir=loc.lock_dir, blocking=False) as got:
            seen.append(got)
        return []
    orig = store._migrate
    try:
        store._migrate = lambda item: bool(probe([item])) or orig(item)
        _seed(loc.path, env.out)
        store.list_all(location=loc)
    finally:
        store._migrate = orig
    assert seen == [False]


def test_显式位置_多线程并发写不丢(env):
    loc = _loc(env)

    def worker(i):
        store.add(url=f"https://x.example/{i}", name=f"订阅{i}", category="c", output_dir=env.out,
                  source_type="rss", location=loc)
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(store.list_all(location=loc)) == 8


# ---------------------------------------------------------------- paths.state_lock

def test_state_lock_不传_锁文件位置不变(env):
    with paths.state_lock("subscriptions") as got:
        assert got is True
    assert _tree(env.home) == ["locks/state-subscriptions.lock"]


def test_state_lock_传了锁目录_只落在那里(env, tmp_path):
    d = tmp_path / "L"
    with paths.state_lock("subscriptions", locks_dir=str(d)) as got:
        assert got is True
    assert _tree(d) == ["state-subscriptions.lock"]
    assert _tree(env.home) == []
    with pytest.raises(ValueError):
        with paths.state_lock("subscriptions", locks_dir=""):
            pass


# ---------------------------------------------------------------- 处理记录的锁（core/manifest、core/summit_dates）

def _expected_lock_name(folder: str) -> str:
    key = unicodedata.normalize("NFC", os.path.realpath(folder)).casefold()
    return hashlib.sha1(key.encode("utf-8")).hexdigest() + ".lock"


def test_manifest_不传_锁在设置文件旁边_名字不变(env, tmp_path):
    folder = tmp_path / "show"
    folder.mkdir()
    manifest.update(str(folder), lambda m: m.setdefault("x", 1))
    assert _tree(env.settings_dir) == ["locks/" + _expected_lock_name(str(folder))]
    assert _tree(folder) == [".manifest.json"]
    assert _tree(env.home) == []


def test_manifest_传了锁目录_只落在那里(env, tmp_path):
    folder, locks = tmp_path / "show", tmp_path / "public" / "state" / "locks"
    folder.mkdir()
    manifest.update(str(folder), lambda m: m.setdefault("x", 1), locks_dir=str(locks))
    manifest.save(str(folder), manifest.load(str(folder)), locks_dir=str(locks))
    res = manifest.reserve_row(str(folder), "e1", name=lambda r: f"{r:02d}", locks_dir=str(locks))
    manifest.release_row(str(folder), res, locks_dir=str(locks))
    with manifest.manifest_lock(str(folder), locks_dir=str(locks)):
        pass
    assert _tree(locks) == [_expected_lock_name(str(folder))]
    assert _tree(env.settings_dir) == [] and _tree(env.home) == []
    assert manifest.load(str(folder))["x"] == 1


def test_manifest_传了锁目录_不读设置(env, tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("读了全局设置")
    monkeypatch.setattr(core_settings, "settings_path", boom)
    monkeypatch.setattr(manifest, "lock_dir", boom)
    folder = tmp_path / "show"
    folder.mkdir()
    manifest.update(str(folder), lambda m: m.setdefault("x", 1), locks_dir=str(tmp_path / "L"))


def test_manifest_同一个文件夹换锁目录_直接报错(env, tmp_path):
    folder = tmp_path / "show"
    folder.mkdir()
    manifest.update(str(folder), lambda m: m.setdefault("x", 1), locks_dir=str(tmp_path / "L1"))
    with pytest.raises(paths.LockDirConflict):
        manifest.update(str(folder), lambda m: m.setdefault("y", 1), locks_dir=str(tmp_path / "L2"))
    with pytest.raises(paths.LockDirConflict):
        manifest.update(str(folder), lambda m: m.setdefault("y", 1))   # 默认锁目录也不行
    assert not (tmp_path / "L2").exists()
    # 同一个锁目录换个写法（多一个 ./）还是同一把
    manifest.update(str(folder), lambda m: m.setdefault("z", 1), locks_dir=str(tmp_path / "." / "L1"))


def test_manifest_默认之后显式换目录_也报错(env, tmp_path):
    folder = tmp_path / "show"
    folder.mkdir()
    manifest.update(str(folder), lambda m: m.setdefault("x", 1))
    with pytest.raises(paths.LockDirConflict):
        manifest.update(str(folder), lambda m: m.setdefault("y", 1), locks_dir=str(tmp_path / "L"))
    # 显式给的正好是默认锁目录：同一把，可以
    manifest.update(str(folder), lambda m: m.setdefault("y", 1), locks_dir=manifest.lock_dir())


def test_manifest_嵌套时_里层不另开锁(env, tmp_path):
    """外层拿着锁，里层传了同一个锁目录：沿用外层那把（可重入），不报错；传了别的目录报错。"""
    folder, locks = tmp_path / "show", tmp_path / "L"
    folder.mkdir()
    with manifest.manifest_lock(str(folder), locks_dir=str(locks)):
        manifest.update(str(folder), lambda m: m.setdefault("x", 1), locks_dir=str(locks))
        manifest.update(str(folder), lambda m: m.setdefault("y", 1))   # 不传：沿用外层
        with pytest.raises(paths.LockDirConflict):
            manifest.update(str(folder), lambda m: m.setdefault("z", 1), locks_dir=str(tmp_path / "other"))
    assert _tree(locks) == [_expected_lock_name(str(folder))]
    assert _tree(env.settings_dir) == []


def test_summit_dates_传了锁目录_只落在那里(env, tmp_path):
    folder, locks = tmp_path / "meeting", tmp_path / "L"
    folder.mkdir()
    manifest.save(str(folder), {"entries": {}}, locks_dir=str(locks))
    got = summit_dates.set_manual(str(folder), "2026-11-01", "2026-11-02", locks_dir=str(locks))
    assert got and got["source"] == "manual"
    assert _tree(locks) == [_expected_lock_name(str(folder))]
    assert _tree(env.settings_dir) == []


def test_summit_dates_不传_锁位置不变(env, tmp_path):
    folder = tmp_path / "meeting"
    folder.mkdir()
    manifest.save(str(folder), {"entries": {}})
    summit_dates.set_manual(str(folder), "2026-11-01")
    assert _tree(env.settings_dir) == ["locks/" + _expected_lock_name(str(folder))]


# ---------------------------------------------------------------- tracking.check 往下传

def test_check_传了位置_订阅列表和处理记录的锁都落在给的位置(env, tmp_path, monkeypatch):
    from apps.summit import tracking
    loc = _loc(env)
    locks = str(tmp_path / "data" / "state" / "locks")
    sub = store.add(url="https://x.example/feed", name="信息源", category="c", output_dir=env.out,
                    source_type="rss", location=loc)
    folder = sub["folder"]
    os.makedirs(folder)
    with open(os.path.join(folder, ".manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"entries": {"a": {"ok": True, "entry": {"id": "a", "title": "A"}}}}, f)
    monkeypatch.setattr(tracking, "list_entries", lambda s, recent=0: {
        "entries": [{"id": "a", "title": "A", "categories": ["x"]}, {"id": "b", "title": "B"}]})
    res = tracking.check(sub, fresh=True, subscriptions=loc, manifest_locks_dir=locks)
    assert res["error"] is None and res["new_count"] == 1
    assert store.get(sub["id"], location=loc)["last_checked_at"]
    assert manifest.load(folder)["entries"]["a"]["entry"]["categories"] == ["x"]
    assert sorted(_tree(locks)) == sorted(["state-subscriptions.lock", _expected_lock_name(folder)])
    assert _tree(env.home) == [] and _tree(env.settings_dir) == [] and _tree(env.repo) == []


def test_check_两个新参数只传一个_报错(env, tmp_path):
    from apps.summit import tracking
    loc = _loc(env)
    sub = {"id": "s", "url": "https://x.example/feed", "folder": str(tmp_path / "f"), "source_type": "rss"}
    with pytest.raises(ValueError):
        tracking.check(sub, subscriptions=loc)
    with pytest.raises(ValueError):
        tracking.check(sub, manifest_locks_dir=str(tmp_path / "L"))
    assert _tree(env.home) == [] and _tree(env.settings_dir) == []


def test_check_不传_照旧用默认位置(env, tmp_path, monkeypatch):
    from apps.summit import tracking
    sub = store.add(url="https://x.example/feed", name="信息源", category="c", output_dir=env.out, source_type="rss")
    folder = sub["folder"]
    os.makedirs(folder)
    with open(os.path.join(folder, ".manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"entries": {"a": {"ok": True, "entry": {"id": "a", "title": "A"}}}}, f)
    monkeypatch.setattr(tracking, "list_entries", lambda s, recent=0: {
        "entries": [{"id": "a", "title": "A", "categories": ["x"]}]})
    res = tracking.check(sub, fresh=True)
    assert res["error"] is None
    assert store.get(sub["id"])["last_checked_at"]
    assert _tree(env.home) == ["locks/state-subscriptions.lock", "subscriptions.json"]
    assert _tree(env.settings_dir) == ["locks/" + _expected_lock_name(folder)]
