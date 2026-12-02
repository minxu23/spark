"""管理命令里账号那几条（云端第 1 步方案 8.3 节）：邀请码、账号、会话。

- 命令只在主机上本机运行，直接读写 <数据根目录>/db/spark.sqlite3。数据根目录要已经存在。
- 邀请码只在 invite create 那一刻打印到标准输出一次。不写日志，不进审计表，库里只有哈希。
- 密码不从命令行参数读（会留在 shell 历史和进程列表里）：默认在终端里输两次（不回显）；
  --password-stdin 时从标准输入读第一行（给脚本用）。密码不打印。
"""

from __future__ import annotations

import argparse
import getpass
import sys
import time
from typing import Callable

from cloud import db
from cloud.accounts import invites, service, store
from cloud.accounts.common import EmailError
from cloud.accounts.passwords import PasswordPolicyError

EXIT_OK = 0
EXIT_FAIL = 1

COMMANDS = {
    "invite": "邀请码：create 生成（只显示一次）、list 列出、revoke 作废",
    "account": "账号：add 新建、list 列出、disable 停用、enable 恢复、reset-password 重设密码",
    "session": "会话：revoke 作废一个账号的全部会话",
}


def _when(ts) -> str:
    if ts is None:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(ts)))


def add_parsers(asub, add_common: Callable) -> None:
    """在 admin 下面挂 invite、account、session 三组命令。add_common(parser) 加通用选项。"""
    p = asub.add_parser("invite", help=COMMANDS["invite"])
    add_common(p)
    s = p.add_subparsers(dest="action", metavar="动作")
    s.required = True
    c = s.add_parser("create", help="给一个邮箱发邀请码，只显示这一次")
    add_common(c)
    c.add_argument("email")
    c.add_argument("--days", type=int, default=invites.DEFAULT_DAYS,
                   help=f"有效天数（默认 {invites.DEFAULT_DAYS}，最多 {invites.MAX_DAYS}）")
    add_common(s.add_parser("list", help="列出邀请码（不显示码本身）"))
    r = s.add_parser("revoke", help="作废一个还没用的邀请码")
    add_common(r)
    r.add_argument("invite_id")

    p = asub.add_parser("account", help=COMMANDS["account"])
    add_common(p)
    s = p.add_subparsers(dest="action", metavar="动作")
    s.required = True
    a = s.add_parser("add", help="新建账号（不用邀请码）")
    add_common(a)
    a.add_argument("email")
    a.add_argument("--role", choices=store.ROLES, default="user")
    a.add_argument("--password-stdin", action="store_true", help="从标准输入读第一行当密码")
    add_common(s.add_parser("list", help="列出账号"))
    for name, text in (("disable", "停用账号，全部会话作废"), ("enable", "恢复账号（旧会话不恢复）")):
        x = s.add_parser(name, help=text)
        add_common(x)
        x.add_argument("email")
    x = s.add_parser("reset-password", help="重设密码，全部会话作废")
    add_common(x)
    x.add_argument("email")
    x.add_argument("--password-stdin", action="store_true", help="从标准输入读第一行当密码")

    p = asub.add_parser("session", help=COMMANDS["session"])
    add_common(p)
    s = p.add_subparsers(dest="action", metavar="动作")
    s.required = True
    x = s.add_parser("revoke", help="作废一个账号的全部会话")
    add_common(x)
    x.add_argument("email")


def _read_password(args, stdin=None) -> str:
    if getattr(args, "password_stdin", False):
        line = (stdin or sys.stdin).readline()
        return line[:-1] if line.endswith("\n") else line
    first = getpass.getpass("新密码：")
    second = getpass.getpass("再输一次：")
    if first != second:
        raise PasswordPolicyError("两次输入的密码不一样")
    return first


def run(args, data_root: str, out=None, err=None, stdin=None) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    group, action = args.admin_command, args.action
    try:
        conn = db.open_db(data_root)
    except FileNotFoundError as e:
        print(f"spark-cloud admin：{e}", file=err)
        return EXIT_FAIL
    try:
        return _dispatch(conn, group, action, args, out, err, stdin)
    except (EmailError, PasswordPolicyError, ValueError) as e:
        print(f"spark-cloud admin {group} {action}：{e}", file=err)
        return EXIT_FAIL
    except store.AccountExists:
        print(f"spark-cloud admin {group} {action}：这个邮箱已有账号", file=err)
        return EXIT_FAIL
    except store.AccountNotFound:
        print(f"spark-cloud admin {group} {action}：没有这个账号", file=err)
        return EXIT_FAIL
    finally:
        conn.close()


def _dispatch(conn, group, action, args, out, err, stdin) -> int:
    if group == "invite":
        if action == "create":
            created = invites.create(conn, args.email, days=args.days)
            print(f"邀请码（只显示这一次，请直接转给对方）：{created.code}", file=out)
            print(f"绑定邮箱：{created.email}　到期：{_when(created.expires_at)}　编号：{created.invite_id}", file=out)
            return EXIT_OK
        if action == "list":
            rows = invites.list_all(conn)
            if not rows:
                print("没有邀请码", file=out)
            for r in rows:
                print(f"{r['id']}  {r['status']:<8}  {r['email']}  到期 {_when(r['expires_at'])}", file=out)
            return EXIT_OK
        if action == "revoke":
            if invites.revoke(conn, args.invite_id):
                print(f"已作废邀请码 {args.invite_id}", file=out)
                return EXIT_OK
            print(f"没有可作废的邀请码 {args.invite_id}（不存在、已用过或已作废）", file=err)
            return EXIT_FAIL
    if group == "account":
        if action == "add":
            acc = service.create_account(conn, args.email, _read_password(args, stdin), role=args.role)
            print(f"已建账号 {acc['email']}（{acc['role']}）", file=out)
            return EXIT_OK
        if action == "list":
            rows = store.list_all(conn)
            if not rows:
                print("没有账号", file=out)
            for r in rows:
                print(f"{r['email']}  {r['role']:<5}  {r['status']:<8}  建于 {_when(r['created_at'])}", file=out)
            return EXIT_OK
        if action in ("disable", "enable"):
            acc = store.set_status(conn, args.email, "disabled" if action == "disable" else "active")
            print(f"{acc['email']} 现在是 {acc['status']}", file=out)
            return EXIT_OK
        if action == "reset-password":
            if store.get(conn, args.email) is None:
                raise store.AccountNotFound(args.email)
            n = service.reset_password(conn, args.email, _read_password(args, stdin))
            print(f"已重设密码，作废了 {n} 个会话", file=out)
            return EXIT_OK
    if group == "session" and action == "revoke":
        n = store.revoke_sessions(conn, args.email)
        print(f"作废了 {n} 个会话", file=out)
        return EXIT_OK
    print(f"spark-cloud admin {group} {action}：不认识的命令", file=err)
    return EXIT_FAIL
