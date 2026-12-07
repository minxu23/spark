"""公共目录的管理属性：public_catalog 表的存取和对账（云端第 2 步方案 2.2、2.3、2.5 节）。

- 订阅本身仍在 <数据根目录>/public/subscriptions.json，那是「worker 处理什么」的唯一来源。
  这张表只按订阅 id 存管理属性：是不是默认关注、简介、状态，加上最后一次对账时的名字和种类。
- reconcile()：让表跟上 JSON。JSON 有、表里没有的，补一行默认值；表里 active、JSON 里没有的，改成 removed；
  removed 的又出现在 JSON 里，改回 active（默认关注和简介留着）；名字、种类变了的，跟着改。
  重复跑结果不变。只读 JSON，不写 JSON；不经 core/subscriptions_store（那边读的时候可能写回）。
  JSON 读不出来或格式不对：抛 CatalogSourceError，表一行不动。
  文件不存在：表里没有 active 的行时当作没有订阅；有的话抛 CatalogSourceError（多半是数据根目录不对、
  数据盘没挂上），不把全部订阅标成 removed。
  读文件放在写事务里面：两个进程同时对账时，后拿到写锁的那个读到的是更新的文件，旧内容不会盖掉新内容。
- 不删行。关注表（cloud/accounts/follows.py）引用的订阅 id 永远查得到名字。
- 不联网，不导入 apps、cloud/processing。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Optional

from cloud.accounts.common import ADMIN_ACTOR, audit, now as _now
from cloud.db.connection import transaction
from cloud.public.library import subscriptions_path

STATUSES = ("active", "removed")
MAX_DESCRIPTION = 1000


class CatalogSourceError(RuntimeError):
    """subscriptions.json 读不出来或格式不对。表没动。"""


@dataclass
class ReconcileResult:
    added: list[str] = field(default_factory=list)       # 新补的行
    restored: list[str] = field(default_factory=list)    # removed 改回 active
    updated: list[str] = field(default_factory=list)     # 名字或种类变了
    removed: list[str] = field(default_factory=list)     # active 改成 removed

    @property
    def changed(self) -> bool:
        return bool(self.added or self.restored or self.updated or self.removed)


def _row(r: sqlite3.Row) -> dict:
    return {"sub_id": r["sub_id"], "is_default": bool(r["is_default"]), "description": r["description"],
            "status": r["status"], "name": r["name"], "kind": r["kind"], "added_at": r["added_at"],
            "removed_at": r["removed_at"]}


def get(conn: sqlite3.Connection, sub_id: str) -> Optional[dict]:
    if not isinstance(sub_id, str) or not sub_id:
        return None
    r = conn.execute("SELECT * FROM public_catalog WHERE sub_id = ?", (sub_id,)).fetchone()
    return _row(r) if r is not None else None


def list_all(conn: sqlite3.Connection, status: Optional[str] = None) -> list[dict]:
    if status is None:
        rows = conn.execute("SELECT * FROM public_catalog ORDER BY added_at, sub_id")
    elif status in STATUSES:
        rows = conn.execute("SELECT * FROM public_catalog WHERE status = ? ORDER BY added_at, sub_id", (status,))
    else:
        raise ValueError(f"状态只能是 {', '.join(STATUSES)}")
    return [_row(r) for r in rows]


def read_items(data_root: str) -> Optional[list[dict]]:
    """只读地取 subscriptions.json 里的订阅：[{"id", "name", "kind"}]（kind 取 cloud_kind，没有就取 kind）。id 不是非空文字的条目跳过，
    同一个 id 只取第一条。文件不存在返回 None。读不出来或不是列表：抛 CatalogSourceError。"""
    path = subscriptions_path(data_root)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as e:
        raise CatalogSourceError(f"公共订阅列表读不出来（{type(e).__name__}）") from None
    if not isinstance(data, list):
        raise CatalogSourceError("公共订阅列表格式不对（应该是一个列表）")
    out, seen = [], set()
    for item in data:
        if not isinstance(item, dict):
            continue
        sid = item.get("id")
        if not isinstance(sid, str) or not sid.strip() or sid in seen:
            continue
        seen.add(sid)
        name, kind, cloud_kind = item.get("name"), item.get("kind"), item.get("cloud_kind")
        # 目录里的种类：cloud_kind（meetings、papers）优先，没有就是 kind（podcast、track）。jobs.kind 不受影响
        if isinstance(cloud_kind, str) and cloud_kind in ("meetings", "papers"):
            kind = cloud_kind
        out.append({"id": sid, "name": name if isinstance(name, str) else "",
                    "kind": kind if isinstance(kind, str) else ""})
    return out


def reconcile(conn: sqlite3.Connection, data_root: str, now: Optional[int] = None) -> ReconcileResult:
    """让 public_catalog 跟上 subscriptions.json。见模块说明。"""
    t = _now(now)
    result = ReconcileResult()
    with transaction(conn):
        # 在写锁里读文件：读不出来就抛，事务回滚，表不动
        items = read_items(data_root)
        existing = {r["sub_id"]: r for r in conn.execute("SELECT * FROM public_catalog")}
        if items is None:
            if any(r["status"] == "active" for r in existing.values()):
                raise CatalogSourceError("公共订阅列表文件不存在，表里却有订阅；先核对数据根目录")
            items = []
        wanted = {it["id"]: it for it in items}
        for sid, it in wanted.items():
            r = existing.get(sid)
            if r is None:
                conn.execute("INSERT INTO public_catalog (sub_id, status, name, kind, added_at)"
                             " VALUES (?, 'active', ?, ?, ?)", (sid, it["name"], it["kind"], t))
                result.added.append(sid)
                continue
            if r["status"] != "active":
                conn.execute("UPDATE public_catalog SET status = 'active', removed_at = NULL WHERE sub_id = ?",
                             (sid,))
                result.restored.append(sid)
            if r["name"] != it["name"] or r["kind"] != it["kind"]:
                conn.execute("UPDATE public_catalog SET name = ?, kind = ? WHERE sub_id = ?",
                             (it["name"], it["kind"], sid))
                result.updated.append(sid)
        for sid, r in existing.items():
            if sid not in wanted and r["status"] == "active":
                conn.execute("UPDATE public_catalog SET status = 'removed', removed_at = ? WHERE sub_id = ?",
                             (t, sid))
                result.removed.append(sid)
    return result


def set_default(conn: sqlite3.Connection, sub_id: str, is_default: bool, actor: str = ADMIN_ACTOR,
                now: Optional[int] = None, note: str = "") -> bool:
    """标成或取消默认关注。只改表，不套给已有用户（第 2 步方案 8.2 第 2 条）。
    设成默认只认 active 的订阅；取消默认不管状态。改了返回 True；没有这一行或订阅已拿掉（设默认时）返回 False。"""
    if not isinstance(is_default, bool):
        raise ValueError("is_default 要是真或假")
    t = _now(now)
    sql = "UPDATE public_catalog SET is_default = ? WHERE sub_id = ?"
    if is_default:
        sql += " AND status = 'active'"
    with transaction(conn):
        if conn.execute(sql, (1 if is_default else 0, sub_id)).rowcount != 1:
            return False
        audit(conn, actor, "catalog.set_default", sub_id, f"is_default={int(is_default)}{note}", at=t)
    return True


def set_description(conn: sqlite3.Connection, sub_id: str, text: str, actor: str = ADMIN_ACTOR,
                    now: Optional[int] = None, note: str = "") -> bool:
    """改简介（去两头空白，去掉不可打印的字符，换行留着，最多 MAX_DESCRIPTION 个字）。没有这一行返回 False。
    note：审计详情后面加的一段（管理后台公网模式写 via=public ip=…）。"""
    if not isinstance(text, str):
        raise ValueError("简介要是文字")
    clean = "".join(ch for ch in text.strip() if ch.isprintable() or ch == "\n")
    if len(clean) > MAX_DESCRIPTION:
        raise ValueError(f"简介最多 {MAX_DESCRIPTION} 个字")
    t = _now(now)
    with transaction(conn):
        if conn.execute("UPDATE public_catalog SET description = ? WHERE sub_id = ?", (clean, sub_id)).rowcount != 1:
            return False
        audit(conn, actor, "catalog.set_description", sub_id, f"length={len(clean)}{note}", at=t)
    return True
