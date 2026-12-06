"""admin mail：改 cloud.json 的 mail 段、核对发信配置（cloud/admin/cli.py 挂这两条命令）。

- mail set：改 enabled、from_addr、from_name（没给的项保持原值）。只动 mail 段，cloud.json 的其他项原样留着。
  改完先用 config.load_mail_file 核对，核对不过就不写。写法：数据根目录里用 tempfile.mkstemp 建临时文件
  （名字随机，预先放的符号链接挡不住）、fchmod 改在 fd 上、fsync、os.replace 换名。cloud.json 是符号链接就拒绝。
  以 root 跑直接拒绝（root 写这个目录会被符号链接利用）：用 spark-admin，它以 spark 身份跑。
  顺序：开事务，插审计，换名，提交。提交失败：用原内容把 cloud.json 还原（同样原子写），报错，审计随回滚消失。
  cloud.json 的 mail 里已经有 host、port、security、username、public_url（或别的不认识的项）：报错，不写。
- mail check：只读。用 config.load_mail_file 读 cloud.json 的 mail 段，再用 config.load_mail 加上
  /etc/spark/mailer.conf（config.MAILER_CONF）里的 SMTP 项核对。打印生效的值，不碰 SMTP 密码。
  mailer.conf 只按文件读，不读进程环境变量里的 SPARK_CLOUD_SMTP_*：admin 的 shell 里没有它们，mailer 进程的值来自这个文件。
  真主机上 /etc/spark 是 root 0700，spark 读不到：--mailer-conf - 从标准输入读
  （sudo cat /etc/spark/mailer.conf | spark-admin mail check --mailer-conf -）。读不到时报错写明这条命令。
  找回密码网页地址：mailer.conf 的 SPARK_CLOUD_PUBLIC_URL（可选，覆盖项）；没写就用 https://<主域名>。
  主域名：--domain 给了就用它（主机上从 /etc/spark/site.env 读：spark-admin 以 spark 身份跑，读不到 site.env，
  而 mailer 实际用的是 site.env 的）；没给就用 cloud.json 的 domain，输出里写明这是估计，跟 site.env 可能不同。
  cloud.json 读不了（坏了）：按「不通过」报出，返回 1，不抛栈。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile

from cloud import config, db
from cloud.accounts.common import ADMIN_ACTOR, audit

EXIT_OK = 0
EXIT_FAIL = 1


def parse_mailer_conf(text: str) -> dict:
    """mailer.conf 的内容变成环境变量字典。规则同 systemd 的 EnvironmentFile：# 或 ; 开头是注释，
    KEY=value，value 两端成对的引号去掉。"""
    env = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or s[0] in "#;" or "=" not in s:
            continue
        key, value = s.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        env[key.strip()] = value
    return env


MAILER_CONF_HINT = "要以 root 读 mailer.conf，用这条命令：sudo cat /etc/spark/mailer.conf | spark-admin mail check --mailer-conf -"


def _read_mailer_conf(path: str, stdin=None) -> dict:
    """path 是 - 时从标准输入读。读不到（PermissionError）抛出，由调用方写提示。"""
    if path == "-":
        return parse_mailer_conf((stdin or sys.stdin).read())
    try:
        with open(path, encoding="utf-8") as f:
            return parse_mailer_conf(f.read())
    except FileNotFoundError:
        return {}


def _validate(data: dict, data_root: str) -> config.MailConfig:
    """把候选的 cloud.json 放进临时目录，交给 config.load_mail_file 核对（核对函数只认数据根目录）。"""
    tmp = tempfile.mkdtemp(prefix="spark-mail-check-")
    try:
        os.chmod(tmp, 0o700)
        with open(os.path.join(tmp, config.FILE_NAME), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        return config.load_mail_file(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _write_json_atomic(path: str, data: dict, mode: int | None = None) -> None:
    """数据根目录里 mkstemp 建临时文件（名字随机），权限用 fchmod 改在 fd 上（mode 不给就跟原文件一样），
    fsync 后 os.replace 换名。path 是符号链接就拒绝（调用方已查过一次；这里再查一次，换名前最后挡一道）。"""
    directory = os.path.dirname(path) or "."
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise OSError("cloud.json 是符号链接")
    want = (st.st_mode & 0o7777) if mode is None else mode
    fd, tmp = tempfile.mkstemp(prefix=".cloud.json.", suffix=".new", dir=directory)
    try:
        os.fchmod(fd, want)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_original(path: str) -> tuple[bytes, int]:
    """原内容和权限，还原时用。"""
    with open(path, "rb") as f:
        raw = f.read()
    return raw, os.lstat(path).st_mode & 0o7777


def _restore(path: str, raw: bytes, mode: int) -> None:
    """用原内容把文件还原（同样原子写：mkstemp、fchmod、fsync、replace）。"""
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".cloud.json.", suffix=".restore", dir=directory)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def run_set(args, data_root: str, out, err) -> int:
    where = "spark-cloud admin mail set"
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        print(f"{where}：不以 root 跑（root 往数据根目录写文件，会被符号链接利用）。改用 spark-admin mail set …，它以 spark 身份跑", file=err)
        return EXIT_FAIL
    enable = getattr(args, "mail_enabled", None)
    if enable is None and args.from_addr is None and args.from_name is None:
        print(f"{where}：什么都没给。至少给 --from-addr、--from-name、--enable、--disable 之一", file=err)
        return EXIT_FAIL
    path = os.path.join(data_root, config.FILE_NAME)
    if os.path.islink(path):
        print(f"{where}：没写。{path} 是符号链接，不改它", file=err)
        return EXIT_FAIL
    if not os.path.isfile(path):
        print(f"{where}：{path} 不存在。先跑 admin init", file=err)
        return EXIT_FAIL
    try:
        data = config.read_file(data_root)
        old = data.get("mail", {})
        if not isinstance(old, dict):
            raise config.ConfigError(f"{config.FILE_NAME} 的 mail：要是对象")
        mail = dict(old)               # 已有的 host 这类项原样带着：核对时报错，不悄悄删
        if enable is not None:
            mail["enabled"] = enable
        if args.from_addr is not None:
            mail["from_addr"] = args.from_addr
        if args.from_name is not None:
            mail["from_name"] = args.from_name
        new = dict(data)
        new["mail"] = mail
        got = _validate(new, data_root)
    except config.ConfigError as e:
        print(f"{where}：没写。{e}", file=err)
        return EXIT_FAIL
    try:
        conn = db.open_db(data_root)
    except FileNotFoundError as e:
        print(f"{where}：没写。{e}", file=err)
        return EXIT_FAIL
    replaced = False
    try:
        raw, orig_mode = _read_original(path)
        try:
            # 顺序：开事务，插审计，换名，提交。提交失败时文件已经换成新的：下面还原。
            conn.execute("BEGIN IMMEDIATE")
            audit(conn, ADMIN_ACTOR, "mail.set", "",
                  f"enabled={int(got.enabled)} from_addr={got.from_addr} from_name={got.from_name}")
            _write_json_atomic(path, new)
            replaced = True            # 从这里起，文件已换成新的
            conn.execute("COMMIT")
            replaced = False
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            if replaced:
                try:
                    _restore(path, raw, orig_mode)
                except OSError:
                    print(f"{where}：严重：提交失败，用原内容还原 {path} 也失败了。现在文件里是新内容，没有审计。人工核对", file=err)
                    raise
                replaced = False
            raise
    except sqlite3.Error as e:
        print(f"{where}：没写。数据库出错：{e.__class__.__name__}。{path} 保持原样，没有审计", file=err)
        return EXIT_FAIL
    except OSError as e:
        print(f"{where}：没写。写 {path} 出错：{e.__class__.__name__}", file=err)
        return EXIT_FAIL
    finally:
        conn.close()
    print(f"已更新 {config.FILE_NAME} 的 mail 段：发信{'开' if got.enabled else '关'}，"
          f"发件地址 {got.from_addr or '（空）'}，发件人 {got.from_name}", file=out)
    print("接口进程只在启动时读 mail.enabled：改完要重启 spark-api 和 spark-mailer", file=out)
    return EXIT_OK


def run_check(args, data_root: str, out, err, stdin=None, cfg=None) -> int:
    where = "spark-cloud admin mail check"
    conf = getattr(args, "mailer_conf", None) or config.MAILER_CONF
    given = getattr(args, "domain", None)      # --domain：调用方从 site.env 读到的主域名（mailer 实际用的）
    try:
        if given:
            domain = config._domain(given, "--domain")
        else:
            domain = getattr(cfg, "domain", "") or config.read_file(data_root).get("domain", "") or ""
        base = config.load_mail_file(data_root)
        if not base.enabled:
            print("发信没开（cloud.json 没有 mail 段，或 enabled 不是 true）：不核对 SMTP 项", file=out)
            return EXIT_OK
        try:
            env = _read_mailer_conf(conf, stdin)
        except PermissionError:
            print(f"{where}：不通过。读不了 {conf}（没有权限：/etc/spark 是 root 0700，spark 用户进不去）。{MAILER_CONF_HINT}", file=err)
            return EXIT_FAIL
        got = config.load_mail(data_root, env, domain=domain)
    except (config.ConfigError, OSError) as e:
        print(f"{where}：不通过。{e}", file=err)
        return EXIT_FAIL
    print("发信配置核对通过（没有连 SMTP，也没有核对密码）：", file=out)
    print(f"  SMTP：{got.host}:{got.port}（{got.security}），登录用户名 {got.username or '（不登录）'}", file=out)
    print(f"  发件：{got.from_name} <{got.from_addr}>", file=out)
    note = ""
    if got.public_url and not env.get(config.ENV_PUBLIC_URL):
        note = "（默认：https://<主域名>，主域名取自 --domain）" if given else \
            "（默认：https://<主域名>。按 cloud.json 估计，跟 site.env 可能不同；用 --domain <主域名> 核对）"
    print(f"  找回密码网页地址前缀：{got.public_url or '（没配）'}{note}", file=out)
    return EXIT_OK
