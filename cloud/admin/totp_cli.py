"""admin admin totp-setup / totp-clear：管理员的两步验证（v0.3 第 d 批，方案 6a.3、6a.5 节）。

- totp-setup <邮箱>：给一个 active 的管理员（admin 或 editor，方案 6a.6）生成动态码密钥，加密后写进 accounts.totp_secret_enc，同一个写事务里记审计
  console.totp_setup（只有账号 id，不写密钥）。提交以后才显示 otpauth:// 链接和 Base32 设置码，只显示这一次。
  本机有 qrencode 时在终端画二维码（链接经标准输入交给它，不放在参数里：参数别的用户用 ps 看得到）；没有就只显示设置码。
  已经设过的：不加 --reset 就拒绝；加了就换成新密钥，并作废这个账号的全部管理后台会话。
- totp-unlock <邮箱>：解开「24 小时动态码错满 10 次」的锁（cloud/console/auth.TOTP_FAIL_CAP），记审计 console.totp_unlock。
  只是从这一刻起重新数，不改密钥、不作废会话。totp-setup（含 --reset）也算一次解锁。
- totp-clear <邮箱> --yes：清掉密钥（公网登录从此拒绝），作废这个账号的全部管理后台会话，记审计 console.totp_clear。
- 钥匙文件：默认 totp.KEY_FILE（/etc/spark/console-totp.key）。主机上 /etc/spark 是 root 0700，spark 读不到，
  用 --key-file - 从标准输入读：sudo cat /etc/spark/console-totp.key | spark-admin admin totp-setup <邮箱> --key-file -
- 不以 root 跑（往数据根目录写库，跟 mail set 一样）。
- 密钥原文只出现在标准输出这一次；不写日志、不进审计。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys

from cloud import db
from cloud.accounts import totp
from cloud.accounts.common import ADMIN_ACTOR, audit, now
from cloud.accounts.common import normalize_email
from cloud.accounts.store import CONSOLE_ROLES
from cloud.db.connection import transaction

EXIT_OK = 0
EXIT_FAIL = 1
KEY_HINT = ("要以 root 读钥匙文件，用这条命令：sudo cat /etc/spark/console-totp.key | "
            "spark-admin admin totp-setup <邮箱> --key-file -")
QR_TIMEOUT = 10


def add_parsers(asub, add_common, help_text: str) -> None:
    p = asub.add_parser("admin", help=help_text)
    add_common(p)
    s = p.add_subparsers(dest="action", metavar="动作")
    s.required = True
    x = s.add_parser("totp-setup", help="给管理员设两步验证（公网登录要用）；设置码只显示这一次")
    add_common(x)
    x.add_argument("email")
    x.add_argument("--key-file", dest="key_file", default=None,
                   help="加密钥匙文件（默认 /etc/spark/console-totp.key）。写 - 从标准输入读")
    x.add_argument("--reset", action="store_true", help="已经设过时换成新密钥（旧的验证器条目作废，管理后台会话全部作废）")
    x = s.add_parser("totp-unlock", help="解开动态码错太多次的锁（公网登录）")
    add_common(x)
    x.add_argument("email")
    x = s.add_parser("totp-clear", help="清掉管理员的两步验证（公网登录从此拒绝），管理后台会话全部作废")
    add_common(x)
    x.add_argument("email")
    x.add_argument("--yes", action="store_true", help="确认要清掉")


def _admin_row(conn: sqlite3.Connection, email: str):
    addr = normalize_email(email)
    row = conn.execute("SELECT id, email, role, status, totp_secret_enc FROM accounts WHERE email = ?",
                       (addr,)).fetchone()
    if row is None:
        raise LookupError("没有这个账号")
    if row["role"] not in CONSOLE_ROLES or row["status"] != "active":
        raise LookupError("这个账号不是在用的管理员（admin 或 editor）")
    return row


def _revoke_console(conn: sqlite3.Connection, account_id: str, t: int) -> int:
    return conn.execute("UPDATE sessions SET revoked_at = ? WHERE account_id = ? AND kind = 'console'"
                        " AND revoked_at IS NULL", (t, account_id)).rowcount


def _read_key(path, stdin) -> bytes:
    if path == "-":
        return totp.parse_key((stdin or sys.stdin).read(totp.MAX_KEY_FILE_BYTES + 1))
    return totp.read_key_file(path or totp.KEY_FILE)


def _qr(uri: str, out) -> bool:
    exe = shutil.which("qrencode")
    if not exe:
        return False
    try:
        r = subprocess.run([exe, "-t", "ANSIUTF8", "-o", "-"], input=uri.encode("utf-8"), capture_output=True,
                           timeout=QR_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    if r.returncode != 0 or not r.stdout:
        return False
    out.write(r.stdout.decode("utf-8", "replace"))
    return True


def run(args, data_root: str, out, err, stdin=None) -> int:
    action = args.action
    where = f"spark-cloud admin admin {action}"
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        print(f"{where}：不以 root 跑。用 spark-admin（它以 spark 身份跑）", file=err)
        return EXIT_FAIL
    if action == "totp-clear" and not args.yes:
        print(f"{where}：没改。要加 --yes 确认（清掉以后这个管理员不能经公网登录）", file=err)
        return EXIT_FAIL
    key = None
    if action == "totp-setup":
        try:
            key = _read_key(args.key_file, stdin)
        except PermissionError:
            print(f"{where}：没改。钥匙文件读不到（没有权限）。{KEY_HINT}", file=err)
            return EXIT_FAIL
        except FileNotFoundError:
            print(f"{where}：没改。钥匙文件不存在：先跑 spark-release switch（它会建 /etc/spark/console-totp.key）", file=err)
            return EXIT_FAIL
        except (OSError, totp.TotpKeyError) as e:
            print(f"{where}：没改。钥匙文件不对：{e.__class__.__name__}", file=err)
            return EXIT_FAIL
    try:
        conn = db.open_db(data_root)
    except (OSError, sqlite3.Error) as e:
        print(f"{where}：没改。{e.__class__.__name__}", file=err)
        return EXIT_FAIL
    try:
        try:
            row = _admin_row(conn, args.email)
        except (LookupError, ValueError) as e:
            print(f"{where}：没改。{e}", file=err)
            return EXIT_FAIL
        t = now()
        if action == "totp-unlock":
            from cloud.console.auth import totp_failures
            with transaction(conn):
                n = totp_failures(conn, row["id"], t)
                audit(conn, ADMIN_ACTOR, "console.totp_unlock", row["id"], f"failures_before={n}", at=t)
            print(f"已解锁 {row['email']} 的公网登录（解锁前 24 小时里动态码错 {n} 次）", file=out)
            return EXIT_OK
        if action == "totp-clear":
            with transaction(conn):
                had = conn.execute("UPDATE accounts SET totp_secret_enc = NULL, totp_last_step = NULL WHERE id = ?"
                                   " AND totp_secret_enc IS NOT NULL", (row["id"],)).rowcount
                n = _revoke_console(conn, row["id"], t)
                audit(conn, ADMIN_ACTOR, "console.totp_clear", row["id"], f"had={had} revoked_sessions={n}", at=t)
            print(f"已清掉 {row['email']} 的两步验证（原来{'有' if had else '没有'}），作废管理后台会话 {n} 个", file=out)
            return EXIT_OK
        if row["totp_secret_enc"] and not args.reset:
            print(f"{where}：没改。{row['email']} 已经设过两步验证；要换新的加 --reset（旧的验证器条目作废）", file=err)
            return EXIT_FAIL
        secret = totp.new_secret()
        stored = totp.encrypt_secret(key, row["id"], secret)
        with transaction(conn):
            cur = conn.execute("UPDATE accounts SET totp_secret_enc = ?, totp_last_step = NULL WHERE id = ?"
                               " AND role IN ('admin', 'editor')"
                               " AND status = 'active'", (stored, row["id"]))
            if cur.rowcount != 1:
                raise LookupError("这个账号不是在用的管理员")
            n = _revoke_console(conn, row["id"], t) if row["totp_secret_enc"] else 0
            audit(conn, ADMIN_ACTOR, "console.totp_setup", row["id"],
                  f"reset={int(bool(row['totp_secret_enc']))} revoked_sessions={n}", at=t)
    except LookupError as e:
        print(f"{where}：没改。{e}", file=err)
        return EXIT_FAIL
    except sqlite3.Error as e:
        print(f"{where}：没改。数据库出错：{e.__class__.__name__}", file=err)
        return EXIT_FAIL
    finally:
        conn.close()
    uri = totp.otpauth_uri(secret, row["email"])
    print(f"已给 {row['email']} 设两步验证。下面的内容只显示这一次，不要截图外传：", file=out)
    if not _qr(uri, out):
        print("（本机没有 qrencode，不画二维码：在验证器 App 里手动输入设置码）", file=out)
    print(f"设置码（Base32）：{totp.b32(secret)}", file=out)
    print(f"链接：{uri}", file=out)
    print("参数：TOTP、SHA1、6 位、30 秒。设好以后用公网登录页试一次。", file=out)
    return EXIT_OK
