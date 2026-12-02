"""spark-server：Spark 服务的启动入口（D5）。

    bin/spark-server [--port 8760] [--plugins summit,notes,read,review] [--no-device-entry] ...
    python3 -m server ...
    python3 spark.py              （兼容壳：同一个入口，全用默认值）

分三步：读配置（server/config）→ 组装网页（build：落地页 + 插件 + /api/v1/）
→ 起后台服务并开始监听（run）。spark.py 和 bin/spark-server 走的都是 build 和 run。
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from typing import Any, Optional

from werkzeug.serving import run_simple

from server import config as server_config
from server import plugins as server_plugins

log = logging.getLogger("spark.server")


@dataclass
class Built:
    application: Any                          # 整个 WSGI 应用（DispatcherMiddleware）
    hub: Any                                  # 落地页那个 Flask 应用
    loaded: list                              # [plugins.Loaded, ...]
    mounts: dict                              # 前缀 → 子应用

    @property
    def plugin_names(self) -> list[str]:
        return [item.plugin.name for item in self.loaded]


def build(cfg: server_config.ServerConfig) -> Built:
    """组装网页：落地页 + 按配置加载的插件 + /api/v1/。只 import 和挂载，不起线程、不监听。"""
    from werkzeug.middleware.dispatcher import DispatcherMiddleware

    from core.api_v1 import app as api_v1
    from server import hub

    loaded = server_plugins.load(cfg.plugins)
    server_plugins.attach_all(loaded)
    mounts = {item.plugin.mount: item.module.app for item in loaded if item.plugin.mount}
    # 老前缀（/notes）挂同一个 app 对象：GET、POST 原样到 app，不经转发（server/plugins.py）
    for item in loaded:
        if item.plugin.mount:
            for prefix in item.plugin.legacy_mounts:
                mounts[prefix] = item.module.app
    # 决定 8：本机入口加挂 /api/v1/，防护是本机来源检查，不要求令牌（core/api_v1/app.py）
    mounts["/api/v1"] = api_v1.create_app(api_v1.LOCAL)
    return Built(DispatcherMiddleware(hub.hub, mounts), hub.hub, loaded, mounts)


def _start_vault_events() -> None:
    from core import github_sync, vault_events
    github_sync.subscribe_vault_events()
    vault_events.start()


def run(cfg: server_config.ServerConfig, built: Built) -> None:
    """起后台服务，然后在 cfg.host:cfg.port 上监听（阻塞到服务停掉）。"""
    import atexit
    import signal
    import threading
    import time

    from core import cleanup
    from core import github_sync
    from core import jobs as core_jobs
    from core import model_catalog
    from core import related_store
    from core import remote_tasks
    from core import search_index
    from core.api_v1 import device as device_entry
    from core.services import direct as services_direct

    url = f"http://{cfg.host}:{cfg.port}"
    print(f"Spark：{url}\n  /summit/  会议整理、播客订阅、信息订阅\n  /insight/ 洞察分析（老路径 /notes/ 照常可用）\n  /read/    在网页里读 Spark 产物\n  按 Ctrl+C 停止")

    if cfg.open_browser:
        import webbrowser
        threading.Thread(target=lambda: (time.sleep(1.2), webbrowser.open(url)),
                         daemon=True).start()
    # 任务记录落盘（C5，core/job_store）：在任何任务能启动之前打开，把上次没跑完的读回来标成「中断」。
    # 库打不开只记日志，任务照旧只在内存里。正常退出（包括 SIGTERM 走的 SystemExit）时写完最后的改动
    core_jobs.REGISTRY.enable_persistence()
    atexit.register(core_jobs.REGISTRY.disable_persistence)
    # 「笔记库变了」的通知（core/vault_events）：登记自动同步、补标签、相关推荐重算，再开分发线程
    _start_vault_events()
    # 模型下拉框里的 Anthropic 模型列表每天联网刷新一次
    model_catalog.start_background_refresh()
    # 手机上添加的任务：设置里开了才会去 GitHub 看，没开就空转
    # 手机任务直接调服务函数（core/services/direct，决定 6）
    remote_tasks.start(services_direct.DIRECT)
    # 插件的后台服务（数据线同步：只在 Mac 上，见 server/plugins）
    server_plugins.start_all(built.loaded)
    # 定期清理：按设置每周或每月一次，只清确定没人用的图片（关了就空转）
    cleanup.start_auto()
    # 阅读页搜索用的全文索引：后台建或刷新一次（没建好之前搜索照旧逐个文件扫）
    try:
        search_index.start_background_refresh()
    except Exception as e:   # noqa: BLE001  索引起不来不能让服务起不来；搜索照旧逐个文件扫
        print(f"全文索引没启动：{e}", file=sys.stderr)
    # 相关推荐（Spark/.related.json）：后台看一眼笔记库，有变化就重算；出错只记一行，不影响服务
    related_store.refresh_async()
    # 来源封面（SPARK_HOME/cache/covers/）：后台补一轮缺的封面，不阻塞启动
    try:
        from core.services import covers as covers_service
        covers_service.start_background_refresh()
    except Exception as e:   # noqa: BLE001
        print(f"来源封面后台刷新没启动：{e}", file=sys.stderr)
    # 设备入口（决定 8）：配置允许、并且设置里 device_entry.enabled 开了才起；局域网另一个端口，只有 /api/v1/，走 TLS
    # 起不来（端口被占等）只记一行日志，主服务照常起
    if cfg.device_entry:
        try:
            device_entry.start()
        except (Exception, SystemExit) as e:   # noqa: BLE001  start() 自己不抛；这里再兜一层
            print(f"设备入口没启动：{type(e).__name__}。主服务照常运行", file=sys.stderr)
    else:
        print("设备入口没启动：运行配置里关掉了（device_entry）", file=sys.stderr)
    # 服务被停掉（Mac App 退出、按端口 kill）时：正在推 GitHub 的 git、ssh 自成进程组，不跟着走，要顺手停掉
    atexit.register(github_sync.stop_on_exit)

    def on_term(_sig, _frame):
        github_sync.stop_on_exit()
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, on_term)
    # threaded=True 是必须的：各 app 都在后台线程里跑任务，前端同时在轮询进度，
    # 单线程服务器会把轮询和任务卡在一起。
    run_simple(cfg.host, cfg.port, built.application, threaded=True, use_reloader=False)


def main(argv: Optional[list[str]] = None) -> int:
    """命令行入口。配置写错时打印原因、返回 2，不起服务。"""
    try:
        cfg = server_config.load(argv)
        # --spark-home 要在 core 的其余模块读到它之前生效；没给时环境变量原样不动
        if cfg.sources.get("spark_home") == "cli":
            os.environ[server_config.core_paths.HOME_ENV] = cfg.spark_home
        built = build(cfg)
    except (server_config.ConfigError, server_plugins.PluginError) as e:
        print(f"spark-server 没启动：{e}", file=sys.stderr)
        return 2
    run(cfg, built)
    return 0
