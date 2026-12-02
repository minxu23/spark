"""D5：独立启动入口 spark-server（server/）。

- 挡住所有 macOS 专有模块的导入、平台当成 linux：服务照样组装起来，/api/v1/ 和现有网页的接口照常回答（子进程里跑，
  测试进程里已经导入过的模块不会再走导入钩子）；数据线同步插件跳过并记一行日志；
- spark.py 的 main 和 spark-server 的 main（默认配置）：挂的 app、后台服务的调用顺序、端口都一样；
- 配置的优先级：命令行 > 环境变量 > $SPARK_HOME/server.json > 默认值；
- 可选插件导入或启动失败：跳过并记一行日志；必需插件导入失败：往外抛；
- Mac 客户端用 bin/spark-server 启动。

都不监听端口：run_simple 换成替身；子进程只用 Flask 的测试客户端。
"""

import json
import logging
import os
import pathlib
import site
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server import config as server_config  # noqa: E402
from server import plugins as server_plugins  # noqa: E402
from core.services import covers as covers_service  # noqa: E402

# macOS 专有的 Python 模块：pyobjc 的各个框架、钥匙串、已经去掉的 mlx（T3），
# 以及 requirements.txt 里只在 darwin/arm64 上装的 imageio_ffmpeg。
# 不挡 _scproxy：它是标准库 urllib.request 在 sys.platform == "darwin" 时自己导入的，Linux 上标准库不导入它；
# 这里没改 sys.platform（改了标准库其他地方会走错分支），挡它只会挡住标准库本身。
MACOS_ONLY = ("objc", "AppKit", "Foundation", "Cocoa", "Quartz", "CoreFoundation", "CoreServices",
              "Security", "Photos", "Vision", "ScriptingBridge", "LaunchServices", "PyObjCTools",
              "mlx", "mlx_whisper", "mlx_lm", "imageio_ffmpeg")

_CHILD = r'''
import importlib.abc, json, os, socket, sys

BLOCK = set(json.loads(os.environ["SPARK_TEST_BLOCK"]))
tried = []

class Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in BLOCK:
            tried.append(name)
            raise ImportError(f"测试里挡住了 macOS 专有模块：{name}")
        return None

sys.meta_path.insert(0, Blocker())
for n in list(sys.modules):
    if n.split(".")[0] in BLOCK:
        del sys.modules[n]
try:
    import objc  # noqa: F401
    blocker_works = False
except ImportError:
    blocker_works = True
tried.clear()

# 不许联网：只放行回环地址
_connect = socket.socket.connect
def _guarded(self, addr):
    host = addr[0] if isinstance(addr, tuple) else ""
    if isinstance(addr, tuple) and not (host in ("localhost", "::1") or str(host).startswith("127.")):
        raise OSError(f"测试里不许联网：{host}")
    return _connect(self, addr)
socket.socket.connect = _guarded

import core.paths
core.paths.REPO_DIR = os.environ["SPARK_TEST_REPO"]   # 旧位置的状态文件也指到临时目录
from server import plugins
plugins.PLATFORM = "linux"
from server import config, server
cfg = config.load([])
built = server.build(cfg)

from werkzeug.test import Client
c = Client(built.application)
h = {"Host": "127.0.0.1:8760"}
codes = {}
bodies = {}
for path in ("/api/v1/health", "/api/v1/info", "/api/v1/tasks", "/", "/api/apps", "/api/activity",
             "/settings", "/summit/", "/summit/api/env", "/insight/", "/insight/api/env", "/notes/", "/notes/api/env",
             "/read/", "/review/"):
    r = c.get(path, headers=h)
    codes[path] = r.status_code
    if path.startswith("/api/"):
        bodies[path] = r.get_json(silent=True)
print("RESULT " + json.dumps({
    "blocker_works": blocker_works,
    "tried": tried,
    "loaded_blocked": sorted(n for n in sys.modules if n.split(".")[0] in BLOCK),
    "plugins": built.plugin_names,
    "mounts": sorted(built.mounts),
    "codes": codes,
    "bodies": bodies,
}, ensure_ascii=False))
'''


def _child_env(tmp_path, block=MACOS_ONLY) -> dict:
    home = tmp_path / "home"
    vault = tmp_path / "vault"
    fake_home = tmp_path / "user"
    for d in (home, vault / "Spark", fake_home, tmp_path / "repo"):   # 书架页要笔记库里有 Spark 目录
        d.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("SPARK_")}
    env.update({
        "HOME": str(fake_home),               # ~/.spark/keys 这类按 ~ 算的路径也落到临时目录
        "PYTHONUSERBASE": site.getuserbase(),  # 换了 HOME 以后照样找得到装在用户目录里的依赖（yt_dlp 等）
        "SPARK_HOME": str(home),
        "SPARK_SETTINGS_FILE": str(home / "settings.json"),
        "SPARK_VAULT": str(vault),
        "SPARK_NO_BROWSER": "1",
        "SPARK_TEST_REPO": str(tmp_path / "repo"),
        "SPARK_TEST_BLOCK": json.dumps(list(block)),
        "PYTHONPATH": str(ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


def _run_child(tmp_path, block=MACOS_ONLY):
    p = subprocess.run([sys.executable, "-c", _CHILD], cwd=str(ROOT), env=_child_env(tmp_path, block),
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180)
    line = next((ln for ln in p.stdout.splitlines() if ln.startswith("RESULT ")), None)
    assert p.returncode == 0 and line, f"子进程失败（{p.returncode}）：\n{p.stderr[-3000:]}"
    return json.loads(line[len("RESULT "):]), p.stderr


def test_挡住macOS专有模块_平台当成linux_服务能组装并通过接口测试(tmp_path):
    out, err = _run_child(tmp_path)
    assert out["blocker_works"] is True
    assert out["loaded_blocked"] == []
    assert out["plugins"] == ["summit", "notes", "read", "review"]
    assert out["mounts"] == ["/api/v1", "/insight", "/notes", "/read", "/review", "/summit"]
    assert "插件 cable 没加载：只在 darwin 上用，当前平台是 linux" in err
    bad = {p: c for p, c in out["codes"].items() if c != 200}
    assert bad == {}, bad
    b = out["bodies"]
    assert b["/api/v1/health"] == {"ok": True}
    assert b["/api/v1/info"]["entry"] == "local" and "format_version" in b["/api/v1/info"]
    assert b["/api/v1/tasks"] == {"tasks": []}
    assert {a["key"] for a in b["/api/apps"]} == {"summit", "podcast", "track", "notes", "review"}
    assert b["/api/activity"]["jobs"] == 0


def test_挡导入的钩子真的会挡_有人导入专有模块时子进程起不来(tmp_path):
    """反向核对：把 flask 也算进「挡住」的名单，组装必然失败——说明钩子确实在导入路径上。"""
    p = subprocess.run([sys.executable, "-c", _CHILD], cwd=str(ROOT),
                       env=_child_env(tmp_path, MACOS_ONLY + ("flask",)),
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180)
    assert p.returncode != 0
    assert "测试里挡住了 macOS 专有模块：flask" in p.stderr


# ---------------------------------------------------------------- spark.py 和 spark-server 一样

@pytest.fixture
def spies(monkeypatch):
    """后台服务和监听都换成记录调用的替身。返回调用记录（按顺序）。"""
    import atexit
    import signal

    import spark
    from core import jobs as core_jobs
    from server import server

    calls = []

    def spy(label):
        return lambda *a, **k: calls.append(label)

    monkeypatch.setenv("SPARK_NO_BROWSER", "1")
    monkeypatch.delenv("SPARK_PORT", raising=False)
    monkeypatch.delenv("SPARK_HOST", raising=False)
    monkeypatch.delenv("SPARK_PLUGINS", raising=False)
    monkeypatch.delenv("SPARK_DEVICE_ENTRY", raising=False)
    monkeypatch.setattr(server_plugins, "PLATFORM", "darwin")
    for obj, name, label in [
        (core_jobs.REGISTRY, "enable_persistence", "jobs.enable_persistence"),
        (server, "_start_vault_events", "vault_events"),
        (spark.model_catalog, "start_background_refresh", "model_catalog.start_background_refresh"),
        (spark.remote_tasks, "start", "remote_tasks.start"),
        (spark.cable_sync, "configure", "cable_sync.configure"),
        (spark.cable_sync, "start_auto", "cable_sync.start_auto"),
        (spark.cleanup, "start_auto", "cleanup.start_auto"),
        (spark.search_index, "start_background_refresh", "search_index.start_background_refresh"),
        (spark.related_store, "refresh_async", "related_store.refresh_async"),
        (covers_service, "start_background_refresh", "covers.start_background_refresh"),
        (spark.device_entry, "start", "device_entry.start"),
        (atexit, "register", "atexit.register"),
        (signal, "signal", "signal.signal"),
    ]:
        monkeypatch.setattr(obj, name, spy(label))
    monkeypatch.setattr(server, "run_simple",
                        lambda host, port, app, **k: calls.append(("run_simple", host, port, app, k)))
    return calls


# 改前 spark.py main() 的调用顺序（c7142f1）
EXPECTED_CALLS = [
    "jobs.enable_persistence", "atexit.register", "vault_events", "model_catalog.start_background_refresh",
    "remote_tasks.start", "cable_sync.configure", "cable_sync.start_auto", "cleanup.start_auto",
    "search_index.start_background_refresh", "related_store.refresh_async",
    "covers.start_background_refresh",  # 第 3a 批：来源封面后台补拉
    "device_entry.start",
    "atexit.register", "signal.signal",
]


def _split(calls):
    runs = [c for c in calls if isinstance(c, tuple)]
    assert len(runs) == 1
    return [c for c in calls if not isinstance(c, tuple)], runs[0]


def test_spark_py和server默认配置_挂的app_后台服务_端口都一样(spies):
    import spark
    from server import server

    spark.main()
    old_calls, old_run = _split(spies)
    spies.clear()
    assert server.main([]) == 0
    new_calls, new_run = _split(spies)

    assert old_calls == new_calls == EXPECTED_CALLS
    assert old_run[1:3] == new_run[1:3] == ("127.0.0.1", 8760)
    assert old_run[4] == new_run[4] == {"threaded": True, "use_reloader": False}
    assert old_run[3] is spark.application
    # 两边挂的东西一样：同一组前缀，网页 app 是同一个模块对象的 app
    new_app = new_run[3]
    assert sorted(new_app.mounts) == sorted(spark.application.mounts) \
        == ["/api/v1", "/insight", "/notes", "/read", "/review", "/summit"]
    for prefix in ("/summit", "/insight", "/notes", "/read", "/review"):
        assert new_app.mounts[prefix] is spark.application.mounts[prefix]
    assert new_app.app is spark.application.app is spark.hub
    assert spark.BUILT.plugin_names == list(server_plugins.DEFAULT)
    assert spark.reader_server.busy_jobs is spark._job_count


def test_配置关掉设备入口_不起设备入口(spies, capsys):
    from server import server
    assert server.main(["--no-device-entry", "--port", "8799"]) == 0
    calls, run = _split(spies)
    assert "device_entry.start" not in calls
    assert run[1:3] == ("127.0.0.1", 8799)
    assert "设备入口没启动：运行配置里关掉了" in capsys.readouterr().err


def test_插件配置只挂选中的_不选cable就不起数据线同步(spies):
    from server import server
    assert server.main(["--plugins", "summit,read"]) == 0
    calls, run = _split(spies)
    assert "cable_sync.configure" not in calls and "cable_sync.start_auto" not in calls
    assert sorted(run[3].mounts) == ["/api/v1", "/read", "/summit"]


def test_配置写错_main返回2_不起服务(spies, capsys):
    from server import server
    assert server.main(["--host", "0.0.0.0"]) == 2
    assert server.main(["--plugins", "summit,nope"]) == 2
    assert spies == []
    err = capsys.readouterr().err
    assert "只能是本机地址" in err and "不认识的插件：nope" in err


def test_bin_启动脚本_能运行_help(tmp_path):
    p = subprocess.run([sys.executable, str(ROOT / "bin" / "spark-server"), "--help"], cwd=str(tmp_path),
                       env=_child_env(tmp_path), stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       timeout=60)
    assert p.returncode == 0, p.stderr
    assert "--plugins" in p.stdout and "--no-device-entry" in p.stdout
    assert os.access(ROOT / "bin" / "spark-server", os.X_OK)


# ---------------------------------------------------------------- 配置的优先级

def _home(tmp_path, data=None):
    home = tmp_path / "h"
    home.mkdir(exist_ok=True)
    if data is not None:
        (home / "server.json").write_text(json.dumps(data), encoding="utf-8")
    return home


def test_配置_都没给时是默认值_跟以前一样(tmp_path):
    cfg = server_config.load([], {"SPARK_HOME": str(_home(tmp_path))})
    assert (cfg.host, cfg.port, cfg.device_entry, cfg.plugins, cfg.open_browser) == \
        ("127.0.0.1", 8760, True, None, True)
    assert set(cfg.sources.values()) == {"default", "env"} and cfg.sources["spark_home"] == "env"


def test_配置_文件压过默认_环境变量压过文件_命令行压过环境变量(tmp_path):
    home = _home(tmp_path, {"port": 9001, "host": "localhost", "device_entry": False,
                            "plugins": ["summit"], "open_browser": False})
    env = {"SPARK_HOME": str(home)}
    cfg = server_config.load([], env)
    assert (cfg.port, cfg.host, cfg.device_entry, cfg.plugins, cfg.open_browser) == \
        (9001, "localhost", False, ("summit",), False)
    assert cfg.sources["port"] == "file"

    env.update({"SPARK_PORT": "9002", "SPARK_HOST": "::1", "SPARK_DEVICE_ENTRY": "on",
                "SPARK_PLUGINS": "notes, read"})
    cfg = server_config.load([], env)
    assert (cfg.port, cfg.host, cfg.device_entry, cfg.plugins) == (9002, "::1", True, ("notes", "read"))
    assert cfg.sources["port"] == "env"

    cfg = server_config.load(["--port", "9003", "--host", "127.0.0.1", "--no-device-entry",
                              "--plugins", "review", "--no-browser"], env)
    assert (cfg.port, cfg.host, cfg.device_entry, cfg.plugins, cfg.open_browser) == \
        (9003, "127.0.0.1", False, ("review",), False)
    assert cfg.sources["port"] == "cli"


def test_配置_spark_home_命令行压过环境变量_读的是那个目录的server_json(tmp_path):
    a = _home(tmp_path, {"port": 9100})
    b = tmp_path / "b"
    b.mkdir()
    (b / "server.json").write_text('{"port": 9200}', encoding="utf-8")
    cfg = server_config.load(["--spark-home", str(b)], {"SPARK_HOME": str(a)})
    assert cfg.spark_home == str(b) and cfg.port == 9200
    assert server_config.load([], {"SPARK_HOME": str(a)}).port == 9100


def test_配置_SPARK_NO_BROWSER_有值就不开_跟以前一样(tmp_path):
    env = {"SPARK_HOME": str(_home(tmp_path)), "SPARK_NO_BROWSER": "0"}
    assert server_config.load([], env).open_browser is False
    env["SPARK_NO_BROWSER"] = ""
    assert server_config.load([], env).open_browser is True


@pytest.mark.parametrize("data, argv, env, msg", [
    ({"prot": 1}, [], {}, "不认识的项：prot"),
    ({"host": "0.0.0.0"}, [], {}, "只能是本机地址"),
    ({}, ["--host", "192.168.1.2"], {}, "只能是本机地址"),
    ({}, [], {"SPARK_PORT": "abc"}, "应该是端口号"),
    ({}, [], {"SPARK_PORT": "70000"}, "超出范围"),
    ({}, [], {"SPARK_DEVICE_ENTRY": "maybe"}, "应该是开或关"),
    ({"plugins": "summit"}, [], {}, None),
    ({"plugins": [1]}, [], {}, "应该是插件名的列表"),
])
def test_配置_写错了报清楚(tmp_path, data, argv, env, msg):
    env = dict(env, SPARK_HOME=str(_home(tmp_path, data)))
    if msg is None:
        assert server_config.load(argv, env).plugins == ("summit",)
        return
    with pytest.raises(server_config.ConfigError, match=msg):
        server_config.load(argv, env)


def test_配置_server_json写坏了报文件路径(tmp_path):
    home = _home(tmp_path)
    (home / "server.json").write_text("{坏", encoding="utf-8")
    with pytest.raises(server_config.ConfigError, match="server.json 读不出来"):
        server_config.load([], {"SPARK_HOME": str(home)})


# ---------------------------------------------------------------- 插件

def test_可选插件导入失败_跳过并记一行日志(monkeypatch, caplog):
    reg = dict(server_plugins.REGISTRY)
    reg["broken"] = server_plugins.Plugin("broken", "server_no_such_module_d5")
    monkeypatch.setattr(server_plugins, "REGISTRY", reg)
    with caplog.at_level(logging.WARNING, logger="spark.server"):
        loaded = server_plugins.load(("broken", "read"))
    assert [i.plugin.name for i in loaded] == ["read"]
    assert "插件 broken 没加载：导入 server_no_such_module_d5 失败（ModuleNotFoundError" in caplog.text


def test_必需插件导入失败_往外抛(monkeypatch):
    reg = dict(server_plugins.REGISTRY)
    reg["broken"] = server_plugins.Plugin("broken", "server_no_such_module_d5", required=True)
    monkeypatch.setattr(server_plugins, "REGISTRY", reg)
    with pytest.raises(ModuleNotFoundError):
        server_plugins.load(("broken",))


def test_可选插件启动出错_跳过并记一行日志_后面的照起(monkeypatch, caplog):
    started = []

    def boom(_mod):
        raise RuntimeError("没有 xcrun")
    a = server_plugins.Plugin("a", "json", start=boom)
    b = server_plugins.Plugin("b", "json", start=lambda m: started.append(m.__name__))
    with caplog.at_level(logging.WARNING, logger="spark.server"):
        server_plugins.start_all([server_plugins.Loaded(a, json), server_plugins.Loaded(b, json)])
    assert started == ["json"]
    assert "插件 a 的后台服务没启动（RuntimeError: 没有 xcrun）" in caplog.text


def test_插件表_默认就是改前spark_py加载的那些():
    assert server_plugins.DEFAULT == ("summit", "notes", "read", "review", "cable")
    reg = server_plugins.REGISTRY
    assert {n: (reg[n].module, reg[n].mount) for n in server_plugins.DEFAULT} == {
        "summit": ("apps.summit.server", "/summit"),
        "notes": ("apps.insight.server", "/insight"),
        "read": ("apps.read.server", "/read"),
        "review": ("apps.review.server", "/review"),
        "cable": ("core.cable_sync", ""),
    }
    assert reg["cable"].platforms == ("darwin",) and not reg["cable"].required
    assert all(reg[n].required for n in ("summit", "notes", "read", "review"))
    # /notes 是老路径：同一个 app 再挂一次（Mac App 和 web/ 改完以后删）
    assert reg["notes"].legacy_mounts == ("/notes",)
    assert all(not reg[n].legacy_mounts for n in ("summit", "read", "review", "cable"))


# ---------------------------------------------------------------- Mac 客户端

def test_Mac客户端用新入口启动():
    src = (ROOT / "apps" / "macos" / "Sources" / "Spark" / "SparkServer.swift").read_text(encoding="utf-8")
    assert '"exec python3 bin/spark-server"' in src
    assert '"exec python3 spark.py"' not in src
