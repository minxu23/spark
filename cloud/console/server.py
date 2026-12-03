"""spark-cloud console：起管理后台进程（云端第 2 步方案 4.2 节）。

- 只听 127.0.0.1。端口来自配置（console_port，默认 8781）。没有改监听地址的选项。
  管理员经 SSH 隧道把自己电脑的 127.0.0.1:<端口> 接到主机的 127.0.0.1:8781（cloud/deploy/scripts/）。
- 启动时：打开数据库并跑迁移；先算好假哈希（免得第一次「邮箱不存在」耗时露馅）。
- werkzeug 的线程服务器。它自带的访问日志、出错日志全部换掉：访问日志由应用记（不带网址参数）；
  服务器层只记一句不带细节的话。响应头 Server 只写 Spark。
- 启动失败只报异常的类名，不打印路径。
"""

from __future__ import annotations

import logging
import sys

from werkzeug.serving import BaseWSGIServer, WSGIRequestHandler, make_server

from cloud.accounts import passwords
from cloud.console.app import create_app
from cloud.db import open_db

HOST = "127.0.0.1"
SOCKET_TIMEOUT = 30

log = logging.getLogger("cloud.console.server")


class QuietHandler(WSGIRequestHandler):
    timeout = SOCKET_TIMEOUT

    def version_string(self) -> str:
        return "Spark"

    def log_request(self, code="-", size="-") -> None:   # 访问日志由应用记
        return None

    def log_error(self, format, *args) -> None:
        log.warning("连接出错（请求行写坏了或连接断了）")

    def log_message(self, format, *args) -> None:
        return None

    def log(self, type, message, *args) -> None:
        if type == "error":
            log.warning("连接出错")


def _server_log(type, message, *args) -> None:
    if type == "error":
        log.error("服务器处理请求时出错")


def build_server(cfg, console_cfg) -> BaseWSGIServer:
    """打开库、建应用、绑 127.0.0.1:<端口>。还没开始接请求。"""
    conn = open_db(cfg.data_root)
    conn.close()
    app = create_app(cfg.data_root)
    srv = make_server(HOST, console_cfg.port, app, threaded=True, request_handler=QuietHandler)
    srv.log = _server_log
    return srv


def _setup_logging() -> None:
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)


def run(cfg, console_cfg) -> int:
    _setup_logging()
    try:
        passwords.warm_up()
        srv = build_server(cfg, console_cfg)
    except OSError as e:
        print(f"spark-cloud console：启动失败（{type(e).__name__}）。检查数据根目录和端口 {console_cfg.port}",
              file=sys.stderr)
        return 1
    except Exception as e:
        print(f"spark-cloud console：启动失败（{type(e).__name__}）", file=sys.stderr)
        return 1
    print(f"spark-cloud console：在 {HOST}:{srv.server_port} 上接请求（经 SSH 隧道用浏览器打开）", file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0
