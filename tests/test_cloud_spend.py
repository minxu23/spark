"""云端第 2 步第 8 批：费用统计和预算上限（docs/云端第2步方案.md 第 6 节、7.2 节第 8 批）。

数据根目录都在 tmp_path。不联网：查用量的请求一律换成替身（spend._open 或 Settings.usage），
处理代码换成假的 seam（只数调了几次），不碰 ~/.spark、不连 Ollama。
测试里的钥匙是假的暗号，断言失败时只报「在不在」。
"""

from __future__ import annotations

import datetime as _dt
import io
import json
import os
import shutil
import pathlib
import sqlite3
import urllib.error
import urllib.request

import pytest

from cloud import config, db
from cloud.accounts import passwords, service
from cloud.console import app as console_app
from cloud.db import migrate
from cloud.processing import policy
from cloud.public import admin_requests, library, spend_store
from cloud.public import subscriptions as public_subs
from cloud.worker import jobs, scheduler, spend
from cloud.worker import main as worker_main
from tests.test_cloud_api_catalog import world  # noqa: F401  接口那边的夹具（公共库、两个账号）
from tests.test_cloud_console_auth import Browser, csrf_of, login
from tests.test_cloud_processing import ENV, MODEL_KEY, make_policy

ROOT = pathlib.Path(__file__).resolve().parent.parent
M = 1_000_000                                  # 1 美元 = 1_000_000 百万分之一美元
SECRET = "sk-or-v1-spendtestsecret0123456789abcdef"   # 假钥匙（暗号），只在测试里用
ADMIN = "admin@example.com"
PW = "correct horse battery"
FAST = passwords.Params(n=2 ** 10, r=8, p=1)


def ts(y, mo, d, h=12, mi=0) -> int:
    return int(_dt.datetime(y, mo, d, h, mi, tzinfo=_dt.timezone.utc).timestamp())


DEC = ts(2026, 12, 15)


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", FAST)


@pytest.fixture
def root(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    conn = db.open_db(str(data))
    service.create_account(conn, ADMIN, PW, role="admin")
    conn.close()
    return data


@pytest.fixture
def conn(root):
    c = db.open_db(str(root))
    yield c
    c.close()


@pytest.fixture
def clock(monkeypatch):
    """spend_store._now 的替身：worker 记快照、闸门、页面都按它算时间。"""
    state = {"now": DEC}
    monkeypatch.setattr(spend_store, "_now", lambda now=None: state["now"] if now is None else int(now))
    return state


def snap(conn, total_usd, month_usd, at):
    return spend_store.record_snapshot(conn, int(total_usd * M), int(month_usd * M), now=at)


# ---------------------------------------------------------------- 迁移 0004

def _tables(c):
    return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_迁移_建到0004_表和列都在(conn):
    assert migrate.current_version(conn) == migrate.latest_version() >= 4
    assert {"spend_snapshots", "server_settings", "budget_events"} <= _tables(conn)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
    assert {"cost_micros", "asr_cost_micros"} <= cols
    for t in ("spend_snapshots", "server_settings", "budget_events"):
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (t,)).fetchone()[0]
        assert "STRICT" in sql


def test_迁移_从0003带任务记录升上来_原有列不变_新列是0(tmp_path):
    data = tmp_path / "d"
    data.mkdir()
    folder = tmp_path / "m0003"
    folder.mkdir()
    for n, path in migrate.available():
        if n <= 3:
            shutil.copy(path, folder / os.path.basename(path))
    c = db.connect(db.db_path(str(data)))
    try:
        assert migrate.migrate(c, str(folder)) == 3
        c.execute("INSERT INTO jobs (id, sub_id, kind, trigger, status, started_at, found) VALUES"
                  " ('j1', 's1', 'track', 'schedule', 'ok', 100, 2)")
        before = [tuple(r) for r in c.execute("SELECT * FROM jobs")]
    finally:
        c.close()
    c = db.open_db(str(data))
    try:
        assert migrate.current_version(c) == migrate.latest_version()
        after = [tuple(r) for r in c.execute("SELECT * FROM jobs")]
        assert [r[:-2] for r in after] == before and [r[-2:] for r in after] == [(0, 0)]
    finally:
        c.close()


def test_迁移_约束_提醒一个月只能一条_金额不能是负数(conn):
    conn.execute("INSERT INTO budget_events (month, kind, at) VALUES ('2026-12', 'warn', 1)")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO budget_events (month, kind, at) VALUES ('2026-12', 'warn', 2)")
    conn.execute("INSERT INTO budget_events (month, kind, at) VALUES ('2027-01', 'warn', 2)")
    conn.execute("INSERT INTO budget_events (month, kind, at) VALUES ('2026-12', 'pause', 1)")
    conn.execute("INSERT INTO budget_events (month, kind, at) VALUES ('2026-12', 'resume', 1)")  # 同一秒先停后恢复
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO budget_events (month, kind, at) VALUES ('2026-12', 'email', 1)")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO spend_snapshots (at, source, total_micros, month_micros) VALUES (1, 'openrouter', -1, 0)")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO spend_snapshots (at, source, total_micros, month_micros) VALUES (1, 'other', 1, 0)")


# ---------------------------------------------------------------- 本月花费的定义

def test_本月花费_同一把钥匙_取本月最后一条的usage_monthly(conn):
    snap(conn, 100, 10, ts(2026, 12, 2))
    snap(conn, 103, 13, ts(2026, 12, 5))
    snap(conn, 110, 20, ts(2026, 12, 9))
    assert spend_store.month_spend(conn, DEC) == 20 * M


def test_本月花费_跨月_上个月的快照一条都不算(conn):
    snap(conn, 400, 400, ts(2026, 11, 30, 23, 50))
    snap(conn, 403, 3, ts(2026, 12, 1, 0, 10))
    assert spend_store.month_spend(conn, ts(2026, 12, 1, 1)) == 3 * M
    assert spend_store.month_spend(conn, ts(2026, 11, 30, 23, 59)) == 400 * M
    # 年底跨年
    snap(conn, 450, 50, ts(2026, 12, 31, 23, 59))
    snap(conn, 451, 1, ts(2027, 1, 1, 0, 0))
    assert spend_store.month_spend(conn, ts(2027, 1, 1, 0, 1)) == 1 * M


def test_本月花费_月初还没有快照_是未知_不是0(conn):
    assert spend_store.month_spend(conn, DEC) is None                    # 一条都没有
    snap(conn, 400, 400, ts(2026, 11, 28))
    assert spend_store.month_spend(conn, ts(2026, 12, 1, 0, 5)) is None  # 只有上个月的


def test_本月花费_累计值倒退_换了钥匙_旧钥匙本月最后一次加新钥匙的(conn):
    snap(conn, 900, 30, ts(2026, 12, 3))
    snap(conn, 905, 35, ts(2026, 12, 6))      # 旧钥匙本月最后一次：35
    s = snap(conn, 2, 2, ts(2026, 12, 7))      # 新钥匙：累计 2 < 905，开新的一段
    assert s["key_epoch"] == 1
    snap(conn, 7, 7, ts(2026, 12, 10))
    assert spend_store.month_spend(conn, DEC) == (35 + 7) * M
    # 再换一次
    snap(conn, 1, 1, ts(2026, 12, 12))
    assert spend_store.month_spend(conn, DEC) == (35 + 7 + 1) * M


def test_本月花费_上个月换的钥匙_本月只算新钥匙(conn):
    snap(conn, 900, 30, ts(2026, 11, 20))
    snap(conn, 5, 5, ts(2026, 11, 25))        # 上个月换的
    snap(conn, 9, 2, ts(2026, 12, 2))
    assert spend_store.month_spend(conn, DEC) == 2 * M


def test_本月花费_月初清零有延迟_累计值没倒退就不算换钥匙(conn):
    # 月初第一条还带着上个月的本月值（延迟），下一条才清零：累计值一直往上，不分段，取最后一条
    snap(conn, 500, 400, ts(2026, 12, 1, 0, 1))
    snap(conn, 501, 1, ts(2026, 12, 1, 1, 0))
    assert spend_store.month_spend(conn, DEC) == 1 * M


def test_任务花费_同一段才算_倒退记0():
    a = {"total_micros": 100, "key_epoch": 0}
    assert spend_store.job_cost(a, {"total_micros": 130, "key_epoch": 0}) == 30
    assert spend_store.job_cost(a, {"total_micros": 5, "key_epoch": 1}) == 0
    assert spend_store.job_cost(a, None) == 0 and spend_store.job_cost(None, a) == 0


def test_每天的花费_按快照算(conn):
    snap(conn, 100, 1, ts(2026, 12, 1, 8))
    snap(conn, 102, 3, ts(2026, 12, 1, 20))
    snap(conn, 107, 8, ts(2026, 12, 3))
    assert spend_store.daily_spend(conn, DEC) == [{"day": "2026-12-01", "micros": 3 * M},
                                                  {"day": "2026-12-03", "micros": 5 * M}]


# ---------------------------------------------------------------- 查用量的请求

class FakeOpen:
    """spend._open 的替身。"""

    def __init__(self, body=None, error=None):
        self.body = body if body is not None else {"data": {"usage": 12.5, "usage_monthly": 3.25, "limit": None}}
        self.error = error
        self.calls: list[urllib.request.Request] = []

    def __call__(self, req, timeout):
        self.calls.append(req)
        if self.error is not None:
            raise self.error
        raw = self.body if isinstance(self.body, bytes) else json.dumps(self.body).encode()
        return io.BytesIO(raw)


def test_查用量_地址_请求头_换算(monkeypatch):
    fake = FakeOpen()
    monkeypatch.setattr(spend, "_open", fake)
    u = spend.fetch(SECRET)
    assert u == spend.Usage(total_micros=12_500_000, month_micros=3_250_000)
    req = fake.calls[0]
    assert req.full_url == "https://openrouter.ai/api/v1/key" == policy.USAGE_URL
    assert req.get_method() == "GET" and req.data is None
    assert req.get_header("User-agent") == "Spark/1.0"
    assert req.get_header("Authorization") == f"Bearer {SECRET}"


def test_查用量_小数按十进制换算_不经过浮点相乘(monkeypatch):
    monkeypatch.setattr(spend, "_open", FakeOpen({"data": {"usage": 0.1 + 0.2, "usage_monthly": 1.000001}}))
    u = spend.fetch(SECRET)
    assert u.month_micros == 1_000_001 and u.total_micros == 300_000


@pytest.mark.parametrize("url", [
    "https://openrouter.ai/api/v1/credits", "http://openrouter.ai/api/v1/key", "https://openrouter.ai/api/v1/key/",
    "https://openrouter.ai/api/v1/key?x=1", "https://OpenRouter.ai/api/v1/key", "https://openrouter.ai:443/api/v1/key",
    "https://evil.example.com/api/v1/key", "https://openrouter.ai.evil.com/api/v1/key", " https://openrouter.ai/api/v1/key",
])
def test_查用量_只放行官方地址_别的地址一个请求都不发(monkeypatch, url):
    fake = FakeOpen()
    monkeypatch.setattr(spend, "_open", fake)
    with pytest.raises(policy.PolicyError):
        spend.fetch(SECRET, url=url)
    with pytest.raises(policy.PolicyError):
        policy.check_usage_url(url)
    assert fake.calls == []
    assert policy.check_usage_url(policy.USAGE_URL) == policy.USAGE_URL
    with pytest.raises(policy.PolicyError):
        policy.check_usage_user_agent("Spark/1.0 (admin@example.com)")


@pytest.mark.parametrize("body, word", [
    (b"<html>oops</html>", "JSON"), ({"usage": 1}, "data"), ({"data": {"usage": True, "usage_monthly": 1}}, "usage"),
    ({"data": {"usage": -1, "usage_monthly": 1}}, "usage"), ({"data": {"usage": 1, "usage_monthly": "3"}}, "usage_monthly"),
    ({"data": {"usage": 1}}, "usage_monthly"), ({"data": {"usage": 1e300, "usage_monthly": 1}}, "usage"),
])
def test_查用量_返回不对_报错里没有返回体(monkeypatch, body, word):
    monkeypatch.setattr(spend, "_open", FakeOpen(body))
    with pytest.raises(spend.UsageError) as e:
        spend.fetch(SECRET)
    assert word in str(e.value) and "oops" not in str(e.value)


def test_查用量_HTTP错误和连不上_报错里没有钥匙和原文(monkeypatch):
    body = io.BytesIO(f'{{"error": "bad key {SECRET}"}}'.encode())
    monkeypatch.setattr(spend, "_open", FakeOpen(error=urllib.error.HTTPError(policy.USAGE_URL, 401, f"no {SECRET}", {}, body)))
    with pytest.raises(spend.UsageError) as e:
        spend.fetch(SECRET)
    assert "401" in str(e.value) and SECRET not in str(e.value) and e.value.__cause__ is None
    monkeypatch.setattr(spend, "_open", FakeOpen(error=urllib.error.URLError(f"reset {SECRET}")))
    with pytest.raises(spend.UsageError) as e:
        spend.fetch(SECRET)
    assert "URLError" in str(e.value) and SECRET not in str(e.value)
    monkeypatch.setattr(spend, "_open", FakeOpen(error=TimeoutError()))
    with pytest.raises(spend.UsageError):
        spend.fetch(SECRET)


def test_查用量_不跟随跳转():
    handler = spend._NoRedirect()
    req = urllib.request.Request(policy.USAGE_URL, headers={"Authorization": f"Bearer {SECRET}"})
    assert handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/") is None
    handlers = [h for h in spend._OPENER.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)]
    assert handlers and all(isinstance(h, spend._NoRedirect) for h in handlers)


def test_查用量的入口_repr不带钥匙_不能pickle():
    import pickle
    src = spend.UsageSource(SECRET)
    assert SECRET not in repr(src) and SECRET not in str(src)
    with pytest.raises(TypeError):
        pickle.dumps(src)


# ---------------------------------------------------------------- worker：闸门、快照、任务花费

class FakeSeam:
    """处理代码的替身：check 报 new 条新内容；process 数调用次数，每次花 cost_usd 美元（由用量替身体现）。"""

    def __init__(self, usage, new=3, cost_usd=1.0):
        self.usage = usage
        self.new = new
        self.cost_usd = cost_usd
        self.processed: list[str] = []
        self.raise_in_process = None

    def check(self, lib, sub):
        return {"new_count": self.new}

    def process(self, lib, sub, pol, *, max_items, stop_flag, progress):
        self.processed.append(sub["id"])
        self.usage.spend(self.cost_usd)
        if self.raise_in_process is not None:
            raise self.raise_in_process
        n = min(self.new, max_items)
        return {"found": self.new, "selected": n, "processed": n, "failed": 0, "waiting": 0, "pending_fetch": 0,
                "errors": [], "stopped": False}

    @staticmethod
    def _scrub(text, secrets):
        out = str(text or "")
        for s in secrets:
            out = out.replace(s, "***")
        return out


class FakeUsage:
    """Settings.usage 的替身：累计值、本月值（美元）。fail 置上时抛错。"""

    def __init__(self, total=0.0, month=0.0):
        self.total = total
        self.month = month
        self.calls = 0
        self.fail: Exception | None = None

    def spend(self, usd):
        self.total += usd
        self.month += usd

    def __call__(self):
        self.calls += 1
        if self.fail is not None:
            raise self.fail
        return spend.Usage(total_micros=round(self.total * M), month_micros=round(self.month * M))


@pytest.fixture
def wk(root, monkeypatch, clock):
    usage = FakeUsage(total=100, month=10)
    seam = FakeSeam(usage)
    monkeypatch.setattr(scheduler, "_seam", lambda: seam)
    lib = library.locate(str(root))
    library.ensure(lib)
    subs = [public_subs.add(lib, url=f"https://news.example.com/{i}.xml", name=f"订阅{i}", kind="track",
                            source_type="rss") for i in range(2)]
    logs: list[str] = []
    (root / "cloud.json").write_text(json.dumps({"budget_usd": 100, "budget_warn_percent": 80}), encoding="utf-8")
    budget = config.BudgetConfig(budget_micros=100 * M, warn_percent=80)
    st = scheduler.Settings(data_root=str(root), policy=make_policy(), max_items=5, check_interval=60,
                            budget=budget, usage=usage)
    w = scheduler.Worker(st, log=logs.append)
    return {"root": root, "usage": usage, "seam": seam, "subs": subs, "logs": logs, "worker": w, "clock": clock}


def _q(root, sql, args=()):
    c = db.open_db(str(root))
    try:
        return [dict(r) for r in c.execute(sql, args)]
    finally:
        c.close()


def _events(root):
    return [(e["month"], e["kind"]) for e in _q(root, "SELECT month, kind FROM budget_events ORDER BY id")]


def test_没到上限_照常处理_每轮开头和每个任务后各记一条快照_任务花费是前后之差(wk):
    w, usage, seam = wk["worker"], wk["usage"], wk["seam"]
    rows = w.run_once()
    assert seam.processed == [s["id"] for s in wk["subs"]]
    assert usage.calls == 3                                   # 开头 1 次 + 两个任务后各 1 次
    assert [r["cost_micros"] for r in jobs.recent(db.open_db(str(wk["root"])))] == [M, M]
    assert [r["status"] for r in rows] == ["ok", "ok"]
    snaps = _q(wk["root"], "SELECT total_micros, month_micros FROM spend_snapshots ORDER BY id")
    assert snaps == [{"total_micros": 100 * M, "month_micros": 10 * M}, {"total_micros": 101 * M, "month_micros": 11 * M},
                     {"total_micros": 102 * M, "month_micros": 12 * M}]
    assert _events(wk["root"]) == []


def test_没有订阅的轮次_一次都不查用量(root, monkeypatch, clock):
    usage = FakeUsage()
    st = scheduler.Settings(data_root=str(root), policy=make_policy(), max_items=5, check_interval=60, usage=usage)
    assert scheduler.Worker(st).run_once() == []
    assert usage.calls == 0


def test_没有新内容_不调处理也不过闸门(wk):
    wk["seam"].new = 0
    wk["usage"].month = 500                                 # 早已超了上限
    wk["worker"].run_once()
    assert wk["seam"].processed == [] and wk["usage"].calls == 1
    assert _events(wk["root"]) == []


def test_到80百分比_只记一次提醒_写审计_不发邮件(wk):
    w, usage = wk["worker"], wk["usage"]
    usage.month = 79.5                                         # 第一个任务后到 80.5
    w.run_once()
    w.run_once()
    assert _events(wk["root"]) == [("2026-12", "warn")]
    audits = _q(wk["root"], "SELECT actor, action, target FROM audit_log WHERE action LIKE 'budget.%'")
    assert audits == [{"actor": "worker", "action": "budget.warn", "target": "2026-12"}]
    assert len(wk["seam"].processed) == 4                   # 提醒不停处理
    assert sum("预算提醒" in m for m in wk["logs"]) == 1


def test_到100百分比_不调process_任务记录按6_4节写_只记一次暂停(wk):
    w, usage, seam = wk["worker"], wk["usage"], wk["seam"]
    usage.month = 99.5
    rows = w.run_once()
    assert seam.processed == [wk["subs"][0]["id"]]          # 第一个任务后到 100.5，第二个就停
    paused = rows[1]
    assert paused["status"] == "stopped" and paused["found"] == 3 and paused["selected"] == 0
    assert paused["processed"] == 0 and paused["error"] == "本月预算已到上限，暂停处理"
    assert paused["cost_micros"] == 0
    rows = w.run_once()
    assert len(seam.processed) == 1
    assert all(r["error"] == spend_store.PAUSE_MESSAGE and r["selected"] == 0 for r in rows)
    assert _events(wk["root"]) == [("2026-12", "warn"), ("2026-12", "pause")]
    actions = [a["action"] for a in _q(wk["root"], "SELECT action FROM audit_log WHERE actor = 'worker'")]
    assert actions == ["budget.warn", "budget.pause"]


def test_管理员的立刻检查_走run_sub_也被闸门挡住(wk):
    w, usage, seam = wk["worker"], wk["usage"], wk["seam"]
    usage.month = 150
    c = db.open_db(str(wk["root"]))
    try:
        w.meter.begin_round()
        row = w.run_sub(c, wk["subs"][0], "admin")
    finally:
        c.close()
    assert seam.processed == [] and row["trigger"] == "admin" and row["error"] == spend_store.PAUSE_MESSAGE


def test_花费正好等于上限_算到上限_闸门挡住(wk):
    w, usage, seam = wk["worker"], wk["usage"], wk["seam"]
    usage.month = 100                                       # 上限是 100 美元，正好等于
    c = db.open_db(str(wk["root"]))
    try:
        w.meter.begin_round()
        row = w.run_sub(c, wk["subs"][0], "admin")
        st = spend_store.status(c, 100 * M, 80)
    finally:
        c.close()
    assert seam.processed == [] and row["error"] == spend_store.PAUSE_MESSAGE
    assert st["level"] == "over" and st["red"]


def test_花费正好等于提醒线_算到提醒线(root, conn, clock):
    snap(conn, 80, 80, DEC)
    clock["now"] = DEC
    assert spend_store.status(conn, 100 * M, 80)["level"] == "warn"
    snap(conn, 80, 79.999999, DEC + 60)
    assert spend_store.status(conn, 100 * M, 80)["level"] == "ok"


def test_调高上限以后_下一轮恢复_记一条恢复事件(wk):
    w, usage, seam, root = wk["worker"], wk["usage"], wk["seam"], wk["root"]
    usage.month = 120
    w.run_once()
    assert seam.processed == []
    c = db.open_db(str(root))
    try:
        spend_store.set_budget(c, 200 * M, "someone", 100 * M)
    finally:
        c.close()
    w.run_once()
    assert len(seam.processed) == 2
    assert _events(root) == [("2026-12", "warn"), ("2026-12", "pause"), ("2026-12", "resume")]
    w.run_once()                                                # 不重复记恢复
    assert _events(root)[-1] == ("2026-12", "resume") and len(_events(root)) == 3


def test_下个月自动恢复(wk):
    w, usage, seam, clock = wk["worker"], wk["usage"], wk["seam"], wk["clock"]
    usage.month = 120
    w.run_once()
    assert seam.processed == []
    clock["now"] = ts(2027, 1, 1, 0, 30)
    usage.month = 0                                             # OpenRouter 的本月值按 UTC 月清零
    w.run_once()
    assert len(seam.processed) == 2
    assert _events(wk["root"]) == [("2026-12", "warn"), ("2026-12", "pause")]


def test_查用量失败_处理照常_记下失败_后台显示多久没更新(wk):
    w, usage, seam, root, clock = wk["worker"], wk["usage"], wk["seam"], wk["root"], wk["clock"]
    usage.fail = spend.UsageError("OpenRouter 回了 HTTP 500")
    w.run_once()
    assert len(seam.processed) == 2
    assert usage.calls == 1                                    # 一轮里失败一次就不再查
    c = db.open_db(str(root))
    try:
        assert admin_requests.worker_state(c)[spend_store.STATE_ERROR]["value"] == "OpenRouter 回了 HTTP 500"
        assert [r["cost_micros"] for r in jobs.recent(c)] == [0, 0]
        st = spend_store.status(c, 100 * M, 80)
        assert st["level"] == "unknown" and st["failing"] and st["stale_red"]   # 从没查到过、又查失败了
    finally:
        c.close()
    assert sum("查用量失败" in m for m in wk["logs"]) == 1


def test_查用量失败_本月已查到超过上限的_仍然停(wk):
    w, usage, seam = wk["worker"], wk["usage"], wk["seam"]
    usage.month = 150
    w.run_once()
    usage.fail = spend.UsageError("连不上 OpenRouter（URLError）")
    w.run_once()
    assert seam.processed == []


def test_用量过了24小时没更新_告警变红(root, conn, clock):
    snap(conn, 1, 1, DEC)
    clock["now"] = DEC + 3 * 3600
    st = spend_store.status(conn, 100 * M, 80)
    assert st["stale_hours"] == 3 and not st["stale_red"] and st["level"] == "ok"
    clock["now"] = DEC + 25 * 3600
    st = spend_store.status(conn, 100 * M, 80)
    assert st["stale_hours"] == 25 and st["stale_red"] and st["red"]


def test_处理出错_也查一次用量_花费照记(wk):
    wk["seam"].raise_in_process = RuntimeError("boom")
    rows = wk["worker"].run_once()
    assert [r["status"] for r in rows] == ["failed", "failed"]
    assert [r["cost_micros"] for r in rows] == [M, M]


# ---------------------------------------------------------------- 钥匙不外泄（暗号办法）

def test_日志_任务记录_库_后台页面里都搜不到钥匙(root, monkeypatch, clock, capsys):
    usage = spend.UsageSource(SECRET)
    seam = FakeSeam(FakeUsage())
    monkeypatch.setattr(scheduler, "_seam", lambda: seam)
    lib = library.locate(str(root))
    library.ensure(lib)
    public_subs.add(lib, url="https://news.example.com/a.xml", name="甲", kind="track", source_type="rss")
    logs: list[str] = []
    st = scheduler.Settings(data_root=str(root), policy=make_policy(), max_items=5, check_interval=60, usage=usage)
    w = scheduler.Worker(st, log=logs.append)
    body = io.BytesIO(f"bad key {SECRET}".encode())
    errors = [urllib.error.HTTPError(policy.USAGE_URL, 401, f"Unauthorized {SECRET}", {}, body),
              RuntimeError(f"weird {SECRET}"), ValueError(f"v {SECRET}")]
    for err in errors:
        monkeypatch.setattr(spend, "_open", FakeOpen(error=err))
        w.run_once()
    monkeypatch.setattr(spend, "_open", FakeOpen({"data": {"usage": 700, "usage_monthly": 600}}))
    w.run_once()                                                 # 到上限：事件、审计、暂停的任务记录
    assert SECRET not in repr(st) and SECRET not in repr(w.meter.source)
    dump = "\n".join(logs) + capsys.readouterr().err
    c = db.open_db(str(root))
    try:
        for t in ("jobs", "worker_state", "budget_events", "audit_log", "server_settings", "spend_snapshots"):
            dump += json.dumps([tuple(r) for r in c.execute(f"SELECT * FROM {t}")], ensure_ascii=False)
    finally:
        c.close()
    app = console_app.create_app(str(root))
    b = Browser(app)
    login(b)
    for path in ("/", "/spend", "/jobs"):
        r = b.get(path)
        assert r.status_code == 200
        dump += r.get_data(as_text=True)
    assert "本月预算已到上限" in dump and "HTTP 401" in dump
    assert SECRET not in dump and MODEL_KEY not in dump
    assert SECRET[-12:] not in dump


# ---------------------------------------------------------------- 配置

def test_预算配置_默认值_cloud_json_写错的拒(tmp_path):
    cfg = config.load_budget(str(tmp_path))
    assert (cfg.budget_micros, cfg.warn_percent, cfg.asr_micros_per_minute) == (500 * M, 80, 0)
    (tmp_path / "cloud.json").write_text(json.dumps({"budget_usd": 750.5, "budget_warn_percent": 90,
                                                     "asr_usd_per_minute": "0.006"}), encoding="utf-8")
    cfg = config.load_budget(str(tmp_path))
    assert (cfg.budget_micros, cfg.warn_percent, cfg.asr_micros_per_minute) == (750_500_000, 90, 6000)
    assert cfg.sources == {"budget_usd": "file", "budget_warn_percent": "file", "asr_usd_per_minute": "file"}
    for bad in ({"budget_usd": -1}, {"budget_usd": True}, {"budget_usd": "abc"}, {"budget_usd": "NaN"},
                {"budget_usd": 1e9}, {"budget_usd": "1.0000001"}, {"budget_warn_percent": 0},
                {"budget_warn_percent": 101}, {"budget_warn_percent": "80.5"}):
        (tmp_path / "cloud.json").write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(config.ConfigError):
            config.load_budget(str(tmp_path))


def test_worker的配置_带上预算和查用量的入口(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    (root / "cloud.json").write_text(json.dumps({"model": "m", "budget_usd": 42}), encoding="utf-8")
    cfg = config.load(type("A", (), {"data_root": str(root)})(), {})
    keys = worker_main.env_keys.WorkerKeys(openrouter=ENV[policy.ENV_OPENROUTER_KEY])
    st = worker_main.settings(cfg, None, {}, keys=keys)
    assert st.budget.budget_micros == 42 * M
    assert isinstance(st.usage, spend.UsageSource) and st.usage.secrets == [MODEL_KEY]
    assert MODEL_KEY not in repr(st)


# ---------------------------------------------------------------- 管理后台的费用页

def _admin(app):
    b = Browser(app)
    login(b)
    return b


def test_费用页_要登录(root):
    app = console_app.create_app(str(root))
    r = Browser(app).get("/spend")
    assert r.status_code == 303 and r.headers["Location"].endswith("/login")


def test_费用页_内容(root, conn, clock):
    snap(conn, 100, 70, ts(2026, 12, 2))
    snap(conn, 115, 85, ts(2026, 12, 14))
    conn.execute("INSERT INTO jobs (id, sub_id, sub_name, kind, trigger, status, started_at, cost_micros)"
                 " VALUES ('j1', 's1', '<b>贵的订阅</b>', 'track', 'schedule', 'ok', ?, 15000000)", (ts(2026, 12, 14),))
    with db.transaction(conn):
        spend_store.add_event(conn, "2026-12", "warn", ts(2026, 12, 14), "本月 85.00 美元")
    admin_requests.beat(conn, spend_store.STATE_ERROR, "OpenRouter 回了 HTTP 500", now=DEC)
    clock["now"] = DEC + 2 * 3600
    page = _admin(console_app.create_app(str(root))).get("/spend").get_data(as_text=True)
    assert "85.00 美元" in page and "500.00 美元" in page and "<meter" in page
    assert "2026-12-02" in page and "2026-12-14" in page
    assert "&lt;b&gt;贵的订阅&lt;/b&gt;" in page and "<b>贵的订阅" not in page
    assert "到提醒线" in page and "HTTP 500" in page
    assert "转写费用未计入" in page
    assert "style=" not in page                                     # CSP 不许内联样式
    index = _admin(console_app.create_app(str(root))).get("/").get_data(as_text=True)
    assert "85.00 / 500.00 美元" in index and "已到提醒线" not in index      # 默认上限 500：85 没到 80%


def test_费用页_本月还没有快照_显示未知(root, clock):
    page = _admin(console_app.create_app(str(root))).get("/spend").get_data(as_text=True)
    assert "未知：本月还没有快照" in page


def test_首页_到上限和24小时没更新_告警条变红(root, conn, clock):
    conn.execute("INSERT INTO public_catalog (sub_id, status, added_at) VALUES ('s1', 'active', 0)")
    snap(conn, 600, 600, DEC)
    clock["now"] = DEC + 30 * 3600
    page = _admin(console_app.create_app(str(root))).get("/").get_data(as_text=True)
    assert "本月预算已到上限" in page and "用量已有 30 小时没更新" in page
    assert page.count('class="alert bad"') == 2


def test_改上限_写库_记审计_worker按新值判断(root, clock):
    app = console_app.create_app(str(root))
    b = _admin(app)
    csrf = csrf_of(b.get("/spend").get_data(as_text=True))
    r = b.post("/spend/budget", data={"csrf": csrf, "budget_usd": "750.25"})
    assert r.status_code == 303 and r.headers["Location"].endswith("/spend?msg=budget_set")
    c = db.open_db(str(root))
    try:
        assert spend_store.effective_budget(c, 500 * M) == (750_250_000, "settings")
        aid = c.execute("SELECT id FROM accounts WHERE email = ?", (ADMIN,)).fetchone()[0]
        rows = [dict(x) for x in c.execute("SELECT actor, action, detail FROM audit_log WHERE action = 'budget.set'")]
        assert rows == [{"actor": aid, "action": "budget.set", "detail": f"from={500 * M} to=750250000"}]
        row = dict(c.execute("SELECT updated_by FROM server_settings").fetchone())
        assert row["updated_by"] == aid
    finally:
        c.close()
    assert "750.25 美元" in b.get("/spend").get_data(as_text=True)


@pytest.mark.parametrize("value", ["", "-1", "abc", "1e9", "1.0000001", "NaN", "Infinity", "1000001"])
def test_改上限_写错的拒_库没变(root, value):
    app = console_app.create_app(str(root))
    b = _admin(app)
    csrf = csrf_of(b.get("/spend").get_data(as_text=True))
    r = b.post("/spend/budget", data={"csrf": csrf, "budget_usd": value})
    assert r.status_code == 400 and "没有改" in r.get_data(as_text=True)
    c = db.open_db(str(root))
    try:
        assert c.execute("SELECT COUNT(*) FROM server_settings").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM audit_log WHERE action = 'budget.set'").fetchone()[0] == 0
    finally:
        c.close()


def test_改上限_不带CSRF_被拒(root):
    b = _admin(console_app.create_app(str(root)))
    assert b.post("/spend/budget", data={"budget_usd": "1"}).status_code == 403
    c = db.open_db(str(root))
    try:
        assert c.execute("SELECT COUNT(*) FROM server_settings").fetchone()[0] == 0
    finally:
        c.close()


# ---------------------------------------------------------------- 接口进程不受影响

def test_接口进程_不导入费用和worker的模块():
    import ast
    for path in (ROOT / "cloud" / "api").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
        names += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
        assert not [n for n in names if "spend" in n or n.startswith("cloud.worker")], path.name


def test_预算到了_接口照常能读(world):
    w = world
    c, ta = w["c"], w["ta"]
    before_catalog = c.json("GET", "/api/v1/catalog", ta)
    before_latest = c.json("GET", "/api/v1/latest", ta)
    conn = db.open_db(str(w["data"]))
    try:
        spend_store.record_snapshot(conn, 900 * M, 900 * M)
        with db.transaction(conn):
            month = spend_store.month_of(spend_store._now())
            spend_store.add_event(conn, month, "pause", spend_store._now(), "到上限")
    finally:
        conn.close()
    assert c.json("GET", "/api/v1/catalog", ta) == before_catalog
    assert c.json("GET", "/api/v1/latest", ta) == before_latest


def test_首页_没有在用的订阅时_多久没更新不变红(root, conn, clock):
    snap(conn, 1, 1, DEC)
    clock["now"] = DEC + 30 * 3600
    page = _admin(console_app.create_app(str(root))).get("/").get_data(as_text=True)
    assert 'class="alert bad"' not in page
    conn.execute("INSERT INTO public_catalog (sub_id, status, added_at) VALUES ('s1', 'active', 0)")
    page = _admin(console_app.create_app(str(root))).get("/").get_data(as_text=True)
    assert "用量已有 30 小时没更新" in page and page.count('class="alert bad"') == 1


# ---------------------------------------------------------------- 审查后补的两条

def test_worker运行中改cloud_json_下一次过闸门就用新值_读不出来用启动时的值(wk):
    w, usage, seam, root = wk["worker"], wk["usage"], wk["seam"], wk["root"]
    usage.month = 60
    w.run_once()
    assert len(seam.processed) == 2                              # 上限 100：62 没到
    (root / "cloud.json").write_text(json.dumps({"budget_usd": 50}), encoding="utf-8")
    w.run_once()
    assert len(seam.processed) == 2                              # 新上限 50：停
    assert _events(root)[-1] == ("2026-12", "pause")
    (root / "cloud.json").write_text("{坏的", encoding="utf-8")
    w.run_once()                                                 # 读不出来：按启动时的 100 判断，恢复
    assert len(seam.processed) == 4
    assert sum("预算项读不出来" in m for m in wk["logs"]) == 1
    assert not [m for m in wk["logs"] if "{坏的" in m or str(root) in m]


@pytest.mark.parametrize("minutes, counted", [(5, False), (20, True)])
def test_月初15分钟以内的快照_不用来记提醒和暂停_本月花费照算(wk, minutes, counted):
    w, usage, seam, root, clock = wk["worker"], wk["usage"], wk["seam"], wk["root"], wk["clock"]
    clock["now"] = ts(2027, 1, 1, 0, minutes)
    usage.total, usage.month = 900, 400                          # 清零有延迟：还是上个月的大数
    w.run_once()
    if counted:
        assert seam.processed == [] and _events(root) == [("2027-01", "warn"), ("2027-01", "pause")]
    else:
        assert len(seam.processed) == 2 and _events(root) == []
    c = db.open_db(str(root))
    try:
        assert spend_store.month_spend(c, clock["now"]) >= 400 * M   # 显示照算
    finally:
        c.close()


def test_子进程的断网环境_urllib的代理指到本机没人听的端口():
    """起真 worker 子进程的几条测试用 offline_child_env：在子进程里核对 spend 的打开器确实走那个代理。
    这里只看配置，不发请求。"""
    import subprocess
    import sys
    from tests.test_cloud_processing import DEAD_PROXY, offline_child_env
    code = ("import json, urllib.request; from cloud.worker import spend; "
            "h = [x for x in spend._OPENER.handlers if isinstance(x, urllib.request.ProxyHandler)]; "
            "print(json.dumps({'proxies': h[0].proxies if h else None, 'env': urllib.request.getproxies()}))")
    env = offline_child_env({**{k: v for k, v in os.environ.items() if not k.startswith("SPARK_")},
                             "NO_PROXY": "*", "no_proxy": "openrouter.ai"})
    r = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-300:]
    got = json.loads(r.stdout.strip().splitlines()[-1])
    assert got["proxies"]["https"] == DEAD_PROXY and got["env"]["https"] == DEAD_PROXY
    assert "no" not in got["env"]
