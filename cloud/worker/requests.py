"""worker 执行管理请求（云端第 2 步方案 4.5 节、7.2 节第 5 批）。

请求由管理后台写进 admin_requests（存取在 cloud/public/admin_requests.py），worker 拿着处理锁逐条执行：

- sub_add：先核对链接（cloud/worker/urlguard：写法、解析结果不许落在本机、内网、链路本地、元数据地址），
  同一个链接、同一种已有就直接拒（不联网）；名字或来源类型没给全时联网探一下（seam.discover）；
  再写 subscriptions.json（core/subscriptions_store 在锁里经 core/atomic 写，被杀也不会留半个文件）。
- sub_remove：只从列表里拿掉（cloud/public/subscriptions.remove）。公共库里的笔记、处理记录不删；
  public_catalog 由对账改成 removed；关注行不动。订阅 id 要完整写对，不认前缀。
- sub_check：先核对这个订阅的链接，再检查并处理一次（Worker.run_sub，trigger 记 admin），记一条任务。
- sub_auto_check：开关自动检查。

几条规矩：
- 执行前再核一次：payload 按提交时的规则重新核对；提交的人现在还得是在用的管理员。
- 一条请求只执行一次。失败的不重试，原因写在 result 里。worker 被杀在执行中间：下一次拿到处理锁时
  这条 running 改成 failed（admin_requests.fail_stale），原因写明可能已部分生效。
- 每执行完一条跑一次 catalog.reconcile()，后台的订阅页马上看得到变化。
- 结果文字去掉钥匙，最长 admin_requests.MAX_RESULT_CHARS 个字。
- 一次最多执行 MAX_PER_PASS 条；stop 置上以后不再拿新的。
"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

from cloud.public import admin_requests as store
from cloud.public import catalog
from cloud.public import subscriptions as public_subs
from cloud.worker import urlguard

if TYPE_CHECKING:   # pragma: no cover
    from cloud.worker.scheduler import Worker

MAX_PER_PASS = 20


def _seam():
    from cloud.processing import seam
    return seam


def _secrets(worker: "Worker") -> list[str]:
    pol = worker.settings.policy
    return [s for s in (pol.model.api_key, pol.asr.api_key) if s]


def _scrub(text: str, secrets: list[str]) -> str:
    out = str(text or "")
    for s in secrets:
        out = out.replace(s, "***")
    return out


# ---------------------------------------------------------------- 四种请求

def _add(worker: "Worker", p: dict) -> tuple[bool, str]:
    url = urlguard.check(p["url"])
    kind = p["kind"]
    k, ck = public_subs.normalize_kind(kind)
    if any(it.get("url") == url and it.get("kind") == k and (it.get("cloud_kind") or "") == ck
           for it in public_subs.list_all(worker.lib)):
        return False, "这个链接已经订阅过了"
    name, source_type = p.get("name") or "", p.get("source_type") or ""
    if not (name and source_type):
        got = _seam().discover(url)
        name = name or got.get("name") or "Untitled"
        source_type = source_type or got.get("source_type") or "unknown"
    item = public_subs.add(worker.lib, url=url, name=name, kind=kind, source_type=source_type,
                           category=p.get("category") or "", max_per_day=p.get("max_per_day"))
    return True, f"已加：{item['id']}  {item['name']}（{public_subs.catalog_kind(item)}，{item['source_type']}）"


def _remove(worker: "Worker", p: dict) -> tuple[bool, str]:
    item = public_subs.get(worker.lib, p["sub_id"])
    if item is None or not public_subs.remove(worker.lib, item["id"]):
        return False, "没有这个订阅（订阅 id 要完整写对）"
    return True, f"已拿掉：{item['id']}  {item.get('name') or ''}（公共库里的笔记留着，关注的人还看得到旧内容）"


def _auto_check(worker: "Worker", p: dict) -> tuple[bool, str]:
    item = public_subs.set_auto_check(worker.lib, p["sub_id"], p["auto_check"])
    if item is None:
        return False, "没有这个订阅（订阅 id 要完整写对）"
    return True, f"「{item.get('name') or ''}」的自动检查已{'打开' if item.get('auto_check') else '暂停'}"


def _check(worker: "Worker", conn: sqlite3.Connection, p: dict) -> tuple[bool, str]:
    item = public_subs.get(worker.lib, p["sub_id"])
    if item is None:
        return False, "没有这个订阅（订阅 id 要完整写对）"
    urlguard.check(item.get("url") or "")
    row = worker.run_sub(conn, item, "admin")
    text = (f"任务 {row['id'][:12]}：{row['status']}，新内容 {row['found']} 条，这次处理 {row['selected']} 条，"
            f"成功 {row['processed']}，失败 {row['failed']}，等转写 {row['waiting']}，等补取 {row['pending_fetch']}")
    if row.get("error"):
        text += f"。{row['error']}"
    return row["status"] in ("ok", "stopped"), text


def execute(worker: "Worker", conn: sqlite3.Connection, req: dict) -> tuple[bool, str]:
    """执行一条已经 claim 的请求，返回 (成功没有, 给人看的结果)。普通异常都收住，不往外抛。"""
    action = req.get("action")
    try:
        p = store.normalize(action, req.get("payload"))
    except store.RequestError as e:
        return False, f"请求内容不对：{e}"
    if not store.requester_ok(conn, req.get("requested_by") or ""):
        return False, "提交请求的账号现在不是在用的管理员，不执行"
    try:
        if action == "sub_add":
            return _add(worker, p)
        if action == "sub_remove":
            return _remove(worker, p)
        if action == "sub_auto_check":
            return _auto_check(worker, p)
        if action == "sub_check":
            return _check(worker, conn, p)
        return False, f"不认识的请求种类：{action!r}"
    except urlguard.BlockedURL as e:
        return False, f"链接被拒，没有联网：{e}"
    except public_subs.DuplicateSubscription:
        return False, "这个链接已经订阅过了"
    except public_subs.SubscriptionError as e:
        return False, str(e)
    except public_subs.StoreCorrupt as e:
        return False, f"公共订阅列表读不出来：{e}"
    except Exception as e:  # noqa: BLE001  一条请求出错不影响别的请求和处理
        return False, _scrub(f"执行出错：{type(e).__name__}: {e}", _secrets(worker))


def run_probes(worker: "Worker", conn: sqlite3.Connection, *, limit: int = 5) -> int:
    """探订阅建议的链接（v0.6 批 6a）：只发列表请求，不碰模型，不写订阅。结果写回建议行，后台据此决定能不能批准。
    链接先过 urlguard（不许落在本机、内网）。返回这次探了几条。"""
    from cloud.accounts import suggestions
    from cloud.public import linkrules
    done = 0
    for row in suggestions.pending_probes(conn, limit):
        ok, detail = False, ""
        try:
            url = urlguard.check(row["url"])
            wanted = linkrules.link_identity(url)
            if any(linkrules.link_identity(it["url"]) == wanted for it in public_subs.list_all(worker.lib)
                   if isinstance(it.get("url"), str)):
                detail = "这个链接已经是公共订阅了"
            else:
                got = _seam().discover(url)
                count = int(got.get("count") or 0)
                if count > 0:
                    ok, detail = True, f"{got.get('name') or '（没有名字）'}，{got.get('source_type') or 'unknown'}，读到 {count} 条"
                else:
                    detail = "没有读到任何条目"
        except urlguard.BlockedURL as e:
            detail = f"链接被拒，没有联网：{e}"
        except Exception as e:  # noqa: BLE001  一条探测出错不影响别的
            detail = _scrub(f"探测出错：{type(e).__name__}", _secrets(worker))
        suggestions.set_probe(conn, row["id"], ok, detail)
        done += 1
    return done


def run_transfers(worker: "Worker", conn: sqlite3.Connection) -> dict:
    """批 6b：批准的建议对应的 sub_add 做完后，停用提建议者的私人订阅；停用满 30 天清钥匙。只改数据库，不读私有文件。"""
    from cloud.accounts import suggestions
    out = suggestions.run_transfers(conn)
    if out["done"] or out["failed"] or out["purged"]:
        worker.log(f"订阅建议转公共：停用 {out['done']}，失败 {out['failed']}，清钥匙 {out['purged']}")
    return out


def reconcile(worker: "Worker", conn: sqlite3.Connection) -> None:
    try:
        catalog.reconcile(conn, worker.settings.data_root)
    except (catalog.CatalogSourceError, sqlite3.Error) as e:
        worker.log(f"公共目录对账没做成：{e}")


def run_pending(worker: "Worker", conn: sqlite3.Connection, *, limit: int = MAX_PER_PASS) -> list[dict]:
    """执行等着的请求。调用方拿着处理锁。返回执行过的请求（执行后的样子）。"""
    n = store.fail_stale(conn)
    if n:
        worker.log(f"上次有 {n} 条管理请求执行到一半，记成 failed")
    out = []
    while len(out) < limit and not worker.should_stop():
        req = store.claim_next(conn)
        if req is None:
            break
        ok, result = execute(worker, conn, req)
        result = _scrub(result, _secrets(worker))
        try:
            store.finish(conn, req["id"], ok=ok, result=result)
        except (LookupError, sqlite3.Error) as e:   # 写不回去：留着 running，下次拿到锁时记成 failed
            worker.log(f"管理请求 {req['id'][:12]} 的结果写不进库：{type(e).__name__}")
        worker.log(f"管理请求 {req['id'][:12]}（{req['action']}）：{'完成' if ok else '失败'}")
        reconcile(worker, conn)
        out.append(store.get(conn, req["id"]) or req)
    return out
