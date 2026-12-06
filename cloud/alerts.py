"""告警行（发邮件那一批）：进程往标准错误打一行固定格式的日志，Cloud Monitoring 按日志发告警邮件。

格式：SPARK_ALERT kind=<种类> <说明>
- 行首就是 SPARK_ALERT，前面不加时间（journald 自己记时间）。cloud-setup.sh --monitoring 建的告警策略只认行首、
  且只认 spark-worker、spark-mailer 两个单元（这两个进程的普通日志行都以 [时间] 开头，接口进程的访问日志里
  出现这串字也对不上）。
- 种类只能是 KINDS 里的几个。说明里的换行、控制字符换成空格，最长 MAX_TEXT 个字符。
- 不写钥匙、邮箱、验证码：调用方只传固定的话加数字、订阅名。

只用标准库。不发邮件、不联网：发告警邮件的是 GCP 的 Cloud Monitoring（通道 <部署名>-alert-email）。
"""

from __future__ import annotations

import sys
from typing import Optional, TextIO

PREFIX = "SPARK_ALERT"
KINDS = (
    "budget_warn",      # 本月模型花费到提醒线（worker，一个月一次）
    "budget_pause",     # 到上限，暂停处理（worker，一个月一次）
    "disk_full",        # 数据盘用量超过 90%（worker，一天最多一次）
    "job_failures",     # 同一个订阅连续几次任务失败（worker）
    "mail_failed",      # 验证码邮件连续发不出去（mailer）
)
MAX_TEXT = 300

# 心跳：worker 每小时打一行，固定的一句，行首没有前缀（同 SPARK_ALERT）。
# cloud-setup.sh --monitoring 的日志指标 <部署名>-worker-heartbeat 数它；2 小时数不到就发邮件：
# 防止字段名写错、Ops Agent 停了或 worker 没在跑，导致告警悄悄失效。
HEARTBEAT_LINE = "SPARK_HEARTBEAT worker"
HEARTBEAT_EVERY_SECONDS = 3600


def line(kind: str, text: str) -> str:
    """拼一行告警。种类不认识抛 ValueError。"""
    if kind not in KINDS:
        raise ValueError(f"不认识的告警种类：{kind}")
    clean = "".join(ch if ch.isprintable() else " " for ch in str(text or ""))
    clean = " ".join(clean.split())[:MAX_TEXT]
    return f"{PREFIX} kind={kind} {clean}".rstrip()


def heartbeat(stream: Optional[TextIO] = None) -> str:
    """打一行固定的心跳到标准错误，返回这一行。"""
    print(HEARTBEAT_LINE, file=stream or sys.stderr, flush=True)
    return HEARTBEAT_LINE


def emit(kind: str, text: str, stream: Optional[TextIO] = None) -> str:
    """打一行告警到标准错误（systemd 收进 journald），返回这一行。"""
    out = line(kind, text)
    print(out, file=stream or sys.stderr, flush=True)
    return out
