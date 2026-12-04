"""费用统计的存取和算法（云端第 2 步方案第 6 节，第 8 批）。SQL 只在这里。

worker（cloud/worker/spend.py）和管理后台（cloud/console/spend.py）都用这里，所以放在 cloud/public/：
管理后台不许导入 cloud/worker/（tests/test_cloud_boundary.py），跟 admin_requests.py 的放法一样。
这个模块不联网，不碰钥匙。

快照（spend_snapshots，迁移 0004）：每条有累计值 total_micros（OpenRouter 的 usage）、本月值 month_micros
（usage_monthly，当前 UTC 自然月）、钥匙分段号 key_epoch。金额都是百万分之一美元的整数。

几个定义（方案 6.2 节有同样的文字）：
- 钥匙分段：写快照时，累计值比上一条快照小（倒退），就当换了钥匙，分段号加 1。只看累计值。
- 本月花费：只取 at 落在当前 UTC 自然月里的快照；每一段取最后一条的 month_micros，各段相加。
  换一次钥匙时 = 旧钥匙本月最后一次快照的 usage_monthly + 新钥匙最新的 usage_monthly；换几次都照此相加。
- 本月还没有快照：本月花费是「未知」（None），不是 0。预算闸门放行，页面写「本月还没有快照」。
- 跨月：上个月的快照一条都不算（usage_monthly 本来就按 UTC 月清零）。
- 每个任务的花费：任务后的累计值减任务前的累计值；两条不在同一段、或差是负数，记 0。
- 预算上限：server_settings 里管理员改过的值优先，没有就用 cloud.json 的 budget_usd（默认 500 美元）。

已知的缺口（写在这里，免得以为算准了）：
- 换钥匙以后新钥匙的累计值不比旧钥匙最后一条小：认不出换了钥匙，本月只算新钥匙的。
- 旧钥匙最后一次快照之后、换钥匙之前花的钱：没算进去。
- OpenRouter 的 usage_monthly 在 UTC 月初几时清零、数字有多少延迟：未验证。
- 「美元」和 OpenRouter 文档里的「credits」是不是 1:1：未验证，按美元算。
"""

from __future__ import annotations

import datetime as _dt
import sqlite3
import time
from typing import Iterable, Optional

from cloud.accounts.common import audit
from cloud.db.connection import transaction

SOURCE = "openrouter"
BUDGET_KEY = "budget_micros"
STALE_RED_SECONDS = 24 * 3600
STATE_ERROR = "spend_error"          # worker_state 的键：最近一次查用量失败（值是给人看的原因，不带钥匙）
EVENT_KINDS = ("warn", "pause", "resume")
PAUSE_MESSAGE = "本月预算已到上限，暂停处理"
# UTC 月初这么多秒以内的快照，不用来记 warn、pause（本月花费照算、照显示）。理由：OpenRouter 的
# usage_monthly 在月初几时清零、有多少延迟未验证；月初头几分钟查到的可能还是上个月的大数，
# 拿它判断会用掉本月唯一的一次提醒，还可能误停处理。15 分钟以后的快照才算数。
MONTH_START_SETTLE_SECONDS = 15 * 60


def _now(now: Optional[int] = None) -> int:
    return int(time.time()) if now is None else int(now)


def month_of(ts: int) -> str:
    return _dt.datetime.fromtimestamp(int(ts), tz=_dt.timezone.utc).strftime("%Y-%m")


def month_bounds(ts: int) -> tuple[int, int]:
    """ts 所在的 UTC 自然月：[开始, 下个月开始)，整数秒。"""
    t = _dt.datetime.fromtimestamp(int(ts), tz=_dt.timezone.utc)
    start = _dt.datetime(t.year, t.month, 1, tzinfo=_dt.timezone.utc)
    end = _dt.datetime(t.year + (t.month == 12), t.month % 12 + 1, 1, tzinfo=_dt.timezone.utc)
    return int(start.timestamp()), int(end.timestamp())


def micros_to_usd(micros) -> str:
    """给人看的美元写法：两位小数（不到 1 分的显示 4 位，免得小额都成 0.00）。"""
    if micros is None:
        return "—"
    n = int(micros)
    if 0 < abs(n) < 10_000:
        return f"{n / 1_000_000:.4f}"
    return f"{n / 1_000_000:.2f}"


# ---------------------------------------------------------------- 快照

def latest_snapshot(conn: sqlite3.Connection) -> Optional[dict]:
    r = conn.execute("SELECT id, at, total_micros, month_micros, key_epoch FROM spend_snapshots"
                     " WHERE source = ? ORDER BY at DESC, id DESC LIMIT 1", (SOURCE,)).fetchone()
    return dict(r) if r else None


def record_snapshot(conn: sqlite3.Connection, total_micros: int, month_micros: int,
                    now: Optional[int] = None) -> dict:
    """记一条快照，返回它（带分段号）。累计值比上一条小就开新的一段。"""
    total, month = int(total_micros), int(month_micros)
    if total < 0 or month < 0:
        raise ValueError("用量不能是负数")
    t = _now(now)
    with transaction(conn):
        prev = latest_snapshot(conn)
        epoch = 0
        if prev is not None:
            epoch = prev["key_epoch"] + (1 if total < prev["total_micros"] else 0)
        cur = conn.execute("INSERT INTO spend_snapshots (at, source, total_micros, month_micros, key_epoch)"
                           " VALUES (?, ?, ?, ?, ?)", (t, SOURCE, total, month, epoch))
        sid = cur.lastrowid
    return {"id": sid, "at": t, "total_micros": total, "month_micros": month, "key_epoch": epoch}


def sum_segments(rows: Iterable) -> Optional[int]:
    """rows：本月的快照，按时间先后排好，每条有 key_epoch、month_micros。
    每一段取最后一条的 month_micros，相加。没有快照返回 None。"""
    last: dict[int, int] = {}
    for r in rows:
        last[r["key_epoch"]] = r["month_micros"]
    if not last:
        return None
    return sum(last.values())


def _month_rows(conn: sqlite3.Connection, now: int, settle_seconds: int = 0) -> list:
    start, end = month_bounds(now)
    return conn.execute("SELECT at, total_micros, month_micros, key_epoch FROM spend_snapshots"
                        " WHERE source = ? AND at >= ? AND at < ? ORDER BY at, id",
                        (SOURCE, start + max(0, int(settle_seconds)), end)).fetchall()


def month_spend(conn: sqlite3.Connection, now: Optional[int] = None, *, settle_seconds: int = 0) -> Optional[int]:
    """本月花费（百万分之一美元）。本月还没有快照返回 None（未知）。
    settle_seconds：月初这么多秒以内的快照不算（预算闸门传 MONTH_START_SETTLE_SECONDS；显示用 0）。"""
    return sum_segments(_month_rows(conn, _now(now), settle_seconds))


def daily_spend(conn: sqlite3.Connection, now: Optional[int] = None) -> list[dict]:
    """本月每天的花费（按快照算）：[{day, micros}]，只列有快照的日子。
    某天的花费 = 当天最后一条快照时的本月累计 − 前一个有快照的日子的本月累计（本月第一天前算 0）。
    差是负数的记 0（usage_monthly 月初清零有延迟时会这样）。"""
    t = _now(now)
    out: list[dict] = []
    last: dict[int, int] = {}          # 每一段到目前为止最后一条的本月值（一趟扫完，不重算前面的）
    by_day: dict[str, int] = {}
    for r in _month_rows(conn, t):
        last[r["key_epoch"]] = r["month_micros"]
        day = _dt.datetime.fromtimestamp(r["at"], tz=_dt.timezone.utc).strftime("%Y-%m-%d")
        by_day[day] = sum(last.values())
    prev = 0
    for day in sorted(by_day):
        out.append({"day": day, "micros": max(0, by_day[day] - prev)})
        prev = by_day[day]
    return out


def job_cost(before: Optional[dict], after: Optional[dict]) -> int:
    if not before or not after or before["key_epoch"] != after["key_epoch"]:
        return 0
    return max(0, int(after["total_micros"]) - int(before["total_micros"]))


# ---------------------------------------------------------------- 预算上限

def effective_budget(conn: sqlite3.Connection, default_micros: int) -> tuple[int, str]:
    """(上限, 来源)。来源是 settings（管理员在后台改过）或 file（cloud.json 或默认值）。
    库里的值写坏了（不是非负整数）就用 cloud.json 的值。"""
    r = conn.execute("SELECT value FROM server_settings WHERE key = ?", (BUDGET_KEY,)).fetchone()
    if r is not None:
        try:
            n = int(r["value"])
        except (TypeError, ValueError):
            n = -1
        if n >= 0:
            return n, "settings"
    return int(default_micros), "file"


def budget_override(conn: sqlite3.Connection) -> Optional[dict]:
    r = conn.execute("SELECT value, updated_by, updated_at FROM server_settings WHERE key = ?",
                     (BUDGET_KEY,)).fetchone()
    return dict(r) if r else None


def set_budget(conn: sqlite3.Connection, micros: int, actor: str, default_micros: int,
               now: Optional[int] = None) -> tuple[int, int]:
    """管理员改上限：写 server_settings，记一条审计 budget.set（from、to，百万分之一美元）。同一个写事务。
    返回 (改前, 改后)。"""
    new = int(micros)
    if new < 0:
        raise ValueError("上限不能是负数")
    t = _now(now)
    with transaction(conn):
        old, _src = effective_budget(conn, default_micros)
        conn.execute("INSERT INTO server_settings (key, value, updated_by, updated_at) VALUES (?, ?, ?, ?)"
                     " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_by = excluded.updated_by,"
                     " updated_at = excluded.updated_at", (BUDGET_KEY, str(new), actor, t))
        audit(conn, actor, "budget.set", BUDGET_KEY, f"from={old} to={new}", at=t)
    return old, new


# ---------------------------------------------------------------- 预算事件

def recent_events(conn: sqlite3.Connection, limit: int = 20) -> list[dict]:
    limit = max(1, min(int(limit), 200))
    return [dict(r) for r in conn.execute("SELECT id, month, kind, at, detail FROM budget_events"
                                          " ORDER BY id DESC LIMIT ?", (limit,))]


def has_warn(conn: sqlite3.Connection, month: str) -> bool:
    return conn.execute("SELECT 1 FROM budget_events WHERE month = ? AND kind = 'warn'", (month,)).fetchone() is not None


def pause_state(conn: sqlite3.Connection, month: str) -> Optional[str]:
    """本月最后一条 pause / resume 事件的种类；本月没有就是 None。"""
    r = conn.execute("SELECT kind FROM budget_events WHERE month = ? AND kind IN ('pause', 'resume')"
                     " ORDER BY id DESC LIMIT 1", (month,)).fetchone()
    return r["kind"] if r else None


def add_event(conn: sqlite3.Connection, month: str, kind: str, at: int, detail: str = "") -> bool:
    """记一条事件。要在调用方的写事务里调。warn 这个月已有就不记（返回 False）。"""
    if kind not in EVENT_KINDS:
        raise ValueError(kind)
    cur = conn.execute("INSERT OR IGNORE INTO budget_events (month, kind, at, detail) VALUES (?, ?, ?, ?)",
                       (month, kind, int(at), detail[:200]))
    return cur.rowcount == 1


# ---------------------------------------------------------------- 给页面看的

def top_subs(conn: sqlite3.Connection, now: Optional[int] = None, limit: int = 10) -> list[dict]:
    """本月花费最多的订阅（按 jobs.cost_micros 汇总，按任务开始时间算月份）。"""
    start, end = month_bounds(_now(now))
    return [dict(r) for r in conn.execute(
        "SELECT sub_id, MAX(sub_name) AS sub_name, SUM(cost_micros) AS micros, COUNT(*) AS jobs FROM jobs"
        " WHERE started_at >= ? AND started_at < ? GROUP BY sub_id HAVING SUM(cost_micros) > 0"
        " ORDER BY micros DESC, sub_id LIMIT ?", (start, end, max(1, min(int(limit), 100))))]


def last_error(conn: sqlite3.Connection) -> Optional[dict]:
    r = conn.execute("SELECT value, at FROM worker_state WHERE key = ?", (STATE_ERROR,)).fetchone()
    return dict(r) if r else None


def status(conn: sqlite3.Connection, default_budget_micros: int, warn_percent: int,
           now: Optional[int] = None, *, expect_updates: bool = True) -> dict:
    """首页告警条和费用页用的汇总。

    level：unknown（本月还没有快照）、ok、warn（到提醒线）、over（到上限）。
    stale_seconds：离最近一次成功查到用量过了多久（从没查到过是 None）。
    red：告警条变红——到了上限，或连续 24 小时没查到用量（从没查到过、但查失败过，也算）。
    expect_updates 为假（没有在用的公共订阅，worker 本来就不查用量）时，「多久没更新」不让告警条变红。"""
    t = _now(now)
    spend = month_spend(conn, t)
    budget, source = effective_budget(conn, default_budget_micros)
    warn_line = budget * int(warn_percent) // 100
    if spend is None:
        level = "unknown"
    elif spend >= budget:
        level = "over"
    elif spend >= warn_line:
        level = "warn"
    else:
        level = "ok"
    latest = latest_snapshot(conn)
    err = last_error(conn)
    last_ok = latest["at"] if latest else None
    stale = (t - last_ok) if last_ok is not None else None
    failing = err is not None and (last_ok is None or err["at"] > last_ok)
    stale_red = expect_updates and ((stale is not None and stale >= STALE_RED_SECONDS) or (stale is None and failing))
    percent = None if spend is None or budget <= 0 else min(999, spend * 100 // budget)
    return {"spend": spend, "budget": budget, "budget_source": source, "warn_percent": int(warn_percent),
            "warn_line": warn_line, "percent": percent, "level": level, "last_ok_at": last_ok,
            "stale_seconds": stale, "stale_hours": None if stale is None else stale // 3600,
            "failing": failing, "last_error": err if failing else None,
            "red": level == "over" or stale_red, "stale_red": stale_red, "month": month_of(t)}
