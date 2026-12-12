"""spark-cloud api：起接口进程（云端第 1 步方案 5.1、5.3 节）。

- 只听 127.0.0.1（外面由 Caddy 反代）。端口来自配置，默认 8780。没有改监听地址的选项。
- 启动时：打开数据库并跑迁移；调 passwords.warm_up() 先算好假哈希（免得第一次「邮箱不存在」耗时露馅）。
- 私有区的总量上限、三类单个文件上限、条目数上限从 cloud/config.load_private 读，交给 create_app。
- cloud.json 的 mail 段从 cloud/config.load_mail_file 读（写错就拒绝启动；写了 host 等 SMTP 四项也拒绝），只用 enabled：开了才接忘记密码的请求。
  改了 mail.enabled 要重启接口进程。接口进程自己不发信（IPAddressDeny=any），发信是 mailer 的事。
- werkzeug 的线程服务器。它自带的访问日志、出错日志全部换掉：
  访问日志由应用记（cloud/api/app.py，不带网址参数）；服务器层只记一句不带细节的话，
  不记请求行（可能带网址参数）、不记异常堆栈（带主机上的路径）。
- 响应头 Server 只写 Spark。
- 启动失败（库打不开、端口被占）只报异常的类名，不打印路径。
"""

from __future__ import annotations

import logging
import sys

from werkzeug.serving import BaseWSGIServer, WSGIRequestHandler, make_server

from cloud.accounts import passwords
from cloud.api.app import create_app
from cloud.config import ConfigError, load_mail_file, load_private
from cloud.private.files import Limits
from cloud.db import migrate, open_db

HOST = "127.0.0.1"
# 每次读写连接的超时（两次收到数据之间最多等多久），不是整个请求的时限。50 MB 的 PDF 慢慢传，
# 只要一直有数据进来就不会触发；整个请求的时限由 Caddy 的 read_body（300 秒）管。
SOCKET_TIMEOUT = 30

log = logging.getLogger("cloud.api.server")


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


def build_server(cfg) -> BaseWSGIServer:
    """打开库、建应用、绑 127.0.0.1:<端口>。还没开始接请求。"""
    conn = open_db(cfg.data_root)
    conn.close()
    private = load_private(cfg)
    mail = load_mail_file(cfg.data_root)
    app = create_app(cfg.data_root, cfg.domain, aliases=cfg.aliases,
                     private_limits=Limits.from_mb(private.quota_mb, private.file_mb, private.max_entries,
                                                   private.image_mb, private.pdf_mb, private.trash_days),
                     mail_enabled=mail.enabled)
    srv = make_server(HOST, cfg.port, app, threaded=True, request_handler=QuietHandler)
    srv.log = _server_log
    return srv


def _setup_logging() -> None:
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)


def run(cfg) -> int:
    _setup_logging()
    try:
        passwords.warm_up()
        srv = build_server(cfg)
    except ConfigError as e:            # 配置写错：原文只有项名和收到的值（读不了 cloud.json 时带它的位置）
        print(f"spark-cloud api：启动失败：{e}", file=sys.stderr)
        return 1
    except migrate.MigrationError as e:      # 迁移做不下去：话里只有迁移号和 SQL 报错，没有路径
        print(f"spark-cloud api：启动失败：{e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"spark-cloud api：启动失败（{type(e).__name__}）。检查数据根目录和端口 {cfg.port}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"spark-cloud api：启动失败（{type(e).__name__}）", file=sys.stderr)
        return 1
    print(f"spark-cloud api：在 {HOST}:{srv.server_port} 上接请求", file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0
