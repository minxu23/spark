"""来源目录只读服务（供 GET /api/v1/sources 使用）。

按 core/catalog 的唯一认法扫描可见的播客、信息源、会议文件夹，合并订阅元信息（category、source_type），
并用 core/readlog 与阅读页共用的一套已读判断函数汇总每个来源的未读条数。只读，不导入 apps/。
"""

from __future__ import annotations

import os
import re
import unicodedata
from datetime import datetime
from typing import Optional

from core import catalog as core_catalog
from core import readlog as core_readlog
from core import vault as core_vault
from core.services import covers as covers_service

# 会议名称里的独立 4 位年份（1900–2099），前后不紧挨数字，避免误匹配 8 位日期或编号
_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")


def _nfc(path: str) -> str:
    return unicodedata.normalize("NFC", path)


def _latest_md_mtime(path: str) -> float:
    """目录内所有非点开头 .md 文件的最新修改时间（同阅读页 _count_md）；没有 .md 返回 0.0。"""
    latest = 0.0
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for f in filenames:
            if f.endswith(".md") and not f.startswith("."):
                try:
                    latest = max(latest, os.path.getmtime(os.path.join(dirpath, f)))
                except OSError:
                    pass
    return latest


def summit_year(name: str, latest: float) -> Optional[int]:
    """推导会议年份：名称里有 4 位年份（19xx/20xx）就用它（多个时取最新年份），否则用最近更新的年份。"""
    years = [int(m.group(1)) for m in _YEAR_RE.finditer(name or "")]
    if years:
        return max(years)
    if latest and latest > 0:
        return datetime.fromtimestamp(latest).year
    return None


def _subscriptions_by_folder(vault_root: str) -> dict[str, dict]:
    """订阅列表按相对笔记库文件夹路径（NFC）索引。晚导入 cable_sync。"""
    from core import cable_sync
    by_folder: dict[str, dict] = {}
    for sub in cable_sync.export_subscriptions(vault_root):
        folder = sub.get("folder") or ""
        if not folder:
            continue
        key = _nfc(folder)
        prev = by_folder.get(key)
        if prev is None:
            by_folder[key] = sub
        else:
            # 同一文件夹配了多条订阅时，补齐空字段
            if not prev.get("category") and sub.get("category"):
                prev = {**prev, "category": sub["category"]}
            if not prev.get("source_type") and sub.get("source_type"):
                prev = {**prev, "source_type": sub["source_type"]}
            by_folder[key] = prev
    return by_folder


def _folder_unread(folder_path: str, folder: core_catalog.Folder, read: set[str], vault_root: str) -> int:
    """统计来源内未读条数（条目 + 散文档，不含未归档），与阅读页 /api/items?place=<rel> 的 items 一致。"""
    unread = 0
    for item in folder.items:
        paths = [os.path.join(folder_path, *rel.split("/")) for rel in item.files.values()]
        if not core_readlog.is_read(paths, read, vault_root):
            unread += 1
    for doc in folder.docs:
        path = os.path.join(folder_path, *doc.path.split("/"))
        if not core_readlog.is_read((path,), read, vault_root):
            unread += 1
    return unread


def list_sources(vault_root: Optional[str] = None) -> list[dict]:
    """列出笔记库里所有上书架的来源（播客、信息源、会议及其他），按 latest 降序。"""
    root = vault_root or core_vault.vault_root()
    spark_root = os.path.join(root, core_vault.SPARK_DIRNAME)
    if not os.path.isdir(spark_root):
        return []

    read = core_readlog.read_paths()
    subs = _subscriptions_by_folder(root)
    covered = covers_service.cover_rels()
    try:
        from core import source_icons
        icon_v = source_icons.versions()
    except Exception:  # noqa: BLE001  图标表读不出来不影响来源列表
        icon_v = {}
    try:
        from core import remarks
        noted = remarks.source_noted(root)
    except Exception:  # noqa: BLE001  备注读不出来不影响来源列表
        noted = set()
    try:
        from core import source_names
        shown_names = source_names.load()
    except Exception:  # noqa: BLE001  显示名读不出来不影响来源列表
        shown_names = {}
    out: list[dict] = []

    for rel, place in core_catalog.folders(spark_root):
        if place == "topic":
            continue
        full = os.path.join(spark_root, *rel.split("/"))
        folder = core_catalog.scan(full, spark_root, broken_ok=True)
        if not folder.visible:
            continue
        name = os.path.basename(full)
        latest = _latest_md_mtime(full)
        sub = subs.get(_nfc(f"{core_vault.SPARK_DIRNAME}/{rel}")) or {}
        out.append({
            "rel": rel,
            "name": shown_names.get(_nfc(rel)) or name,   # rename_source 改的显示名；没改就是文件夹名
            "folder": name,                               # 原文件夹名（图标字母、排查用）
            "kind": folder.kind,
            "count": core_catalog.shelf_count(folder),
            "latest": latest,
            "unread": _folder_unread(full, folder, read, root),
            "category": sub.get("category") or "",
            "source_type": sub.get("source_type") or "",
            "year": summit_year(name, latest) if folder.kind == "summit" else None,
            "cover": _nfc(rel) in covered,
        })
        if _nfc(rel) in icon_v:
            out[-1]["icon_v"] = icon_v[_nfc(rel)]   # 自选图标的版本号（毫秒），每次改都变；没有自选图标不带这个键
        if _nfc(rel) in noted:
            out[-1]["note"] = True   # 有备注才有这个键

    return sorted(out, key=lambda s: s["latest"], reverse=True)
