"""spark-cloud 的入口：api、worker、console、admin 四类子命令（云端第 1 步方案 2.2、2.3 节）。

配置照常读和核对（缺项返回 2）。
第 4 批实现了 admin 下账号相关的命令（invite、account、session，见 cloud/admin/cli.py）；
第 5 批实现了 api（cloud/api/）；第 6 批实现了 worker（cloud/worker/main.py）和 admin 下的 subscription、job。
第 7 批实现了 admin init（cloud/admin/init.py）。admin 下的命令都实现了。
云端第 2 步第 1 批加了 admin account set-role、admin follow apply-defaults。
云端第 2 步第 6 批加了 console（管理后台，cloud/console/，只听 127.0.0.1，默认端口 8781）。
发邮件那一批加了 mailer（发忘记密码的验证码，cloud/mailer/main.py，不监听端口）。
"""

from __future__ import annotations

import argparse
import sys
from typing import Optional, Sequence

from cloud import config
from cloud.admin import cli as admin_cli

EXIT_OK = 0
EXIT_NOT_IMPLEMENTED = 1
EXIT_USAGE = 2

ADMIN_COMMANDS = {
    "init": admin_cli.COMMANDS["init"],
    "invite": admin_cli.COMMANDS["invite"],
    "account": admin_cli.COMMANDS["account"],
    "session": admin_cli.COMMANDS["session"],
    "subscription": admin_cli.COMMANDS["subscription"],
    "job": admin_cli.COMMANDS["job"],
    "follow": admin_cli.COMMANDS["follow"],
    "mail": admin_cli.COMMANDS["mail"],
    "site": admin_cli.COMMANDS["site"],
    "square": admin_cli.COMMANDS["square"],
    "recommend": admin_cli.COMMANDS["recommend"],
}


def _add_common(p: argparse.ArgumentParser, nested: bool = False) -> None:
    """nested：加在 admin 的下一级命令上。没写的项不覆盖 admin 那一级已读到的值。"""
    d = {"default": argparse.SUPPRESS} if nested else {}
    p.add_argument("--data-root", help=f"数据根目录，必填（或环境变量 {config.ENV_DATA_ROOT}）", **d)
    p.add_argument("--domain", help=f"对外域名（或环境变量 {config.ENV_DOMAIN}，或 cloud.json 的 domain）", **d)
    p.add_argument("--port", help=f"接口端口（默认 {config.DEFAULT_PORT}）", **d)
    p.add_argument("--model", help="模型名", **d)
    p.add_argument("--check-interval", dest="check_interval",
                   help=f"检查间隔，秒（默认 {config.DEFAULT_CHECK_INTERVAL}）", **d)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="spark-cloud",
                                description="Spark Server（云端）。优先级：命令行 > 环境变量 > cloud.json > 默认值")
    sub = p.add_subparsers(dest="command", metavar="命令")
    sub.required = True
    _add_common(sub.add_parser("api", help="接口进程：账号、会话、公共内容的只读接口（只听 127.0.0.1）"))
    console = sub.add_parser("console", help="管理后台：只听 127.0.0.1，经 SSH 隧道用浏览器打开")
    _add_common(console)
    console.add_argument("--console-port", dest="console_port",
                         help=f"管理后台的端口（默认 {config.DEFAULT_CONSOLE_PORT}；监听地址固定是 127.0.0.1）")
    worker = sub.add_parser("worker", help="处理进程：定时检查和处理公共订阅（不监听端口）")
    _add_common(worker)
    config.add_worker_options(worker)
    worker.add_argument("--once", action="store_true", help="只跑一轮就退出")
    wb = sub.add_parser("workbench", help="私有工作台进程：用户的报告、会议整理、录音转写和私人订阅（不监听端口）")
    _add_common(wb)
    mailer = sub.add_parser("mailer", help="发信进程：发忘记密码的验证码邮件（不监听端口）")
    _add_common(mailer)
    mailer.add_argument("--once", action="store_true", help="只发一趟就退出")
    admin = sub.add_parser("admin", help="管理命令（经 SSH 在主机上用）")
    _add_common(admin)
    asub = admin.add_subparsers(dest="admin_command", metavar="管理命令")
    asub.required = True
    for name, text in ADMIN_COMMANDS.items():
        if name in admin_cli.COMMANDS:
            continue
        _add_common(asub.add_parser(name, help=text), nested=True)
    admin_cli.add_parsers(asub, lambda parser: _add_common(parser, nested=True))
    return p


def main(argv: Optional[Sequence[str]] = None, env=None) -> int:
    args = build_parser().parse_args(argv)
    keys = None
    if env is not None:
        env = dict(env)   # 复制一份：prepare() 要从里面删掉钥匙，调用方给的可能是只读的
    if args.command == "worker":
        # 第 8b 批：读配置、起任何子进程之前，先把钥匙读进内存并从环境变量里删掉，Linux 上关掉进程转储
        from cloud.worker import main as worker_main   # 用到时才导入：接口进程不带处理相关的模块
        keys = worker_main.prepare(env)
    if args.command == "mailer":
        # 跟 worker 一样：读配置之前先把 SMTP 密码读进内存并从环境变量里删掉
        from cloud.mailer import main as mailer_main
        keys = mailer_main.prepare(env)
    try:
        cfg = config.load(args, env, need_domain=(args.command == "api"))
    except config.ConfigError as e:
        print(f"spark-cloud：配置有误：{e}", file=sys.stderr)
        return EXIT_USAGE
    if args.command == "api":                            # 第 5 批：接口进程（cloud/api/server.py）
        from cloud.api import server as api_server
        return api_server.run(cfg)
    if args.command == "console":                        # 第 2 步第 6 批：管理后台（cloud/console/server.py）
        try:
            console_cfg = config.load_console(cfg, args, env)
        except config.ConfigError as e:
            print(f"spark-cloud：配置有误：{e}", file=sys.stderr)
            return EXIT_USAGE
        from cloud.console import server as console_server
        return console_server.run(cfg, console_cfg)
    if args.command == "worker":                         # 第 6 批：处理进程（cloud/worker/main.py）
        return worker_main.run(args, cfg, env, keys=keys)
    if args.command == "workbench":                      # 私有工作台（cloud/workbench/main.py）
        from cloud.workbench import main as workbench_main
        return workbench_main.run(args, cfg, env)
    if args.command == "mailer":                         # 发邮件那一批：发信进程（cloud/mailer/main.py）
        return mailer_main.run(args, cfg, env, secret=keys)
    if args.command == "admin" and admin_cli.group_of(args) in admin_cli.COMMANDS:
        return admin_cli.run(args, cfg.data_root, cfg=cfg, env=env)
    name = args.command if args.command != "admin" else f"admin {args.admin_command}"
    print(f"spark-cloud {name}：没实现（第 1 批只有骨架）", file=sys.stderr)
    return EXIT_NOT_IMPLEMENTED


if __name__ == "__main__":
    sys.exit(main())
