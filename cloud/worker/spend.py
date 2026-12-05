"""worker 查模型用量、记快照、判断预算（云端第 2 步方案第 6 节，第 8 批）。

查用量：GET https://openrouter.ai/api/v1/key，请求头 Authorization: Bearer <钥匙>（普通钥匙就行）。
返回 {"data": {...}}，这里只用 data.usage（这把钥匙的累计花费）和 data.usage_monthly（当前 UTC 自然月的花费）。
官方文档 2026-12-04 查过（页面没有日期）。文档里「美元」和「credits」混用：按美元算，1:1 未验证。
GET /api/v1/credits 要管理钥匙，不用。

几条固定的做法：
- 地址写死成 policy.USAGE_URL，每次发请求之前都经 policy.check_usage_url 核对；UA 只能是 Spark/1.0。
- 不跟随跳转：urllib 跟随跳转时会把 Authorization 带到新主机。3xx 一律算失败。
- 超时 15 秒，返回最多读 64 KB。
- 不在一次查询里重试。这个接口有按 IP 的突发限速：一轮里查失败一次，这一轮就不再查（Meter），
  下一轮再试。
- 钥匙只在内存里（UsageSource 的私有属性，repr 不带）。报错文字是写死的几句加 HTTP 状态码或异常类名，
  不带返回体、不带异常原文；交出去之前再过一遍 _scrub。钥匙不进日志、任务记录、worker_state、后台页面。

什么时候查（Meter，scheduler.py 调）：
- 每轮开头，要检查的订阅不是空的才查一次（没有订阅的轮次一次都不查）。
- 每个任务调 seam.process 之前：这一轮已经查到过就用最近那条，没有才现查；调完再查一次。
  上一个任务的「后」就是下一个任务的「前」（检查订阅不花模型的钱）。

预算闸门（gate）：每次要调 seam.process 之前判断一次。cloud.json 的预算项每次都重读（scheduler.Worker.budget），
跟管理后台看到的是同一个数；读不出来时用启动时的值，记一行日志。UTC 月初 15 分钟以内的快照不用来判断。本月花费按 cloud/public/spend_store 的定义算，
用的是本月最后一次成功查到的值。查用量失败不让处理停下：本月有成功的值就照那个值判（同一把钥匙在同一个月里
花费只增不减，已经到上限的仍然停）；本月一次都没查到，放行。
- 到提醒线（默认 80%）：记一条 warn 事件（一个月一条）、写审计 budget.warn、记一行日志，
  再打一行告警 SPARK_ALERT kind=budget_warn（cloud/alerts.py；Cloud Monitoring 按它发邮件，一个月一次）。
- 到上限：记一条 pause 事件（只在从「没停」变成「停」时记）、写审计 budget.pause；返回 paused。
  本月第一次停（本月还没有 pause 事件）时打一行告警 SPARK_ALERT kind=budget_pause；同一个月调高上限后又停，不再打。
- 停着的时候花费又低于上限（管理员调高了上限）：记一条 resume 事件、写审计 budget.resume。
- 下个月自动恢复：新的月份没有 pause 事件，本月花费从新的快照算起。
审计的 actor 是 worker（不是账号 id）。
"""

from __future__ import annotations

import decimal
import http.client
import json
import sqlite3
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Optional

from cloud import alerts, config
from cloud.accounts.common import audit
from cloud.db.connection import transaction
from cloud.processing import policy as _policy
from cloud.public import admin_requests, spend_store

TIMEOUT = 15
MAX_BYTES = 64 * 1024
MAX_USD = 10_000_000          # 只挡明显不对的数
ACTOR = "worker"


class UsageError(RuntimeError):
    """查用量失败。消息是给人看的原因，不带钥匙、返回体、异常原文。"""


@dataclass(frozen=True)
class Usage:
    total_micros: int
    month_micros: int


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None              # 不跟：urllib 随即抛 HTTPError（3xx）


_OPENER = urllib.request.build_opener(_NoRedirect)


def _open(req: urllib.request.Request, timeout: float):
    """真正发请求的地方。测试换成替身。"""
    return _OPENER.open(req, timeout=timeout)


def _scrub(text: object, secrets: list[str]) -> str:
    out = str(text or "")
    for s in secrets:
        if s:
            out = out.replace(s, "***")
    return out


def _micros(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise UsageError(f"返回里的 {name} 不是数字")
    d = decimal.Decimal(str(value))
    if not d.is_finite() or d < 0 or d > MAX_USD:
        raise UsageError(f"返回里的 {name} 不在合理范围")
    return int((d * config.MICROS_PER_USD).to_integral_value(rounding=decimal.ROUND_HALF_UP))


def parse(raw: bytes) -> Usage:
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise UsageError("返回的不是 JSON") from None
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        raise UsageError("返回里没有 data")
    return Usage(total_micros=_micros(data.get("usage"), "usage"),
                 month_micros=_micros(data.get("usage_monthly"), "usage_monthly"))


def fetch(api_key: str, *, url: str = _policy.USAGE_URL, timeout: float = TIMEOUT) -> Usage:
    """查一次用量。地址不对抛 PolicyError（一个请求都不发）；查不到抛 UsageError。"""
    _policy.check_usage_url(url)
    if not api_key:
        raise UsageError("没有钥匙")
    req = urllib.request.Request(url, method="GET", headers={
        "Authorization": f"Bearer {api_key}", "User-Agent": _policy.USAGE_USER_AGENT, "Accept": "application/json"})
    _policy.check_usage_user_agent(req.get_header("User-agent"))
    try:
        with _open(req, timeout) as resp:
            raw = resp.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        code = e.code
        try:
            e.close()
        except Exception:  # noqa: BLE001
            pass
        raise UsageError(f"OpenRouter 回了 HTTP {code}") from None
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as e:
        raise UsageError(f"连不上 OpenRouter（{type(e).__name__}）") from None
    if len(raw) > MAX_BYTES:
        raise UsageError("返回太大")
    return parse(raw)


class UsageSource:
    """worker 用的查询入口：拿着钥匙，调一次查一次。repr 不带钥匙，不能 pickle。"""

    __slots__ = ("_key",)

    def __init__(self, api_key: str):
        self._key = api_key or ""

    def __call__(self) -> Usage:
        return fetch(self._key)

    @property
    def secrets(self) -> list[str]:
        return [self._key] if self._key else []

    def __repr__(self) -> str:
        return "UsageSource(openrouter)"

    __str__ = __repr__

    def __reduce__(self):
        raise TypeError("UsageSource 不能 pickle")


class Meter:
    """一个 worker 进程一份：发查询、记快照、记失败。source 为 None 时什么都不查（测试、排查用）。"""

    def __init__(self, source: Optional[Callable[[], Usage]], *, log: Callable[[str], None],
                 secrets: Optional[list[str]] = None):
        self.source = source
        self._log = log
        self._secrets = list(secrets or []) + list(getattr(source, "secrets", []) or [])
        self._fresh: Optional[dict] = None
        self._failed = False

    @property
    def enabled(self) -> bool:
        return self.source is not None

    def begin_round(self) -> None:
        """新的一轮（或两轮之间执行管理请求的一趟）：上一趟的结果和失败标记都清掉。"""
        self._fresh = None
        self._failed = False

    def _fail(self, conn: sqlite3.Connection, reason: str) -> None:
        self._failed = True
        text = _scrub(reason, self._secrets)
        self._log(f"查用量失败：{text}（处理照常；这一轮不再查）")
        try:
            admin_requests.beat(conn, spend_store.STATE_ERROR, text)
        except sqlite3.Error as e:
            self._log(f"查用量的失败写不进库：{type(e).__name__}")

    def refresh(self, conn: sqlite3.Connection, now: Optional[int] = None) -> Optional[dict]:
        """现查一次，记成快照并返回。没配、这一轮已经失败过、这次失败：返回 None。"""
        if self.source is None or self._failed:
            return None
        try:
            usage = self.source()
        except UsageError as e:
            self._fail(conn, str(e))
            return None
        except _policy.PolicyError as e:
            self._fail(conn, str(e))
            return None
        except Exception as e:  # noqa: BLE001  查用量出什么错都不能让处理停下
            self._fail(conn, f"查用量出错（{type(e).__name__}）")
            return None
        try:
            snap = spend_store.record_snapshot(conn, usage.total_micros, usage.month_micros, now)
        except (sqlite3.Error, ValueError) as e:
            self._fail(conn, f"快照写不进库（{type(e).__name__}）")
            return None
        self._fresh = snap
        return snap

    def current(self, conn: sqlite3.Connection, now: Optional[int] = None) -> Optional[dict]:
        """这一轮查到过就用最近那条，没有才现查。"""
        if self._fresh is not None:
            return self._fresh
        return self.refresh(conn, now)


@dataclass(frozen=True)
class Verdict:
    spend: Optional[int]       # 本月花费；None 表示本月还没有快照
    budget: int
    warn_line: int
    paused: bool


def _detail(spend: int, budget: int, percent: int) -> str:
    return (f"本月 {spend_store.micros_to_usd(spend)} 美元，上限 {spend_store.micros_to_usd(budget)} 美元，"
            f"提醒线 {percent}%")


def gate(conn: sqlite3.Connection, budget: config.BudgetConfig, *, log: Callable[[str], None],
         now: Optional[int] = None) -> Verdict:
    """判断这次能不能调 seam.process。事件和审计在同一个写事务里。
    本月花费不算 UTC 月初 15 分钟以内的快照（spend_store.MONTH_START_SETTLE_SECONDS）：那时的 usage_monthly
    可能还是上个月的数。只剩这些快照时当「未知」，放行、不记事件。budget 由调用方每次重读 cloud.json 给。"""
    t = spend_store._now(now)
    month = spend_store.month_of(t)
    lines: list[str] = []
    alert_lines: list[tuple[str, str]] = []
    with transaction(conn):
        spend = spend_store.month_spend(conn, t, settle_seconds=spend_store.MONTH_START_SETTLE_SECONDS)
        limit, _src = spend_store.effective_budget(conn, budget.budget_micros)
        warn_line = limit * budget.warn_percent // 100
        paused = False
        if spend is not None:
            detail = _detail(spend, limit, budget.warn_percent)
            if spend >= warn_line and spend_store.add_event(conn, month, "warn", t, detail):
                audit(conn, ACTOR, "budget.warn", month, detail, at=t)
                lines.append(f"预算提醒：{detail}")
                alert_lines.append(("budget_warn", f"本月模型花费到了提醒线：{detail}"))
            state = spend_store.pause_state(conn, month)
            if spend >= limit:
                paused = True
                if state != "pause":
                    if state is None:            # 本月第一次停（resume 只跟在 pause 后面）
                        alert_lines.append(("budget_pause", f"本月模型花费到了上限，暂停处理：{detail}"))
                    spend_store.add_event(conn, month, "pause", t, detail)
                    audit(conn, ACTOR, "budget.pause", month, detail, at=t)
                    lines.append(f"预算到上限，暂停处理：{detail}")
            elif state == "pause":
                spend_store.add_event(conn, month, "resume", t, detail)
                audit(conn, ACTOR, "budget.resume", month, detail, at=t)
                lines.append(f"预算低于上限，恢复处理：{detail}")
    for line in lines:
        log(line)
    for kind, text in alert_lines:            # 事务提交以后才打：回滚了就不告警
        alerts.emit(kind, text)
    return Verdict(spend=spend, budget=limit, warn_line=warn_line, paused=paused)
