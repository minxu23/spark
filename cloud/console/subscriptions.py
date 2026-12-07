"""管理后台：公共订阅页（云端第 2 步方案 4.4 节第 3、4 行，4.5 节）。

- GET  /subscriptions                 列表：名字、种类、状态、关注人数、默认关注、自动检查、上次检查、
                                      最近一次任务的结果；还没执行完的请求标「已排队」；最近的管理请求和结果。
- POST /subscriptions/add             新增（链接、种类、名字可空）。
- POST /subscriptions/remove          拿掉（表单里带 sub_id）。
- POST /subscriptions/check           立刻检查一次。
- POST /subscriptions/auto-check      暂停或恢复自动检查（value=on / off）。
- POST /subscriptions/description   改简介（public_catalog.description，cloud/public/catalog.set_description；
                                      只改数据库，审计 catalog.set_description）。v0.3 第 d 批加。
- POST /subscriptions/default         设成或取消默认关注（value=on / off）。只改数据库，立刻生效，
                                      不套给已有用户（方案 8.2 第 2 条）。审计 catalog.set_default（cloud/public/catalog 写）。

新增、拿掉、检查、开关自动检查：这里只做写法检查（cloud/public/admin_requests.normalize：
check_url、normalize_kind、长度），写一条 pending 的 admin_requests，由 worker 执行（4.5 节）。
本进程不联网、不写 subscriptions.json、不导入 cloud/worker/、cloud/processing/。
每提交一条请求记一条审计 admin_request.submit（actor 是管理员的账号 id，detail 只有请求 id、种类、订阅 id；
不写链接，链接里可能带私密参数）。请求和审计在同一个写事务里（admin_requests.submit 的 in_transaction=True）：
审计写不进去，请求也不留。

列表的数据来源：
- public_catalog（cloud/public/catalog，worker 每执行完一条请求、每轮开头都对账）：名字、种类、状态、默认关注。
- 自动检查的开关：只读地解析 subscriptions.json，只取 id 和 auto_check 两项。
  不经 core/subscriptions_store（那边读的时候可能写回），不取 output_dir、folder 这些带主机路径的项。
- 关注人数：follows 里没取消的行数。上次检查、最近结果：jobs 表里这个订阅最近的一条。
"""

from __future__ import annotations

import json

from flask import redirect, request

from cloud.accounts.common import audit
from cloud.console import jobs as console_jobs
from cloud.console.web import admin, audit_note, data_root, db, error_page, form_text, page, to
from cloud.db.connection import transaction
from cloud.public import admin_requests, catalog
from cloud.public.library import subscriptions_path

MAX_SUBS_FILE_BYTES = 8 * 1024 * 1024
REQUEST_LIMIT = 30
ACTION_LABELS = {"sub_add": "新增", "sub_remove": "拿掉", "sub_check": "立刻检查", "sub_auto_check": "自动检查开关"}
MESSAGES = {"queued": "已排队，等 worker 执行（worker 正在处理别的订阅时，要等它做完那一条）",
            "default_on": "已设成默认关注（只对以后注册的人生效）", "default_off": "已取消默认关注",
            "description_set": "已改简介"}


def auto_check_flags(root: str) -> dict[str, bool]:
    """{订阅 id: 自动检查开没开}。只读；文件不在、读不出来、太大：返回空（页面上显示「—」）。"""
    path = subscriptions_path(root)
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_SUBS_FILE_BYTES + 1)
        if len(raw) > MAX_SUBS_FILE_BYTES:
            return {}
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(data, list):
        return {}
    out: dict[str, bool] = {}
    for item in data:
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"] not in out:
            out[item["id"]] = bool(item.get("auto_check", True))
    return out


def _follower_counts(conn) -> dict[str, int]:
    return {r["sub_id"]: r["n"] for r in conn.execute(
        "SELECT sub_id, COUNT(*) AS n FROM follows WHERE unfollowed_at IS NULL GROUP BY sub_id")}


def _queued(requests: list[dict]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for r in requests:
        if r["status"] in ("pending", "running"):
            sid = r["payload"].get("sub_id") if isinstance(r["payload"], dict) else None
            if isinstance(sid, str):
                out.setdefault(sid, []).append(ACTION_LABELS.get(r["action"], r["action"]))
    return out


def _request_view(r: dict) -> dict:
    p = r["payload"] if isinstance(r["payload"], dict) else {}
    target = p.get("sub_id") or p.get("url") or ""
    extra = ""
    if r["action"] == "sub_auto_check":
        extra = "开" if p.get("auto_check") else "关"
    elif r["action"] == "sub_add":
        extra = " ".join(x for x in (p.get("kind") or "", p.get("name") or "") if x)
    return {"id": r["id"], "action": ACTION_LABELS.get(r["action"], r["action"]), "target": str(target),
            "extra": str(extra), "status": r["status"], "requested_at": r["requested_at"],
            "finished_at": r["finished_at"], "result": r["result"]}


def _list_page(code: int = 200, *, error: str = "", form: dict | None = None):
    conn = db()
    reqs = admin_requests.recent(conn, REQUEST_LIMIT)
    flags = auto_check_flags(data_root())
    counts = _follower_counts(conn)
    last = console_jobs.latest_by_sub(conn)
    queued = _queued(reqs)
    subs = []
    for c in catalog.list_all(conn):
        sid = c["sub_id"]
        job = last.get(sid)
        subs.append({"sub_id": sid, "name": c["name"], "kind": c["kind"], "status": c["status"],
                     "description": c.get("description") or "",
                     "is_default": c["is_default"], "followers": counts.get(sid, 0),
                     "auto_check": flags.get(sid), "queued": queued.get(sid, []),
                     "last_at": job["started_at"] if job else None,
                     "last_status": job["status"] if job else "",
                     "last_error": job["error"] if job else ""})
    active = [s for s in subs if s["status"] == "active"]
    removed = [s for s in subs if s["status"] != "active"]
    msg = MESSAGES.get(request.args.get("msg", ""), "")
    return page("subscriptions.html", code, active=active, removed=removed,
                requests=[_request_view(r) for r in reqs], error=error, message=msg,
                form=form or {"url": "", "kind": "podcast", "name": ""},
                max_url=admin_requests.MAX_URL_CHARS, max_name=admin_requests.MAX_NAME_CHARS,
                max_description=catalog.MAX_DESCRIPTION)


def list_subscriptions():
    return _list_page()


def _submit(action: str, payload: dict, sub_id: str = ""):
    me = admin()
    conn = db()
    admin_requests.normalize(action, payload)          # 写法不对在开事务之前就拒
    with transaction(conn):
        req_id = admin_requests.submit(conn, action, payload, me.account_id, in_transaction=True)
        audit(conn, me.account_id, "admin_request.submit", sub_id,
              f"request={req_id} action={action}" + (f" kind={payload.get('kind')}" if action == "sub_add" else "")
              + audit_note())
    return redirect(to("/subscriptions?msg=queued"), code=303)


def add_subscription():
    form = {"url": form_text("url", admin_requests.MAX_URL_CHARS),
            "kind": form_text("kind", 20),
            "name": form_text("name", admin_requests.MAX_NAME_CHARS)}
    try:
        return _submit("sub_add", {"url": form["url"], "kind": form["kind"], "name": form["name"]})
    except admin_requests.RequestError as e:
        return _list_page(400, error=f"没有提交：{e}", form=form)


def _active_sub():
    """表单里的 sub_id 指向目录里 active 的订阅：返回 (sub_id, None)；否则 (None, 出错页)。"""
    sid = form_text("sub_id", admin_requests.MAX_SUB_ID_CHARS)
    if not sid:
        return None, error_page(400, "缺订阅 id")
    row = catalog.get(db(), sid)
    if row is None or row["status"] != "active":
        return None, _list_page(404, error="目录里没有这个订阅，或已经拿掉")
    return sid, None


def _switch():
    v = form_text("value", 5)
    if v == "on":
        return True
    if v == "off":
        return False
    return None


def remove_subscription():
    sid, bad = _active_sub()
    if bad is not None:
        return bad
    return _submit("sub_remove", {"sub_id": sid}, sid)


def check_subscription():
    sid, bad = _active_sub()
    if bad is not None:
        return bad
    return _submit("sub_check", {"sub_id": sid}, sid)


def auto_check_subscription():
    sid, bad = _active_sub()
    if bad is not None:
        return bad
    value = _switch()
    if value is None:
        return error_page(400, "开关只能是 on 或 off")
    return _submit("sub_auto_check", {"sub_id": sid, "auto_check": value}, sid)


def default_subscription():
    value = _switch()
    if value is None:
        return error_page(400, "开关只能是 on 或 off")
    sid = form_text("sub_id", admin_requests.MAX_SUB_ID_CHARS)
    if not sid:
        return error_page(400, "缺订阅 id")
    if not catalog.set_default(db(), sid, value, actor=admin().account_id, note=audit_note()):
        return _list_page(404, error="目录里没有这个订阅，或已经拿掉（拿掉的不能设成默认）")
    return redirect(to("/subscriptions?msg=" + ("default_on" if value else "default_off")), code=303)


def description_subscription():
    sid = form_text("sub_id", admin_requests.MAX_SUB_ID_CHARS)
    if not sid:
        return error_page(400, "缺订阅 id")
    v = request.form.get("description", "")
    if not isinstance(v, str) or len(v) > catalog.MAX_DESCRIPTION * 4:
        return _list_page(400, error=f"没有改：简介最多 {catalog.MAX_DESCRIPTION} 个字")
    try:
        ok = catalog.set_description(db(), sid, v, actor=admin().account_id, note=audit_note())
    except ValueError as e:
        return _list_page(400, error=f"没有改：{e}")
    if not ok:
        return _list_page(404, error="目录里没有这个订阅")
    return redirect(to("/subscriptions?msg=description_set"), code=303)


ROUTES = [
    ("/subscriptions", "subscriptions_list", list_subscriptions, ["GET"]),
    ("/subscriptions/add", "subscriptions_add", add_subscription, ["POST"]),
    ("/subscriptions/remove", "subscriptions_remove", remove_subscription, ["POST"]),
    ("/subscriptions/check", "subscriptions_check", check_subscription, ["POST"]),
    ("/subscriptions/auto-check", "subscriptions_auto_check", auto_check_subscription, ["POST"]),
    ("/subscriptions/default", "subscriptions_default", default_subscription, ["POST"]),
    ("/subscriptions/description", "subscriptions_description", description_subscription, ["POST"]),
]
