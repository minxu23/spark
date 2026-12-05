"""通用的 SMTP 发信（发邮件那一批）。换哪家发信服务都只改 /etc/spark/mailer.conf，这里没有哪一家的专用代码。

- 只支持 587（STARTTLS）和 465（SSL）：GCE 挡 25 端口。端口和加密方式在 cloud/config.load_mail 里配对核对。
- 证书一律校验：ssl.create_default_context()（校验证书链和主机名）。STARTTLS 失败不退回明文。
- username 为空就不登录（按 IP 授权的服务）；不为空就用 mailer 环境变量里的密码登录。
- 出错抛 MailError，消息只带异常的类名：SMTP 的报错文字会回显收件人，不能进日志。
- 超时 TIMEOUT 秒。
"""

from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

from cloud.config import MAIL_PORTS, MailConfig

TIMEOUT = 20


class MailError(RuntimeError):
    """没发出去。消息只有异常类名，不带收件人、正文、密码。"""


def build_message(cfg: MailConfig, to_addr: str, subject: str, body: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((cfg.from_name, cfg.from_addr))
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False, usegmt=True)
    msg["Message-ID"] = make_msgid(domain=cfg.from_addr.rsplit("@", 1)[-1])
    msg.set_content(body)
    return msg


def send(cfg: MailConfig, password: str, to_addr: str, subject: str, body: str, *,
         timeout: float = TIMEOUT) -> None:
    """发一封纯文字邮件。失败抛 MailError。"""
    if MAIL_PORTS.get(cfg.security) != cfg.port or not cfg.host:
        raise MailError("发信配置不对")
    try:
        msg = build_message(cfg, to_addr, subject, body)
        context = ssl.create_default_context()
        if cfg.security == "ssl":
            client = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=timeout, context=context)
        else:
            client = smtplib.SMTP(cfg.host, cfg.port, timeout=timeout)
        try:
            if cfg.security == "starttls":
                client.ehlo()
                client.starttls(context=context)
                client.ehlo()
            if cfg.username:
                client.login(cfg.username, password)
            client.send_message(msg)
        finally:
            try:
                client.quit()
            except Exception:  # noqa: BLE001  已经发完或已经出错：关连接失败不要紧
                pass
    except MailError:
        raise
    except Exception as e:  # noqa: BLE001  smtplib、ssl、socket、邮件头的错一律只报类名
        raise MailError(type(e).__name__) from None
