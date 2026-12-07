"""管理命令（云端第 1 步方案 8.3 节）：邀请码、账号、会话（第 4 批），公共订阅、任务（第 6 批），init（第 7 批）。

- init：建数据根目录、数据库、公共库骨架、cloud.json。默认只预览，--apply 才写；目标已有内容就停下。
  做法见 cloud/admin/init.py。

- 命令只在主机上本机运行，直接读写 <数据根目录>/db/spark.sqlite3。数据根目录要已经存在。
- 邀请码只在 invite create 那一刻打印到标准输出一次。不写日志，不进审计表，库里只有哈希。
- 密码不从命令行参数读（会留在 shell 历史和进程列表里）：默认在终端里输两次（不回显）；
  --password-stdin 时从标准输入读第一行（给脚本用）。密码不打印。
- subscription（简写 sub）：add 加（先探一下链接取名字和来源类型，--name 和 --source-type 都给了就不探）、
  list、remove（只从列表拿掉，公共库里的笔记留着）、check（立刻检查一次有没有新内容，只列出来，
  不处理、不调模型、不要钥匙；处理交给 worker。worker 正拿着处理锁时不排队，直接说忙）。
  钥匙只在 worker 进程里（第 8b 批）：管理员在主机 shell 里没有钥匙，所以 check 不做处理。
- sub add、sub remove 改完列表后跑一次 catalog.reconcile()（云端第 2 步第 5 批），公共目录表马上跟上。
  对账没做成只提示，不算命令失败（worker 每轮开头还会对账）。
- job list：最近的任务记录和条数。
- account set-role（云端第 2 步第 1 批）：改角色，auth_epoch 加一，这个账号的全部会话（接口令牌、
  管理后台会话）作废。管理员只能用这条命令或 account add --role admin 设，管理后台里没有这个功能。
  v0.3 第 d 批加 editor（内容管理员：管理后台里只有订阅、广场审核、只读的任务和花费；接口里跟普通用户一样）。
- follow apply-defaults（云端第 2 步第 1 批）：给一个已有账号套一次默认关注。取消过的不重新套上。
  只按 public_catalog 现在的内容套，不读 subscriptions.json。
- mail set / mail check：改 cloud.json 的 mail 段、核对发信配置（cloud/admin/mail.py）。
- site sync-domain：把 cloud.json 的 domain 改成新主域名（cloud/admin/site.py；spark-release set-domain 调它）。
"""

from __future__ import annotations

import argparse
import getpass
import sys
import time
from typing import Callable

from cloud import db
from cloud.accounts import invites, nicknames, recommend, service, store
from cloud.accounts.common import EmailError
from cloud.accounts.passwords import PasswordPolicyError

EXIT_OK = 0
EXIT_FAIL = 1

COMMANDS = {
    "init": "建数据目录、数据库、公共库骨架和 cloud.json（默认只预览，--apply 才写）",
    "invite": "邀请码：create 生成（只显示一次）、list 列出、revoke 作废",
    "account": "账号：add 新建、list 列出、disable 停用、enable 恢复、reset-password 重设密码、set-role 改角色、set-nickname 改昵称",
    "square": "广场（推荐）：list 列出、hide <path> 整篇不显示、unhide <path> 恢复",
    "recommend": "推荐：list 列出、hide <推荐 id> 只藏一条附言、unhide <推荐 id> 恢复",
    "session": "会话：revoke 作废一个账号的全部会话",
    "subscription": "公共订阅（简写 sub）：add 加、list 列出、remove 拿掉、check 立刻检查有没有新内容（不处理）",
    "job": "任务：list 列出最近的任务和条数",
    "follow": "关注：apply-defaults 给一个账号套一次默认关注",
    "site": "站点：sync-domain 把 cloud.json 的 domain 改成新主域名（站点设置本身在 /etc/spark/site.env）",
    "mail": "发信：set 改 cloud.json 的 mail 段（核对后原子写，记审计）、check 核对发信配置（只读）",
    "admin": "管理员两步验证：totp-setup 设（设置码只显示一次）、totp-unlock 解锁、totp-clear 清掉（公网登录管理后台要用）",
}
ALIASES = {"sub": "subscription"}


def group_of(args) -> str:
    """admin 下一级命令的正式名字（sub 是 subscription 的简写）。"""
    name = getattr(args, "admin_command", "")
    return ALIASES.get(name, name)


def _when(ts) -> str:
    if ts is None:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(ts)))


def add_parsers(asub, add_common: Callable) -> None:
    """在 admin 下面挂 init、invite、account、session、subscription、job、follow。add_common(parser) 加通用选项。"""
    from cloud import config
    p = asub.add_parser("init", help=COMMANDS["init"],
                        description="建数据根目录。默认只预览（列出要建的目录、文件和权限，什么都不写）；"
                                    "加 --apply 才建。数据根目录里已有内容就停下，不覆盖、不删除。"
                                    "--domain 必填；模型名、检查间隔、转写地址等写进 cloud.json，钥匙不写。")
    add_common(p)
    config.add_worker_options(p)
    p.add_argument("--apply", action="store_true", help="真的建（不加只预览）")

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
    x = s.add_parser("set-role", help="改角色（admin 系统管理员、editor 内容管理员、user 普通用户），全部会话作废")
    add_common(x)
    x.add_argument("email")
    x.add_argument("role", choices=store.ROLES)
    x = s.add_parser("set-nickname", help="改昵称（处理冒名、不当昵称；规则同用户自己改，不受 3 次限制，写审计）")
    add_common(x)
    x.add_argument("email")
    x.add_argument("nickname")

    p = asub.add_parser("square", help=COMMANDS["square"])
    add_common(p)
    s = p.add_subparsers(dest="action", metavar="动作")
    s.required = True
    add_common(s.add_parser("list", help="列出广场里有推荐的条目（和被整篇隐藏的）"))
    for name, text in (("hide", "整篇不显示：这个条目的推荐都不显示，也不能再推荐"), ("unhide", "恢复")):
        x = s.add_parser(name, help=text)
        add_common(x)
        x.add_argument("path", help="条目的 path（相对公共库根目录）")

    p = asub.add_parser("recommend", help=COMMANDS["recommend"])
    add_common(p)
    s = p.add_subparsers(dest="action", metavar="动作")
    s.required = True
    x = s.add_parser("list", help="列出推荐（含撤回的、下架的），带推荐 id")
    add_common(x)
    x.add_argument("--path", default=None, help="只看这个条目")
    x.add_argument("--account", default=None, help="只看这个邮箱的账号")
    for name, text in (("hide", "只藏这一条推荐（附言不当时用）"), ("unhide", "恢复这一条推荐")):
        x = s.add_parser(name, help=text)
        add_common(x)
        x.add_argument("rec_id", help="推荐 id（recommend list 里有；至少 6 位的前缀也行）")

    p = asub.add_parser("session", help=COMMANDS["session"])
    add_common(p)
    s = p.add_subparsers(dest="action", metavar="动作")
    s.required = True
    x = s.add_parser("revoke", help="作废一个账号的全部会话")
    add_common(x)
    x.add_argument("email")

    p = asub.add_parser("subscription", aliases=["sub"], help=COMMANDS["subscription"])
    add_common(p)
    s = p.add_subparsers(dest="action", metavar="动作")
    s.required = True
    a = s.add_parser("add", help="加一个公共订阅（会联网探一下链接）")
    add_common(a)
    a.add_argument("url")
    a.add_argument("--kind", required=True,
                   help="podcast（播客）、track / info（信息）、meetings（会议）或 papers（论文）")
    a.add_argument("--max-per-day", dest="max_per_day", type=int, default=None,
                   help="每天最多处理几篇，只有论文（papers）订阅能设，1 到 30（默认 5）")
    a.add_argument("--name", help="名字（不给就用探到的）")
    a.add_argument("--source-type", dest="source_type", help="来源类型（rss、article、substack、youtube……；不给就用探到的）")
    a.add_argument("--category", default="", help="类别（默认「公共」）")
    x = s.add_parser("list", help="列出公共订阅")
    add_common(x)
    x = s.add_parser("remove", help="从列表里拿掉一个订阅（公共库里的笔记留着）")
    add_common(x)
    x.add_argument("sub_id", help="订阅 id（或至少 6 位的前缀）")
    x = s.add_parser("check", help="立刻检查一个订阅有没有新内容（只列出来，不处理，不要钥匙）")
    add_common(x)
    x.add_argument("sub_id", help="订阅 id（或至少 6 位的前缀）")

    p = asub.add_parser("job", help=COMMANDS["job"])
    add_common(p)
    s = p.add_subparsers(dest="action", metavar="动作")
    s.required = True
    x = s.add_parser("list", help="最近的任务和条数")
    add_common(x)
    x.add_argument("--limit", type=int, default=20, help="列几条（默认 20）")

    p = asub.add_parser("follow", help=COMMANDS["follow"])
    add_common(p)
    s = p.add_subparsers(dest="action", metavar="动作")
    s.required = True
    x = s.add_parser("apply-defaults", help="给一个账号套一次默认关注（取消过的不重新套上）")
    add_common(x)
    x.add_argument("email")

    p = asub.add_parser("site", help=COMMANDS["site"])
    add_common(p)
    s = p.add_subparsers(dest="action", metavar="动作")
    s.required = True
    x = s.add_parser("sync-domain", help="把 cloud.json 的 domain 改成 --domain（cloud.json 里没有 domain 就什么都不做）")
    add_common(x)

    p = asub.add_parser("mail", help=COMMANDS["mail"])
    add_common(p)
    s = p.add_subparsers(dest="action", metavar="动作")
    s.required = True
    x = s.add_parser("set", help="改 cloud.json 的 mail 段（没给的项保持原值；核对不过就不写）")
    add_common(x)
    x.add_argument("--from-addr", dest="from_addr", help="发件地址（要在发信服务认证过的域名下）")
    x.add_argument("--from-name", dest="from_name", help="发件人名字")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--enable", dest="mail_enabled", action="store_const", const=True, default=None, help="开发信")
    g.add_argument("--disable", dest="mail_enabled", action="store_const", const=False, help="关发信")
    x = s.add_parser("check", help="核对发信配置：cloud.json 的 mail 段加 /etc/spark/mailer.conf（只读，不连 SMTP）")
    add_common(x)
    x.add_argument("--mailer-conf", dest="mailer_conf", default=None,
                   help="mailer.conf 的路径（默认 config.MAILER_CONF）。写 - 从标准输入读："
                   "sudo cat /etc/spark/mailer.conf | spark-admin mail check --mailer-conf -")

    from cloud.admin import totp_cli
    totp_cli.add_parsers(asub, add_common, COMMANDS["admin"])


def _read_password(args, stdin=None) -> str:
    if getattr(args, "password_stdin", False):
        line = (stdin or sys.stdin).readline()
        return line[:-1] if line.endswith("\n") else line
    first = getpass.getpass("新密码：")
    second = getpass.getpass("再输一次：")
    if first != second:
        raise PasswordPolicyError("两次输入的密码不一样")
    return first


def run(args, data_root: str, out=None, err=None, stdin=None, *, cfg=None, env=None) -> int:
    """cfg、env：subscription check 要用（模型名、检查间隔、worker 的钥匙环境变量）。"""
    out = out or sys.stdout
    err = err or sys.stderr
    group = group_of(args)
    if group == "init":
        from cloud.admin import init
        if cfg is None:
            print("spark-cloud admin init：缺配置", file=err)
            return 2
        return init.run(args, cfg, out, err, env)
    action = args.action
    if group == "site":
        from cloud.admin import site
        return site.run_sync_domain(args, data_root, out, err)
    if group == "mail":
        from cloud.admin import mail
        return (mail.run_set(args, data_root, out, err) if action == "set"
                else mail.run_check(args, data_root, out, err, stdin, cfg))
    if group == "admin":
        from cloud.admin import totp_cli
        return totp_cli.run(args, data_root, out, err, stdin)
    if group == "subscription":
        return _subscription(args, action, data_root, out, err, cfg, env)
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
                print(f"{r['email']}  {r['role']:<5}  {r['status']:<8}  建于 {_when(r['created_at'])}  "
                  f"昵称 {r['nickname'] or '-'}", file=out)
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
        if action == "set-role":
            before = store.get(conn, args.email)
            if before is None:
                raise store.AccountNotFound(args.email)
            acc = store.set_role(conn, args.email, args.role)
            print(f"{acc['email']} 的角色：{before['role']} → {acc['role']}，全部会话已作废", file=out)
            return EXIT_OK
    if group == "account" and action == "set-nickname":
        acc = store.get(conn, args.email)
        if acc is None:
            raise store.AccountNotFound(args.email)
        try:
            text = nicknames.set_by_admin(conn, acc["id"], args.nickname)
        except nicknames.NicknameError as e:
            print(f"spark-cloud admin account set-nickname：{e}", file=err)
            return EXIT_FAIL
        except nicknames.NicknameTaken:
            print(f"spark-cloud admin account set-nickname：{nicknames.TAKEN_MESSAGE}", file=err)
            return EXIT_FAIL
        print(f"{acc['email']} 的昵称：{acc['nickname'] or '-'} → {text}", file=out)
        return EXIT_OK
    if group == "square":
        return _square(conn, action, args, out, err)
    if group == "recommend":
        return _recommend(conn, action, args, out, err)
    if group == "follow" and action == "apply-defaults":
        from cloud.accounts import follows
        acc = store.get(conn, args.email)
        if acc is None:
            raise store.AccountNotFound(args.email)
        from cloud.public import catalog
        added = follows.apply_defaults(conn, acc["id"])
        print(f"{acc['email']} 新套上 {len(added)} 个默认关注" + (f"：{'、'.join(added)}" if added else ""), file=out)
        if not any(r["is_default"] for r in catalog.list_all(conn, "active")):
            print("提示：公共目录里现在没有默认关注的订阅（或还没跟订阅列表对过账）", file=out)
        if acc["status"] != "active":
            print("提示：这个账号已停用", file=out)
        return EXIT_OK
    if group == "job" and action == "list":
        from cloud.worker import jobs
        rows = jobs.recent(conn, args.limit)
        if not rows:
            print("没有任务记录", file=out)
        for r in rows:
            print(f"{r['id'][:12]}  {_when(r['started_at'])}  {r['status']:<11}  {r['kind']:<7}  {r['sub_name']}  "
                  f"新 {r['found']} 选 {r['selected']} 成 {r['processed']} 败 {r['failed']} "
                  f"等转写 {r['waiting']} 等补取 {r['pending_fetch']}"
                  + (f"  {r['error'][:80]}" if r['error'] else ""), file=out)
        return EXIT_OK
    if group == "session" and action == "revoke":
        n = store.revoke_sessions(conn, args.email)
        print(f"作废了 {n} 个会话", file=out)
        return EXIT_OK
    print(f"spark-cloud admin {group} {action}：不认识的命令", file=err)
    return EXIT_FAIL


# ---------------------------------------------------------------- 广场、推荐

def _square(conn, action, args, out, err) -> int:
    where = f"spark-cloud admin square {action}"
    if action == "list":
        rows = recommend.square_summary(conn)
        if not rows:
            print("广场里还没有推荐", file=out)
        for r in rows:
            print(f"{r['path']}  推荐 {r['count']}  最近 {_when(r['last_at'])}" + ("  [整篇隐藏]" if r["blocked"] else ""),
                  file=out)
        return EXIT_OK
    try:
        if action == "hide":
            new = recommend.block_path(conn, args.path)
            print(("已整篇隐藏：" if new else "本来就是隐藏的：") + args.path, file=out)
            return EXIT_OK
        if action == "unhide":
            gone = recommend.unblock_path(conn, args.path)
            print(("已恢复：" if gone else "本来就没有隐藏：") + args.path, file=out)
            return EXIT_OK
    except ValueError as e:
        print(f"{where}：{e}", file=err)
        return EXIT_FAIL
    print(f"{where}：不认识的命令", file=err)
    return EXIT_FAIL


def _recommend(conn, action, args, out, err) -> int:
    where = f"spark-cloud admin recommend {action}"
    if action == "list":
        rows = recommend.admin_list(conn, args.path, args.account)
        if not rows:
            print("没有推荐", file=out)
        for r in rows:
            note = r["note"].replace("\n", " ")
            print(f"{r['id']}  {r['state']:<9}  {_when(r['at'])}  {r['nickname'] or '-'} <{r['email']}>  {r['path']}"
                  + (f"  附言：{note}" if note else ""), file=out)
        return EXIT_OK
    try:
        if action in ("hide", "unhide"):
            got = (recommend.hide if action == "hide" else recommend.unhide)(conn, args.rec_id)
            print(("已下架：" if action == "hide" else "已恢复：") + f"{got['id']}  {got['path']}", file=out)
            return EXIT_OK
    except recommend.NotFound:
        print(f"{where}：没有这条推荐（或前缀不唯一）：{args.rec_id}", file=err)
        return EXIT_FAIL
    print(f"{where}：不认识的命令", file=err)
    return EXIT_FAIL


# ---------------------------------------------------------------- 公共订阅

def _subscription(args, action, data_root, out, err, cfg, env) -> int:
    import os

    from cloud.public import library
    from cloud.public import subscriptions as subs
    where = f"spark-cloud admin subscription {action}"
    if not os.path.isdir(data_root):
        print(f"{where}：数据根目录不存在：{data_root}", file=err)
        return EXIT_FAIL
    lib = library.locate(data_root)
    try:
        if action == "list":
            items = subs.list_all(lib)
            if not items:
                print("没有公共订阅", file=out)
            for it in items:
                folder = os.path.relpath(it.get("folder") or "", lib.vault_root)
                print(f"{it['id']}  {subs.catalog_kind(it):<8}  {it.get('source_type') or '-':<9}  {it.get('name')}  "
                      f"{it.get('url')}  → {folder}  上次检查 {it.get('last_checked_at') or '-'}", file=out)
            return EXIT_OK
        if action == "add":
            kind = args.kind
            k, ck = subs.normalize_kind(kind)
            if args.max_per_day is not None:
                if ck != "papers":
                    raise subs.SubscriptionError("--max-per-day 只有论文（papers）订阅能设")
                subs.check_max_per_day(args.max_per_day)
            url = subs.check_url(args.url)
            name, source_type = (args.name or "").strip(), (args.source_type or "").strip()
            notice = ""   # 播客订阅看得出只有音频时的提醒（Spark Cloud 暂不支持转写）；只提醒，不拒绝
            if not (name and source_type):
                from cloud.processing import seam
                try:
                    got = seam.discover(url)
                except Exception as e:  # noqa: BLE001
                    print(f"{where}：探链接失败：{e}", file=err)
                    return EXIT_FAIL
                name = name or got["name"] or "Untitled"
                source_type = source_type or got["source_type"]
                notice = seam.AUDIO_ONLY_NOTICE if k == "podcast" and got.get("audio_only") else ""
            if ck == "meetings":
                from cloud.processing import seam
                notice = (notice + "\n" if notice else "") + seam.MEETINGS_NOTICE
            library.ensure(lib)
            item = subs.add(lib, url=url, name=name, kind=kind, source_type=source_type, category=args.category,
                            max_per_day=args.max_per_day)
            print(f"已加：{item['id']}  {item['name']}（{subs.catalog_kind(item)}，{item['source_type']}）"
                  f"→ {os.path.relpath(item['folder'], lib.vault_root)}", file=out)
            if notice:
                print(notice, file=out)
            _reconcile(data_root, err)
            return EXIT_OK
        if action == "remove":
            item = subs.find(lib, args.sub_id)
            if not item or not subs.remove(lib, item["id"]):
                print(f"{where}：没有这个订阅：{args.sub_id}", file=err)
                return EXIT_FAIL
            print(f"已拿掉：{item['id']}  {item.get('name')}（公共库里的笔记留着）", file=out)
            _reconcile(data_root, err)
            return EXIT_OK
        if action == "check":
            return _check(args, lib, out, err)
    except subs.SubscriptionError as e:
        print(f"{where}：{e}", file=err)
        return EXIT_FAIL
    except subs.DuplicateSubscription:
        print(f"{where}：这个链接已经订阅过了", file=err)
        return EXIT_FAIL
    except subs.StoreCorrupt as e:
        print(f"{where}：{e}", file=err)
        return EXIT_FAIL
    print(f"{where}：不认识的命令", file=err)
    return EXIT_FAIL


def _reconcile(data_root, err) -> None:
    """改完订阅列表后让 public_catalog 跟上。没做成只提示（worker 每轮开头还会对账）。"""
    import sqlite3

    from cloud.public import catalog
    try:
        conn = db.open_db(data_root)
    except (OSError, sqlite3.Error) as e:
        print(f"提示：公共目录没跟订阅列表对上账（{type(e).__name__}），worker 下一轮会再对", file=err)
        return
    try:
        catalog.reconcile(conn, data_root)
    except (catalog.CatalogSourceError, sqlite3.Error) as e:
        print(f"提示：公共目录没跟订阅列表对上账（{e}），worker 下一轮会再对", file=err)
    finally:
        conn.close()


CHECK_MAX_LISTED = 20


def _check(args, lib, out, err) -> int:
    """只检查有没有新内容（tracking.check，只调免费的列表请求），不处理、不调模型、不读钥匙。
    拿处理锁：跟 worker 不同时动订阅列表和处理记录。"""
    from cloud.processing import seam
    from cloud.public import library
    from cloud.public import subscriptions as subs
    from cloud.worker import scheduler
    where = "spark-cloud admin subscription check"
    item = subs.find(lib, args.sub_id)
    if not item:
        print(f"{where}：没有这个订阅：{args.sub_id}", file=err)
        return EXIT_FAIL
    library.ensure(lib)
    try:
        with scheduler.processing_lock(lib):
            got = seam.check(lib, item)
    except scheduler.Busy as e:
        print(f"{where}：{e}", file=err)
        return EXIT_FAIL
    name = item.get("name") or ""
    if got.get("error"):
        print(f"{where}：「{name}」检查失败：{got['error']}", file=err)
        return EXIT_FAIL
    entries = got.get("new_entries") or []
    print(f"「{name}」新内容 {got.get('new_count') or 0} 条，等转写 {got.get('waiting_count') or 0} 条，"
          f"列表里共 {got.get('total') or 0} 条" + ("（只看了最新的一段）" if got.get("capped") else ""), file=out)
    for e in entries[:CHECK_MAX_LISTED]:
        print(f"  {e.get('publish_date') or '-'}  {e.get('title') or e.get('id')}", file=out)
    if len(entries) > CHECK_MAX_LISTED:
        print(f"  ……另有 {len(entries) - CHECK_MAX_LISTED} 条没列出", file=out)
    if entries:
        print("这条命令不处理（钥匙只在 worker 进程里）。worker 下一轮会处理；要马上处理，"
              "在主机上跑 sudo systemctl restart spark-worker（worker 启动后先跑一轮）", file=out)
    return EXIT_OK
