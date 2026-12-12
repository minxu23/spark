"""合并询问（v0.6 批 6c，docs/云端规格/v0.6-内容流转.md 第五节）。

订阅建议批准、公共订阅上线后，别的用户私订了同一个源的，先问他。同意：停用他的私人订阅（保留 30 天后清钥匙），
改关注公共订阅。不同意或 30 天不回答：什么都不动。**不复制、不换路径、不动他的私有文件和 reading_flags。**

scan 要解密私人订阅的链接，只能在拿着报告钥匙的工作台进程里跑。别的函数不解密。
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from cloud.accounts import follows
from cloud.accounts.common import new_id, now as _now
from cloud.db.connection import transaction
from cloud.private import feeds as private_feeds
from cloud.public import linkrules

OFFER_DAYS = 30 * 86400          # 询问等多久
RETENTION = 30 * 86400           # 同意后私人订阅停用保留多久，再清钥匙
_PUBLIC = ("id", "title", "status", "detail", "created_at", "expires_at")


class NotFound(Exception):
    pass


class NotAsked(Exception):
    """已经回答过或已过期。"""


def scan(conn: sqlite3.Connection, cipher, public_items: list[dict], now: Optional[int] = None) -> int:
    """给已上线的建议找私订同一个源的人，写询问。返回写了几条。公共订阅还没进目录的建议留到下一轮。"""
    stamp = _now(now)
    made = 0
    ident = {}
    for item in public_items:
        try:
            ident.setdefault(linkrules.link_identity(item["url"]), item)
        except (KeyError, TypeError, ValueError):
            continue
    todo = conn.execute(
        "SELECT s.id, s.url, s.kind, s.from_feed_id FROM subscription_suggestions s"
        " JOIN admin_requests r ON r.id = s.request_id"
        " WHERE s.status = 'approved' AND s.offers_scanned = 0 AND r.status = 'done' ORDER BY s.decided_at").fetchall()
    for sug in todo:
        sub = ident.get(linkrules.link_identity(sug["url"]))
        if sub is None or not isinstance(sub.get("id"), str):
            continue
        if conn.execute("SELECT 1 FROM public_catalog WHERE sub_id = ? AND status = 'active'", (sub["id"],)).fetchone() is None:
            continue
        wanted = linkrules.link_identity(sug["url"])
        rows = conn.execute(
            "SELECT f.* FROM private_feeds f JOIN accounts a ON a.id = f.account_id"
            " WHERE f.enabled = 1 AND f.kind = ? AND length(f.config) > 0 AND a.status = 'active'"
            " AND a.role IN ('user', 'editor') AND f.id IS NOT ?", (sug["kind"], sug["from_feed_id"])).fetchall()
        with transaction(conn):
            for feed in rows:
                try:
                    url = private_feeds.config(cipher, dict(feed))["url"]
                    same = linkrules.link_identity(url) == wanted
                except Exception:  # noqa: BLE001  解不开或链接写法不对：跳过，不影响别人
                    continue
                if not same:
                    continue
                cur = conn.execute(
                    "INSERT OR IGNORE INTO merge_offers (id, account_id, feed_id, sub_id, title, status, created_at, expires_at)"
                    " VALUES (?, ?, ?, ?, ?, 'asked', ?, ?)",
                    (new_id(), feed["account_id"], feed["id"], sub["id"], str(sub.get("name") or feed["title"])[:100],
                     stamp, stamp + OFFER_DAYS))
                made += cur.rowcount
            conn.execute("UPDATE subscription_suggestions SET offers_scanned = 1 WHERE id = ?", (sug["id"],))
    return made


def list_for_account(conn: sqlite3.Connection, account_id: str) -> list[dict]:
    """自己还在等回答的询问。"""
    rows = conn.execute("SELECT * FROM merge_offers WHERE account_id = ? AND status = 'asked'"
                        " ORDER BY created_at, rowid", (account_id,)).fetchall()
    return [{k: r[k] for k in _PUBLIC} for r in rows]


def answer(conn: sqlite3.Connection, account_id: str, offer_id: str, accept: bool, now: Optional[int] = None) -> dict:
    """回答自己的询问。别人的、不存在的抛 NotFound；已回答或已过期抛 NotAsked。同意会马上做完（做不完 worker 接着做）。"""
    stamp = _now(now)
    with transaction(conn):
        row = conn.execute("SELECT status, expires_at FROM merge_offers WHERE id = ? AND account_id = ?",
                           (offer_id, account_id)).fetchone()
        if row is None:
            raise NotFound()
        if row["status"] != "asked" or row["expires_at"] <= stamp:
            raise NotAsked()
        conn.execute("UPDATE merge_offers SET status = ?, answered_at = ? WHERE id = ?",
                     ("accepted" if accept else "declined", stamp, offer_id))
    if accept:
        apply_accepted(conn, stamp)
    return {"id": offer_id, "status": "accepted" if accept else "declined"}


def apply_accepted(conn: sqlite3.Connection, now: Optional[int] = None) -> int:
    """做完同意了但还没做完的：先关注公共订阅，再停用私人订阅（顺序不能反：关注不成，私人订阅要照旧）。
    公共订阅已不在目录里：这条记成 expired，写原因，私人订阅不动。可以重复调。返回做完几条。"""
    stamp = _now(now)
    done = 0
    for o in conn.execute("SELECT * FROM merge_offers WHERE status = 'accepted' AND applied_at IS NULL").fetchall():
        try:
            follows.follow(conn, o["account_id"], o["sub_id"], stamp)
        except follows.NotFollowable:
            with transaction(conn):
                conn.execute("UPDATE merge_offers SET status = 'expired', detail = ? WHERE id = ?",
                             ("这个公共订阅已经不在目录里，你的私人订阅照旧", o["id"]))
            continue
        with transaction(conn):
            conn.execute("UPDATE private_feeds SET enabled = 0 WHERE id = ? AND account_id = ?",
                         (o["feed_id"], o["account_id"]))
            conn.execute("UPDATE merge_offers SET applied_at = ? WHERE id = ? AND applied_at IS NULL", (stamp, o["id"]))
        done += 1
    return done


def housekeeping(conn: sqlite3.Connection, now: Optional[int] = None) -> dict:
    """过期的询问记 expired（按不同意处理）；同意并停用满 30 天的，私人订阅还停着就清钥匙。可以重复调。"""
    stamp = _now(now)
    with transaction(conn):
        expired = conn.execute("UPDATE merge_offers SET status = 'expired' WHERE status = 'asked' AND expires_at <= ?",
                               (stamp,)).rowcount
        purged = 0
        for o in conn.execute("SELECT feed_id, account_id FROM merge_offers WHERE status = 'accepted'"
                              " AND applied_at IS NOT NULL AND applied_at <= ?", (stamp - RETENTION,)).fetchall():
            purged += conn.execute("UPDATE private_feeds SET config = X'' WHERE id = ? AND account_id = ? AND enabled = 0"
                                   " AND length(config) > 0", (o["feed_id"], o["account_id"])).rowcount
    return {"expired": expired, "purged": purged}


def run(conn: sqlite3.Connection, cipher, public_items: list[dict]) -> dict:
    """工作台进程每隔一段时间调一次。"""
    return {"offers": scan(conn, cipher, public_items), "applied": apply_accepted(conn), **housekeeping(conn)}
