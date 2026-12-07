"""管理后台和 worker 之间的交接：admin_requests 表和 worker_state 表的存取（云端第 2 步方案 2.3、4.5 节）。SQL 只在这里。

放在 cloud/public/ 而不是 cloud/worker/：管理后台（cloud/console/）要提交请求、看请求和心跳，
按 4.2 节的边界它不导入 cloud/worker/。执行请求的代码在 cloud/worker/requests.py。

请求的一生：pending →（worker 拿处理锁后 claim）running →（执行完）done 或 failed。
- claim 用「WHERE status = 'pending'」做条件更新：一条请求最多被拿走一次，拿走了就不再回到 pending。
  失败的不重试，管理员看了原因再交一条新的。
- fail_stale：worker 拿到处理锁以后调。这时还是 running 的，一定是上一个 worker 执行到一半被杀了
  （同一个数据目录同时只有一个处理者，由处理锁保证），改成 failed 并写明原因。
- payload 是 JSON，只放链接、种类、名字、订阅 id、开关。不放钥匙。提交时就核对写法和大小。

worker_state：键值加时间。worker 写心跳（heartbeat）、上一轮开始和结束的时间（round_started、round_finished）。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Optional

from cloud.accounts.common import now as _now
from cloud.db.connection import transaction
from cloud.public import subscriptions as public_subs

ACTIONS = ("sub_add", "sub_remove", "sub_check", "sub_auto_check")
STATUSES = ("pending", "running", "done", "failed")
MAX_PAYLOAD_BYTES = 4096
MAX_URL_CHARS = 2048
MAX_NAME_CHARS = 200
MAX_RESULT_CHARS = 500
MAX_SUB_ID_CHARS = 64
STALE_REASON = ("worker 在执行这条请求时退出了（被杀或机器重启），没有重试。"
                "可能已经部分生效：先看订阅列表，再决定要不要重新提交")


class RequestError(ValueError):
    """请求的内容不对。消息直接给人看。"""


def _text(payload: dict, key: str, limit: int, required: bool = False) -> str:
    v = payload.get(key, "")
    if v is None:
        v = ""
    if not isinstance(v, str):
        raise RequestError(f"{key} 要是文字")
    v = v.strip()
    if any(not ch.isprintable() for ch in v):
        raise RequestError(f"{key} 里有不可打印的字符")
    if len(v) > limit:
        raise RequestError(f"{key} 太长（最多 {limit} 个字）")
    if required and not v:
        raise RequestError(f"缺 {key}")
    return v


def normalize(action: str, payload) -> dict:
    """按种类核对并规整 payload。只认各种类自己的键，多出来的键拒掉。不联网。"""
    if action not in ACTIONS:
        raise RequestError(f"不认识的请求种类：{action!r}")
    if not isinstance(payload, dict):
        raise RequestError("请求内容要是一个对象")
    allowed = {"sub_add": {"url", "kind", "name", "source_type", "category", "max_per_day"},
               "sub_remove": {"sub_id"}, "sub_check": {"sub_id"},
               "sub_auto_check": {"sub_id", "auto_check"}}[action]
    extra = set(payload) - allowed
    if extra:
        raise RequestError(f"请求里有不认识的项：{', '.join(sorted(map(str, extra)))}")
    if action == "sub_add":
        url = _text(payload, "url", MAX_URL_CHARS, required=True)
        try:
            url = public_subs.check_url(url)
            k, ck = public_subs.normalize_kind(_text(payload, "kind", 20, required=True))
            per_day = payload.get("max_per_day")
            if per_day is not None:
                if ck != "papers":
                    raise public_subs.SubscriptionError("每天最多处理的篇数只有论文订阅能设")
                public_subs.check_max_per_day(per_day)
        except public_subs.SubscriptionError as e:
            raise RequestError(str(e)) from None
        # 请求里存用户写的种类（meetings、papers 原样留着），执行时再拆成 kind 和 cloud_kind
        out = {"url": url, "kind": ck or k, "name": _text(payload, "name", MAX_NAME_CHARS),
               "source_type": _text(payload, "source_type", 40), "category": _text(payload, "category", 60)}
        if per_day is not None:
            out["max_per_day"] = per_day
        return out
    out = {"sub_id": _text(payload, "sub_id", MAX_SUB_ID_CHARS, required=True)}
    if action == "sub_auto_check":
        v = payload.get("auto_check")
        if not isinstance(v, bool):
            raise RequestError("auto_check 要是真或假")
        out["auto_check"] = v
    return out


def _row(r: sqlite3.Row) -> dict:
    try:
        payload = json.loads(r["payload"])
    except ValueError:
        payload = {}
    return {"id": r["id"], "action": r["action"], "payload": payload, "status": r["status"],
            "requested_by": r["requested_by"], "requested_at": r["requested_at"],
            "finished_at": r["finished_at"], "result": r["result"]}


def submit(conn: sqlite3.Connection, action: str, payload: dict, requested_by: str,
           now: Optional[int] = None, *, in_transaction: bool = False) -> str:
    """写一条 pending 的请求，返回 id。requested_by 是管理员的账号 id（调用方已核对过身份）。

    in_transaction=True：在调用方已开的写事务里写，不自己开事务（管理后台把请求和审计放进同一个事务）。
    不写时自己开事务，行为同以前。"""
    clean = normalize(action, payload)
    body = json.dumps(clean, ensure_ascii=False, sort_keys=True)
    if len(body.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise RequestError("请求内容太大")
    req_id = uuid.uuid4().hex

    def work():
        conn.execute("INSERT INTO admin_requests (id, action, payload, status, requested_by, requested_at)"
                     " VALUES (?, ?, ?, 'pending', ?, ?)", (req_id, action, body, requested_by, _now(now)))

    if in_transaction:
        if not conn.in_transaction:
            raise RuntimeError("in_transaction=True 时要在写事务里调")
        work()
    else:
        with transaction(conn):
            work()
    return req_id


def get(conn: sqlite3.Connection, req_id: str) -> Optional[dict]:
    r = conn.execute("SELECT * FROM admin_requests WHERE id = ?", (req_id,)).fetchone()
    return _row(r) if r is not None else None


def recent(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    limit = max(1, min(int(limit), 500))
    return [_row(r) for r in conn.execute(
        "SELECT * FROM admin_requests ORDER BY requested_at DESC, rowid DESC LIMIT ?", (limit,))]


def open_count(conn: sqlite3.Connection) -> int:
    """还没执行完的请求（pending 和 running）有几条。worker 两轮之间用它决定要不要拿处理锁。"""
    return conn.execute("SELECT COUNT(*) FROM admin_requests WHERE status IN ('pending', 'running')").fetchone()[0]


def claim_next(conn: sqlite3.Connection) -> Optional[dict]:
    """拿走最早的一条 pending，改成 running。没有就返回 None。一条请求只会被拿走一次。"""
    with transaction(conn):
        r = conn.execute("SELECT id FROM admin_requests WHERE status = 'pending'"
                         " ORDER BY requested_at, rowid LIMIT 1").fetchone()
        if r is None:
            return None
        cur = conn.execute("UPDATE admin_requests SET status = 'running' WHERE id = ? AND status = 'pending'",
                           (r["id"],))
        if cur.rowcount != 1:
            return None
    return get(conn, r["id"])


def finish(conn: sqlite3.Connection, req_id: str, *, ok: bool, result: str, now: Optional[int] = None) -> None:
    """running 改成 done 或 failed，写结果。不是 running 的抛 LookupError（不覆盖已有的结果）。"""
    with transaction(conn):
        cur = conn.execute("UPDATE admin_requests SET status = ?, finished_at = ?, result = ?"
                           " WHERE id = ? AND status = 'running'",
                           ("done" if ok else "failed", _now(now), (result or "")[:MAX_RESULT_CHARS], req_id))
        if cur.rowcount != 1:
            raise LookupError(f"没有在执行的请求 {req_id}")


def fail_stale(conn: sqlite3.Connection, now: Optional[int] = None) -> int:
    """把 running 的都改成 failed，原因写明。只在拿着处理锁时调。返回改了几条。"""
    with transaction(conn):
        cur = conn.execute("UPDATE admin_requests SET status = 'failed', finished_at = ?, result = ?"
                           " WHERE status = 'running'", (_now(now), STALE_REASON))
        return cur.rowcount


def requester_ok(conn: sqlite3.Connection, account_id: str) -> bool:
    """提交请求的人现在还是在用的管理员（admin 或 editor）吗（执行前再核一次：提交后被降级或停用的，请求不执行）。"""
    r = conn.execute("SELECT role, status FROM accounts WHERE id = ?", (account_id,)).fetchone()
    return r is not None and r["role"] in ("admin", "editor") and r["status"] == "active"


# ---------------------------------------------------------------- worker_state

def beat(conn: sqlite3.Connection, key: str, value: str, now: Optional[int] = None) -> None:
    with transaction(conn):
        conn.execute("INSERT INTO worker_state (key, value, at) VALUES (?, ?, ?)"
                     " ON CONFLICT (key) DO UPDATE SET value = excluded.value, at = excluded.at",
                     (key, str(value)[:200], _now(now)))


def worker_state(conn: sqlite3.Connection) -> dict:
    """{键: {"value", "at"}}。"""
    return {r["key"]: {"value": r["value"], "at": r["at"]}
            for r in conn.execute("SELECT key, value, at FROM worker_state")}
