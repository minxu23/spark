"""管理后台：费用页（云端第 2 步方案 6.5 节，第 8 批）。

- GET  /spend           本月花费和上限、进度条（<meter>，不用内联样式：CSP 是 style-src 'self'）、
                        每天的花费（按快照算）、本月花费最多的订阅（jobs.cost_micros 汇总）、最近的预算事件、
                        最近一次成功查到用量的时间和已经多久没更新、最近一次查失败的原因。
- POST /spend/budget    改每月上限（表单项 budget_usd，美元，0 到 1000000，小数最多 6 位）。
                        写 server_settings，同一个写事务里记审计 budget.set（actor 是管理员的账号 id，detail 只有改前改后的数）。
                        worker 下一次要处理时就按新上限判断（不用重启）。

数字都来自 cloud/public/spend_store（worker 也用它），本进程不联网、不导入 cloud/worker/、不碰钥匙。
页面上只有金额、时间、订阅名、事件说明；外来文字经模板自动转义，查失败的原因再经 scrub。
转写费用不计入（Spark Cloud 暂不处理需要转写的节目，方案 6.1 节），页面写明。
"""

from __future__ import annotations

from flask import redirect, request

from cloud import config
from cloud.console.web import admin, data_root, db, form_text, page, to
from cloud.public import spend_store

MESSAGES = {"budget_set": "已改上限。worker 下一次要处理新内容时按新上限判断"}
EVENT_LABELS = {"warn": "到提醒线", "pause": "到上限，暂停处理", "resume": "低于上限，恢复处理"}


def budget_defaults() -> tuple[config.BudgetConfig, str]:
    """(cloud.json 的预算项, 读不出来时的提示)。读不出来时用默认值，页面上写明。"""
    try:
        return config.load_budget(data_root()), ""
    except config.ConfigError:
        return config.BudgetConfig(), "cloud.json 读不出来，上限按默认值显示；worker 用这份配置启动不了"


def summary(conn) -> dict:
    """首页告警条和费用页共用。没有在用的公共订阅时 worker 不查用量，「多久没更新」不让告警条变红。"""
    cfg, warning = budget_defaults()
    active = conn.execute("SELECT COUNT(*) FROM public_catalog WHERE status = 'active'").fetchone()[0]
    st = spend_store.status(conn, cfg.budget_micros, cfg.warn_percent, expect_updates=active > 0)
    st["config_warning"] = warning
    st["file_budget"] = cfg.budget_micros
    return st


def _page(code: int = 200, *, error: str = "", form_value: str = ""):
    conn = db()
    st = summary(conn)
    events = [dict(e, label=EVENT_LABELS.get(e["kind"], e["kind"])) for e in spend_store.recent_events(conn)]
    return page("spend.html", code, st=st, usd=spend_store.micros_to_usd, days=spend_store.daily_spend(conn),
                top=spend_store.top_subs(conn), events=events, override=spend_store.budget_override(conn),
                message=MESSAGES.get(request.args.get("msg", ""), ""), error=error,
                form_value=form_value or spend_store.micros_to_usd(st["budget"]),
                max_budget=config.MAX_BUDGET_USD)


def show_spend():
    return _page()


def set_budget():
    raw = form_text("budget_usd", 40)
    if not raw:
        return _page(400, error="没有改：要填上限（美元）", form_value=raw)
    try:
        micros = config.usd_to_micros(raw, "上限", config.MAX_BUDGET_USD)
    except config.ConfigError as e:
        return _page(400, error=f"没有改：{e}", form_value=raw)
    cfg, _warning = budget_defaults()
    spend_store.set_budget(db(), micros, admin().account_id, cfg.budget_micros)
    return redirect(to("/spend?msg=budget_set"), code=303)


ROUTES = [
    ("/spend", "spend_page", show_spend, ["GET"]),
    ("/spend/budget", "spend_budget", set_budget, ["POST"]),
]
