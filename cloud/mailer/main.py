"""spark-cloud mailer：发忘记密码的验证码邮件（发邮件那一批）。

- 轮询 password_resets 表里该发的请求（接口进程写的 pending 行），每 POLL_SECONDS 秒一次。
- 每领一个请求（cloud/accounts/resets.claim_next）：生成 8 位验证码，库里只写加盐的散列，然后发信。
  验证码原文只在内存里交给 smtp.send，不落盘、不进日志。
- 同一个账号有新请求时旧码作废；账号已停用、不是普通用户时不发（领的时候再核一次）。
- 发失败：这个码作废，过一会儿用新码再发；一共 resets.MAX_SEND_ATTEMPTS 次，之后标 failed、写一行日志、
  打告警行 SPARK_ALERT kind=mail_failed（一小时最多一行，后面那行带上这期间又失败了几个）。
- SMTP 密码只从 mailer 自己的环境变量 SPARK_CLOUD_SMTP_PASSWORD 读：prepare() 一启动就读进内存，
  随即从 os.environ 删掉（照 cloud/worker/env_keys.py 的做法）；Linux 上关掉进程转储。密码可以没有：
  cloud.json 的 mail.username 为空时不登录。username 不为空、密码却是空的，拒绝启动（多半是取密钥失败了）。
- SMTP 往哪儿登录（host、port、security、username）只从 /etc/spark/mailer.conf 经 spark-mailer.service 的
  EnvironmentFile 进环境变量（config.load_mail）；cloud.json 里写了这四项也拒绝启动。
- cloud.json 的 mail 写错：拒绝启动，返回 2。mail.enabled 为假：不发信，只空转等停止信号（单元照常在跑）。
- 日志写标准错误：只写请求 id 的前 8 位、第几次、异常类名。不写邮箱、验证码、密码。
- SIGTERM、SIGINT：发完手上这一封就退出。
"""

from __future__ import annotations

import os
import signal
import sqlite3
import sys
import threading
import time
from typing import Callable, Mapping, MutableMapping, Optional

from cloud import alerts, config, db
from cloud.accounts import resets
from cloud.mailer import smtp

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
POLL_SECONDS = 5
MAX_PER_ROUND = 20
ALERT_EVERY_SECONDS = 3600

SUBJECT = "Spark Cloud 重设密码的验证码"
BODY = ("你的验证码是：{code}\n\n"
        "{minutes} 分钟内有效，只能用一次。\n"
        "如果收到多封，以最新一封为准。\n"
        "在 Spark 的「忘记密码」页面输入这个验证码，再设一个新密码。\n"
        "{page}\n"
        "如果不是你本人要重设密码，不用理会这封邮件，你的密码不会变。\n")


RESET_PAGE_PATH = "/account/reset"
PAGE_LINE = "也可以直接在网页上重设：{url}\n"


def reset_page_line(mail: config.MailConfig) -> str:
    """邮件里写找回密码网页地址的那一行（带结尾换行）。没有主域名、mailer.conf 也没配 SPARK_CLOUD_PUBLIC_URL 就返回空串（默认是 https://<主域名>）。"""
    return PAGE_LINE.format(url=mail.public_url + RESET_PAGE_PATH) if mail.public_url else ""


class SmtpSecret:
    """进程内的 SMTP 密码。repr 不带值，不能 pickle。"""

    __slots__ = ("_value",)

    def __init__(self, value: str = ""):
        object.__setattr__(self, "_value", value or "")

    def __setattr__(self, name, value):
        raise AttributeError("SmtpSecret 不能改")

    def __repr__(self) -> str:
        return f"SmtpSecret({'已配' if self._value else '没配'})"

    __str__ = __repr__

    def __reduce__(self):
        raise TypeError("SmtpSecret 不能序列化")

    def __bool__(self) -> bool:
        return bool(self._value)

    def reveal(self) -> str:
        """只在登录 SMTP 那一下用。"""
        return self._value


def take(env: Optional[Mapping[str, str]] = None) -> SmtpSecret:
    """读出 SMTP 密码，再从 os.environ（和给了的 env 字典）里删掉。"""
    src = os.environ if env is None else env
    value = src.get(config.ENV_SMTP_PASSWORD) or ""
    os.environ.pop(config.ENV_SMTP_PASSWORD, None)
    if env is not None and isinstance(env, MutableMapping):
        env.pop(config.ENV_SMTP_PASSWORD, None)
    return SmtpSecret(value)


def _log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def prepare(env: Optional[Mapping[str, str]] = None, log: Optional[Callable[[str], None]] = None) -> SmtpSecret:
    """mailer 一启动就调：Linux 上关掉进程转储，读出密码并从环境变量里删掉。"""
    from cloud.worker import env_keys       # 只用它的 disable_dumping（同一套 prctl 做法）
    env_keys.disable_dumping(log or _log)
    return take(env)


class Mailer:
    def __init__(self, data_root: str, mail: config.MailConfig, secret: SmtpSecret, *,
                 send: Callable[..., None] = smtp.send, log: Optional[Callable[[str], None]] = None,
                 make_code: Callable[[], str] = resets.new_code, clock: Callable[[], float] = time.time,
                 stop: Optional[threading.Event] = None, alert_stream=None):
        self.data_root = data_root
        self.mail = mail
        self._secret = secret
        self._send = send
        self._log = log or _log
        self._make_code = make_code
        self._clock = clock
        self.stop = stop or threading.Event()
        self._alert_stream = alert_stream
        self._last_alert: Optional[float] = None
        self._unreported = 0

    def _now(self) -> int:
        return int(self._clock())

    def _failed_for_good(self) -> None:
        """一个请求发了几次都没发出去：一小时最多打一行告警，带上这期间失败了几个。"""
        self._unreported += 1
        t = self._clock()
        if self._last_alert is not None and t - self._last_alert < ALERT_EVERY_SECONDS:
            return
        alerts.emit("mail_failed", f"验证码邮件连续 {resets.MAX_SEND_ATTEMPTS} 次没发出去，"
                                   f"{self._unreported} 个找回请求标成失败。看 journalctl -u spark-mailer",
                    stream=self._alert_stream)
        self._last_alert = t
        self._unreported = 0

    def send_one(self, conn: sqlite3.Connection) -> bool:
        """领一个请求并发出去。没有该发的返回 False。"""
        claim = resets.claim_next(conn, self._now(), make_code=self._make_code, on_exhausted=self._failed_for_good)
        if claim is None:
            return False
        rid = claim.request_id[:8]
        body = BODY.format(code=claim.code, minutes=resets.CODE_TTL_SECONDS // 60, page=reset_page_line(self.mail))
        try:
            self._send(self.mail, self._secret.reveal(), claim.email, SUBJECT, body)
        except smtp.MailError as e:
            final = resets.mark_send_failed(conn, claim, self._now())
            if final:
                self._log(f"验证码邮件没发出去（{e}），请求 {rid} 第 {claim.attempt} 次，不再重试，标成失败")
                self._failed_for_good()
            else:
                self._log(f"验证码邮件没发出去（{e}），请求 {rid} 第 {claim.attempt} 次，过一会儿换新码再发")
            return True
        if resets.mark_sent(conn, claim, self._now()):
            self._log(f"验证码邮件已发出：请求 {rid}")
        else:
            self._log(f"验证码邮件已发出，但请求 {rid} 已被新请求取代，这个码不能用")
        return True

    def run_once(self) -> int:
        """跑一趟：作废过期的码，发等着的请求。返回这一趟处理了几个请求。"""
        if not self.mail.enabled:
            return 0
        conn = db.open_db(self.data_root)
        n = 0
        try:
            resets.cleanup(conn, self._now())
            while n < MAX_PER_ROUND and not self.stop.is_set():
                if not self.send_one(conn):
                    break
                n += 1
        finally:
            conn.close()
        return n

    def run_forever(self) -> int:
        if not self.mail.enabled:
            self._log("cloud.json 的 mail.enabled 不是 true：不发信，只等停止信号")
            self.stop.wait()
            return EXIT_OK
        self._log(f"mailer 开始：每 {POLL_SECONDS} 秒看一次等着发的验证码，发信服务器端口 {self.mail.port}"
                  f"（{self.mail.security}），{'登录' if self.mail.login else '不登录'}")
        while not self.stop.is_set():
            try:
                self.run_once()
            except (sqlite3.Error, OSError) as e:
                self._log(f"这一趟出错：{type(e).__name__}，{POLL_SECONDS} 秒后再试")
            self.stop.wait(POLL_SECONDS)
        return EXIT_OK


def check(mail: config.MailConfig, secret: SmtpSecret) -> None:
    """开了发信、要登录、却没有密码：抛 ConfigError（多半是取密钥失败）。"""
    if mail.enabled and mail.username and not secret:
        raise config.ConfigError(f"mail.username 不为空，但没有 SMTP 密码（环境变量 {config.ENV_SMTP_PASSWORD}）。"
                                 "看 journalctl -u spark-mailer-secrets")


def run(args, cfg: config.CloudConfig, env: Optional[Mapping[str, str]] = None, *,
        secret: Optional[SmtpSecret] = None, stop: Optional[threading.Event] = None,
        install_signals: bool = True, send: Callable[..., None] = smtp.send) -> int:
    if secret is None:
        secret = prepare(env)
    try:
        mail = config.load_mail(cfg.data_root, env, domain=cfg.domain)
        check(mail, secret)
    except config.ConfigError as e:
        print(f"spark-cloud mailer：配置有误：{e}", file=sys.stderr)
        return EXIT_USAGE
    stop = stop or threading.Event()
    if install_signals and threading.current_thread() is threading.main_thread():
        def on_signal(signum, frame):
            _log(f"收到信号 {signum}：发完手上这一封就退出")
            stop.set()
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
    mailer = Mailer(cfg.data_root, mail, secret, send=send, stop=stop)
    try:
        conn = db.open_db(cfg.data_root)      # 先建库、跑迁移；数据根目录不在就失败
        conn.close()
    except (sqlite3.Error, OSError) as e:
        print(f"spark-cloud mailer：打不开数据库（{type(e).__name__}）", file=sys.stderr)
        return EXIT_FAIL
    if getattr(args, "once", False):
        mailer.run_once()
        return EXIT_OK
    mailer.run_forever()
    _log("mailer 已退出")
    return EXIT_OK
