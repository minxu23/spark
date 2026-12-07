"""论文订阅的处理（云端 v0.3 规格 2.2 节）：订阅源里每一条的链接按 core/papers 的规则存成一篇论文。

只导入 core，不导入 apps（订阅源的条目由 cloud/processing/seam.py 列好交进来）。不读个人版的设置、钥匙、笔记库位置。

选哪几条：
- 订阅源里没见过的条目（处理记录里没有这个 id）按发表日期从新到旧排；失败过的（没成、也不是被跳过的）排在没见过的后面，再试。
- 每个订阅每天最多处理 max_per_day 篇（默认 5，1 到 30；失败的尝试也算一次），一次最多 max_items 篇。
- 失败的同一条一天只试一次，累计失败 MAX_ATTEMPTS 次后记成 no_content，不再试。
- 链接先过 url_check（seam 交 cloud/worker/urlguard.check：内网、元数据地址不抓）。
- 先在整个 Spark/论文/（各订阅文件夹）里查重：同一篇已经有了，这一条记成 ok（DUP_NOTE），不占名额，不调模型。
- 当天的名额用完时，订阅源里还没见过的全部记成「跳过」（处理记录里一行 ok 为假、no_content 为真），以后不补。
  所以第一次订一个一天上百篇的分类，只处理最新的几篇，旧的不会隔天慢慢补回来。
- 「今天」由 today() 给（测试里换掉），按服务器本地日期。

输出：<订阅文件夹>（Spark/论文/<订阅名>/）下一篇一个 .md，PDF 原件在它下面的 attachments/。处理记录 .manifest.json
每篇写一行（relative_path 是这篇的 .md），/latest 靠它列条目。处理记录的锁放在公共库的锁目录里。
模型只走调用方交进来的 policy.model（seam 已核对过后端和地址）；翻译、摘要都用同一个模型。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from core import clips
from core import llm as core_llm
from core import manifest as core_manifest
from core import papers

from cloud.processing import policy as _policy
from cloud.public import subscriptions as public_subs
from cloud.public.library import NAME_MAX_BYTES, PublicLibrary

SKIP_NOTE = "超过每天的名额，没处理"
DUP_NOTE = "别的论文订阅里已经有这一篇，没再存"   # ok 行，不占名额，不调模型
BLOCKED_PREFIX = "链接不能抓取"                    # 内网等地址：no_content，不占名额
MAX_ATTEMPTS = 3                                  # 同一条累计失败这么多次后不再试
MAX_ERROR_CHARS = 300


def today() -> str:
    """服务器本地日期 YYYY-MM-DD。测试里换成固定的日子。"""
    return time.strftime("%Y-%m-%d")


def max_per_day(sub: dict) -> int:
    v = sub.get("max_per_day")
    lo, hi = public_subs.MAX_PER_DAY_RANGE
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        return public_subs.MAX_PER_DAY_DEFAULT
    return v


@dataclass
class Plan:
    unseen: list[dict] = field(default_factory=list)    # 没见过的，从新到旧
    retry: list[dict] = field(default_factory=list)     # 失败过的
    used: int = 0                                       # 今天已经用掉的名额
    cap: int = 0

    @property
    def left(self) -> int:
        return max(0, self.cap - self.used)

    @property
    def pending(self) -> list[dict]:
        """今天能处理的（还没按 max_items 截）。"""
        return (self.unseen + self.retry)[:self.left]


def _rows(folder: str) -> dict:
    try:
        return core_manifest.load(folder).get("entries") or {}
    except (core_manifest.ManifestCorrupt, OSError):
        return {}


def _attempts(row: dict) -> int:
    v = row.get("attempts")
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def plan(sub: dict, entries: list[dict], *, day: Optional[str] = None) -> Plan:
    """按处理记录算今天该处理哪几条。只读。"""
    day = day or today()
    rows = _rows(sub["folder"])
    used = sum(1 for r in rows.values()
               if isinstance(r, dict) and r.get("error") not in (SKIP_NOTE, DUP_NOTE)
               and not str(r.get("error") or "").startswith(BLOCKED_PREFIX)
               and str(r.get("updated_at") or "").startswith(day))
    ordered = sorted((e for e in entries if e.get("id") and e.get("url")),
                     key=lambda e: e.get("publish_date") or "", reverse=True)   # sorted 稳定：同一天保持源里的先后
    out = Plan(used=used, cap=max_per_day(sub))
    seen = set()
    for e in ordered:
        if e["id"] in seen:
            continue
        seen.add(e["id"])
        row = rows.get(e["id"])
        if row is None:
            out.unseen.append(e)
        elif isinstance(row, dict) and row.get("ok") is not True and not row.get("no_content") \
                and row.get("error") != SKIP_NOTE and _attempts(row) < MAX_ATTEMPTS \
                and not str(row.get("updated_at") or "").startswith(day):   # 同一条一天只试一次
            out.retry.append(dict(e, last_error=row.get("error") or ""))
    return out


def _entry_record(entry: dict, published: str = "") -> dict:
    rec = {"id": entry["id"], "title": str(entry.get("title") or "")[:500], "url": str(entry.get("url") or "")}
    day = entry.get("publish_date") or published
    if isinstance(day, str) and len(day) == 8 and day.isdigit():
        rec["publish_date"] = day
    if entry.get("source_type"):
        rec["source_type"] = entry["source_type"]
    return rec


def _write_rows(lib: PublicLibrary, folder: str, day: str, updates: list[dict]) -> None:
    """一次事务写几行。updates：{entry, ok, error?, relative_path?, no_content?, published?}。"""
    if not updates:
        return
    stamp = f"{day}T{time.strftime('%H:%M:%S')}"

    def fn(m: dict) -> None:
        rows = m.setdefault("entries", {})
        for u in updates:
            e = u["entry"]
            old = rows.get(e["id"])
            rank = old.get("rank") if isinstance(old, dict) and isinstance(old.get("rank"), int) \
                else core_manifest.next_rank(r for r in rows.values() if isinstance(r, dict))
            extra = {"no_content": True} if u.get("no_content") else {}
            if u.get("attempts"):
                extra["attempts"] = u["attempts"]
            args = {"relative_path": u["relative_path"]} if u.get("relative_path") else {}
            if u.get("error"):
                args["error"] = u["error"]
            row = core_manifest.new_row(rank=rank, entry=_entry_record(e, u.get("published") or ""), ok=bool(u["ok"]),
                                        **args, **extra)
            row["updated_at"] = stamp
            rows[e["id"]] = row

    os.makedirs(folder, exist_ok=True)
    core_manifest.update(folder, fn, locks_dir=lib.locks_dir)


def _find_everywhere(root: str, url: str) -> Optional[dict]:
    """整个 Spark/论文/（各订阅文件夹）里有没有同一篇（同一个 arXiv 编号、同一个网址）。"""
    base = clips.PAPERS_DIR
    aid = papers.arxiv_id(url)
    keys = {"aid": aid} if aid else {"url": url}
    try:
        names = sorted(n for n in os.listdir(os.path.join(root, *base.split("/"))) if not n.startswith("."))
    except OSError:
        return None
    for n in names:
        if not os.path.isdir(os.path.join(root, *base.split("/"), n)):
            continue
        hit = papers.find_existing(root, folder=f"{base}/{n}", **keys)
        if hit:
            return hit
    return None


def _scrub(text: object, secrets: list[str]) -> str:
    out = str(text or "")
    for s in secrets:
        out = out.replace(s, "***")
    return out[:MAX_ERROR_CHARS]


def make_ask(policy: _policy.Policy, stop_flag: Optional[Callable[[], bool]] = None):
    m = policy.model

    def ask(prompt, max_tokens=4000, timeout=600, images=None):
        return core_llm.complete(prompt, m.backend, api_key=m.api_key, model=m.model, api_base=m.api_base,
                                 max_tokens=max_tokens, timeout=timeout, stop_flag=stop_flag, images=images)
    return ask


def run(lib: PublicLibrary, sub: dict, entries: list[dict], policy: _policy.Policy, *, max_items: int,
        stop_flag: Optional[Callable[[], bool]] = None, progress: Optional[Callable[[str], None]] = None,
        fetch=None, url_check: Optional[Callable[[str], str]] = None) -> dict:
    """处理一个论文订阅。返回 {found, selected, processed, failed, waiting, pending_fetch, stopped, errors}。
    fetch：测试里换掉取论文内容的函数（同 core/papers.fetch_link）。"""
    _policy.verify(policy)
    if max_items < 1:
        raise ValueError("每次最多处理的条数要大于 0")
    folder = sub["folder"]
    day = today()
    p = plan(sub, entries, day=day)
    out = {"found": len(p.unseen) + len(p.retry), "selected": 0, "processed": 0, "failed": 0, "waiting": 0,
           "pending_fetch": 0, "stopped": False, "errors": []}
    secrets = [s for s in (policy.model.api_key, policy.asr.api_key) if s]
    ask = make_ask(policy, stop_flag)
    check = url_check or public_subs.check_url
    root = lib.vault_root
    folder_rel = os.path.relpath(folder, root).replace(os.sep, "/")
    budget = min(p.left, max_items)
    attempted = 0
    visited: set = set()
    for e in p.unseen + p.retry:
        if attempted >= budget:
            break
        if stop_flag and stop_flag():
            out["stopped"] = True
            break
        visited.add(e["id"])
        try:
            url = check(e["url"])
        except Exception as ex:  # noqa: BLE001  内网、元数据地址等：不抓，也不再试
            msg = _scrub(f"{BLOCKED_PREFIX}：{ex}", secrets)
            _write_rows(lib, folder, day, [{"entry": e, "ok": False, "error": msg, "no_content": True}])
            out["failed"] += 1
            out["errors"].append(msg)
            continue
        same = _find_everywhere(root, url)
        if same:   # 别的订阅（或本订阅）里已经有：记 ok，不占名额，不调模型
            _write_rows(lib, folder, day, [{"entry": e, "ok": True, "error": DUP_NOTE}])
            continue
        attempted += 1
        try:
            res = papers.save_to_folder(root, url, folder=folder_rel, ask=ask, translate=True,
                                        max_name_bytes=NAME_MAX_BYTES, fetch=fetch)
            _write_rows(lib, folder, day, [{"entry": e, "ok": True, "relative_path": res["name"],
                                            "published": res.get("published", "")}])
            out["processed"] += 1
            if progress:
                progress(f"论文「{res['title'][:40]}」已存")
        except Exception as ex:  # noqa: BLE001  一篇出错不影响别的篇
            msg = _scrub(f"{type(ex).__name__}: {ex}", secrets)
            n = _attempts(_rows(folder).get(e["id"]) or {}) + 1
            _write_rows(lib, folder, day, [{"entry": e, "ok": False, "error": msg, "attempts": n,
                                            "no_content": n >= MAX_ATTEMPTS}])
            out["failed"] += 1
            out["errors"].append(msg)
            if progress:
                progress(f"论文没存成：{msg}")
    out["selected"] = attempted
    # 今天的名额用完了：订阅源里还没见过的记成跳过，以后不补
    if not out["stopped"] and p.used + attempted >= p.cap:
        skipped = [{"entry": e, "ok": False, "error": SKIP_NOTE, "no_content": True}
                   for e in p.unseen if e["id"] not in visited]
        _write_rows(lib, folder, day, skipped)
    out["errors"] = out["errors"][:20]
    return out
