"""spark-cloud console：起管理后台进程（云端第 2 步方案 4.2 节）。

- 只听 127.0.0.1。端口来自配置（console_port，默认 8781）。没有改监听地址的选项。
  管理员经 SSH 隧道把自己电脑的 127.0.0.1:<端口> 接到主机的 127.0.0.1:8781（cloud/deploy/scripts/）。
- 启动时：打开数据库并跑迁移；先算好假哈希（免得第一次「邮箱不存在」耗时露馅）。
- werkzeug 的线程服务器。它自带的访问日志、出错日志全部换掉：访问日志由应用记（不带网址参数）；
  服务器层只记一句不带细节的话。响应头 Server 只写 Spark。
- 启动失败只报异常的类名，不打印路径。
- 公网模式（v0.3 第 d 批）：认的 Host 是配置里的主域名和旧域名（站点设置 site.env 经 EnvironmentFile 给）。
  两步验证的钥匙从 systemd 的 LoadCredential 读（$CREDENTIALS_DIRECTORY/console-totp.key），读不到只记一句
  （不带路径、不带内容），公网登录一律失败，隧道照常。
"""

from __future__ import annotations

import logging
import sys

from werkzeug.serving import BaseWSGIServer, WSGIRequestHandler, make_server

from cloud.accounts import passwords, totp
from cloud.console.app import create_app
from cloud.db import migrate, open_db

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


def load_totp_key(path: str | None = None):
    """两步验证的钥匙；读不到、写法不对返回 None，只记异常的类名。"""
    try:
        return totp.read_key_file(path or totp.console_key_path())
    except (OSError, totp.TotpKeyError) as e:
        log.warning("两步验证的钥匙读不到（%s）：公网登录一律失败，隧道照常", type(e).__name__)
        return None


def public_hosts(cfg) -> tuple:
    return tuple(h for h in ((cfg.domain or ""), *(cfg.aliases or ())) if h)


def build_server(cfg, console_cfg) -> BaseWSGIServer:
    """打开库、建应用、绑 127.0.0.1:<端口>。还没开始接请求。"""
    conn = open_db(cfg.data_root)
    conn.close()
    app = create_app(cfg.data_root, public_hosts=public_hosts(cfg), totp_key=load_totp_key())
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
    except migrate.MigrationError as e:      # 迁移做不下去：话里只有迁移号和 SQL 报错，没有路径
        print(f"spark-cloud console：启动失败：{e}", file=sys.stderr)
        return 1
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
